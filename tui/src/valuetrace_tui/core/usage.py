"""Where does each value end up? Observed by rendering, not guessed from templates.

Method (sentinel probing). The resolved values are written to a temporary file in which
every leaf is replaced by a unique marker (strings -> ``VTZ00042Z``, integers -> a unique
large number). ``helm template`` renders the chart with that file and we look for the
markers in the rendered manifests. A marker found in ``Deployment/app`` at
``spec.replicas`` proves that this value reaches that field. Booleans cannot carry a
marker, so each one is flipped in a separate render and the manifests are compared.

What it proves: a value that shows up is really used there (for the probe values).
What it does not prove: a value that does *not* show up is only "not seen". It can be
used through a function that hides the marker (a hash, ``tpl`` with computed names) or
only under a condition we did not flip. Every result therefore carries a confidence.

Privacy and isolation: only paths and resource/field names leave this module, never a
value. ``helm template`` runs without a kubeconfig, from a temporary directory.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import contextvars
import copy
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .analysis import Analysis
from .engine_api import PathKey
from .helm import find_helm

SENTINEL_RE = re.compile(r"vtz(\d{5})z", re.IGNORECASE)
INT_BASE = 710_000_000
MAX_LEAVES = 20_000
MAX_FLIPS = 60
NESTED_BUDGET = 40  # renders spent flipping a switch with its parent switches on
MAX_SELECTORS = 8
SELECTOR_BUDGET = 80  # renders spent looking for selector values
RENDER_TIMEOUT = 60
WORKERS = min(4, os.cpu_count() or 1)  # Helm processes at the same time
INT_PROBE_TIMEOUT = 5  # a chart looping over a huge probe number must fail fast

# per-key verdicts
USED = "used"
CONDITIONAL = "conditional"
UNUSED = "unused"
UNSURE = "not seen, unsure"  # not seen, but some switch tests could not be rendered
NOT_PROBED = "not probed"

# how a value shows up in a manifest field (confidence)
HOW_EXACT = "exact"  # the field holds the value as is
HOW_CASE = "case changed"
HOW_B64 = "base64"
HOW_PART = "part of a longer text"
HOW_FLIP = "switches this on or off"
HOW_SELECT = "decides what is rendered"


@dataclass(frozen=True)
class Use:
    resource: str  # "Deployment/app"
    field: str  # "spec.replicas"
    how: str = HOW_EXACT

    @property
    def text(self) -> str:
        return f"{self.resource}  {self.field}"


@dataclass
class UsageReport:
    ok: bool
    reason: str = ""
    uses: dict[PathKey, list[Use]] = field(default_factory=dict)
    verdict: dict[PathKey, str] = field(default_factory=dict)
    when: dict[PathKey, str] = field(default_factory=dict)  # conditional: "when image.enabled=true"
    renders: int = 0
    notes: list[str] = field(default_factory=list)
    incomplete: bool = False  # some switch tests failed or were skipped: "not seen" is weaker
    why: dict[PathKey, str] = field(default_factory=dict)  # not probed / not sure: the reason

    def of(self, path: PathKey) -> str:
        return self.verdict.get(path, NOT_PROBED)

    def count(self, verdict: str) -> int:
        return sum(1 for v in self.verdict.values() if v == verdict)


NUMBERS_REFUSED = "number: the chart did not accept probe numbers"
EMPTY_REFUSED = "empty map or list: the chart did not accept a probe entry in it"


class _Probe:
    """Numbered leaves: ``leaves[n] = (path, original)``.

    Every value gets one place: a marker (``leaves``), a switch to flip (``bools``) or
    ``skipped`` with the reason in ``why``. Empty maps and lists get one marked entry,
    so ``resources: {}`` shows up where the chart writes it.
    """

    def __init__(self, probe_ints: bool = True, probe_empty: bool = True) -> None:
        self.probe_ints = probe_ints
        self.probe_empty = probe_empty
        self.leaves: list[tuple[PathKey, Any]] = []
        self.bools: list[PathKey] = []
        self.skipped: list[PathKey] = []
        self.why: dict[PathKey, str] = {}

    def build(self, values: Any) -> Any:
        return self._walk(values, ())

    def _skip(self, path: PathKey, node: Any, reason: str) -> Any:
        self.skipped.append(path)
        self.why[path] = reason
        return node

    def _walk(self, node: Any, path: PathKey) -> Any:
        if isinstance(node, (dict, list)) and not node and path:
            if not self.probe_empty:
                return self._skip(path, node, EMPTY_REFUSED)
            n = len(self.leaves)
            self.leaves.append((path, node))
            return {f"vtz{n:05d}z": f"VTZ{n:05d}Z"} if isinstance(node, dict) else [f"VTZ{n:05d}Z"]
        if isinstance(node, dict):
            return {k: self._walk(v, (*path, k)) for k, v in node.items()}
        if isinstance(node, list):
            return [self._walk(v, (*path, i)) for i, v in enumerate(node)]
        if isinstance(node, bool):
            self.bools.append(path)
            return node
        if isinstance(node, str) and node != "":
            n = len(self.leaves)
            self.leaves.append((path, node))
            return f"VTZ{n:05d}Z"
        if isinstance(node, int) and not self.probe_ints:
            return self._skip(path, node, NUMBERS_REFUSED)
        if isinstance(node, int):
            n = len(self.leaves)
            self.leaves.append((path, node))
            return INT_BASE + n
        if node is None:
            return self._skip(path, node, "null: nothing to mark")
        if isinstance(node, str):
            return self._skip(path, node, "empty text: nothing to mark")
        return self._skip(path, node, "decimal number: cannot carry a marker")

    @property
    def values(self) -> list[PathKey]:
        """Every value, each once."""
        return [*(p for p, _v in self.leaves), *self.bools, *self.skipped]


_EXTRA_FLAGS: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar(
    "vt_usage_flags", default=()
)


@dataclass(frozen=True)
class RenderContext:
    """What Helm is told about the release and cluster when values are rendered (B15).

    The defaults leave Helm's own defaults alone. Values are checked like the engine's
    render commands check them and passed as ``--flag=value``, so none can become a flag.
    """

    release_name: str = "vt-probe"
    namespace: str | None = None
    kube_version: str | None = None
    api_versions: tuple[str, ...] = ()

    def flags(self) -> tuple[str, ...]:
        out = [f"--namespace={self.namespace}"] if self.namespace else []
        if self.kube_version:
            out.append(f"--kube-version={self.kube_version}")
        out.extend(f"--api-versions={api}" for api in self.api_versions)
        return tuple(out)


_CONTEXT = RenderContext()


def set_render_context(context: RenderContext) -> None:
    """Set once at start-up, for every rendering of this process (all views and threads)."""
    global _CONTEXT
    _CONTEXT = context


_API_HAS = re.compile(r'APIVersions\.Has\s+"([^"\s]+)"')


def _capability_flags(chart: Path) -> tuple[str, ...]:
    """``--api-versions`` flags for every API the templates test with ``Capabilities``.

    ``helm template`` has no cluster, so resources guarded by
    ``.Capabilities.APIVersions.Has "monitoring.coreos.com/v1"`` would never render and
    their values would look unused.
    """
    found: set[str] = set()
    scanned = 0
    for path in sorted(chart.rglob("*")):
        if scanned > 400:
            break
        if path.is_file() and path.suffix in {".yaml", ".yml", ".tpl", ".txt"}:
            try:
                if path.stat().st_size > 1_000_000:
                    continue
                found.update(_API_HAS.findall(path.read_text(encoding="utf-8", errors="ignore")))
            except OSError:
                continue
            scanned += 1
    flags: list[str] = []
    for api in sorted(found)[:40]:
        flags.extend(["--api-versions", api])
    return tuple(flags)


def _helm_binary(a: Analysis) -> str | None:
    return a.helm.binary or find_helm()


def _write_values(path: Path, data: Any) -> None:
    """Write a values file for Helm. JSON is valid YAML and much faster to produce."""
    try:
        text = json.dumps(data, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):  # dates, infinity: only YAML can say these
        text = yaml.safe_dump(data, sort_keys=False)
    path.write_text(text, encoding="utf-8")


# Quitting must not wait for a render that can take minutes: stop_all() ends them.
_STOP = threading.Event()
_RUNNING: set[subprocess.Popen[str]] = set()
_LOCK = threading.Lock()
STOPPED = "stopped before it was finished"


def stop_all() -> None:
    """End every running check now. The next check starts again from the beginning."""
    with _LOCK:
        _STOP.set()
        for proc in _RUNNING:
            _kill(proc)


def _kill(proc: subprocess.Popen[str]) -> None:
    """End helm and everything it started; a child would keep the output open."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


def _run_helm(args: list[str], timeout: int, **kw: Any) -> subprocess.CompletedProcess[str]:
    """``subprocess.run`` that stop_all() can end."""
    with _LOCK:
        if _STOP.is_set():
            raise ProcessLookupError(STOPPED)
        proc = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,  # its own group, so _kill reaches every child
            **kw,
        )
        _RUNNING.add(proc)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill(proc)
        proc.communicate()
        raise
    finally:
        with _LOCK:
            _RUNNING.discard(proc)
    return subprocess.CompletedProcess(args, proc.returncode, out, err)


def _render(
    helm: str, chart: Path, values_file: Path, workdir: Path, timeout: int = RENDER_TIMEOUT
) -> tuple[str | None, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KUBE", "HELM_KUBE"))}
    env["KUBECONFIG"] = os.devnull
    env["HOME"] = str(workdir)
    for flags in (["--skip-schema-validation"], []):
        try:
            proc = _run_helm(
                [
                    helm,
                    "template",
                    _CONTEXT.release_name,
                    str(chart),
                    "-f",
                    str(values_file),
                    *_CONTEXT.flags(),
                    *_EXTRA_FLAGS.get(),
                    *flags,
                ],
                timeout=timeout,
                cwd=workdir,
                env=env,
            )
        except ProcessLookupError:
            return None, STOPPED
        except (OSError, subprocess.TimeoutExpired) as exc:
            return None, f"helm could not run: {type(exc).__name__}"
        if _STOP.is_set():
            return None, STOPPED
        if proc.returncode == 0:
            return proc.stdout, ""
        reason = _error_reason(proc.stderr or "", proc.returncode)
        if proc.returncode < 0:
            reason = f"helm was stopped by signal {-proc.returncode} (probably out of memory)"
        if "skip-schema-validation" in reason and flags:
            continue  # very old Helm: retry without the flag
        return None, reason
    return None, "render failed"


def _error_reason(stderr: str, returncode: int) -> str:
    """The most useful line of a Helm error (Helm's last line is often just 'Use --debug')."""
    lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
    useful = [ln for ln in lines if not ln.lower().startswith("use --debug")]
    for ln in useful:
        if ln.startswith("Error:"):
            return ln[:200]
    return (useful or lines or [f"helm exited with {returncode}"])[0][:200]


def _walk_fields(node: Any, prefix: str = ""):
    """Every leaf with its field name, in document order; no recursion, so depth is no limit."""
    stack: list[tuple[str, Any]] = [(prefix, node)]
    while stack:
        at, item = stack.pop()
        if isinstance(item, dict):
            children = [(f"{at}.{k}" if at else str(k), v) for k, v in item.items()]
        elif isinstance(item, list):
            children = [(f"{at}[{i}]", v) for i, v in enumerate(item)]
        else:
            yield at, item
            continue
        stack.extend(reversed(children))


def _b64_text(s: str) -> str | None:
    if len(s) < 8 or len(s) % 4 or not re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", s):
        return None
    try:
        return base64.b64decode(s, validate=True).decode("utf-8", "ignore")
    except (binascii.Error, ValueError):
        return None


@dataclass
class _Doc:
    resource: str
    fields: list[tuple[str, Any]]
    source: str = ""  # the template, from Helm's "# Source:" line
    kind: str = "?"


# C7: a resource named from a value is named by a marker in the probe renders, and a cut
# marker ("Deployment/VTZ00") cannot be turned back into the value. Such a name is replaced
# by the name of the same document (same template, kind and position) in the render with
# the real values.
_REAL_NAMES: contextvars.ContextVar[dict[tuple[str, str, int], str] | None] = (
    contextvars.ContextVar("vt_real_names", default=None)
)
_MARKED_NAME = re.compile(r"vtz|710\d{3}", re.IGNORECASE)
_SOURCE_LINE = re.compile(r"^# Source: (.+)$", re.MULTILINE)


def _positions(docs: list[_Doc]) -> list[tuple[str, str, int]]:
    seen: Counter[tuple[str, str]] = Counter()
    keys = []
    for doc in docs:
        keys.append((doc.source, doc.kind, seen[(doc.source, doc.kind)]))
        seen[(doc.source, doc.kind)] += 1
    return keys


def _real_names(docs: list[_Doc]) -> dict[tuple[str, str, int], str]:
    return {key: doc.resource for key, doc in zip(_positions(docs), docs, strict=True)}


def _named_as_rendered(docs: list[_Doc]) -> list[_Doc]:
    names = _REAL_NAMES.get()
    if names is None:
        return docs
    out = []
    for key, doc in zip(_positions(docs), docs, strict=True):
        if _MARKED_NAME.search(doc.resource.partition("/")[2]):
            real = names.get(key, f"{doc.kind}/(name set by a value)")
            doc = _Doc(real, doc.fields, doc.source, doc.kind)
        out.append(doc)
    return out


class _ManifestLoader(yaml.SafeLoader):
    """Reads a plain ``=`` as text, like Helm and Kubernetes (YAML 1.1 gives it a meaning)."""


_ManifestLoader.add_constructor("tag:yaml.org,2002:value", yaml.SafeLoader.construct_yaml_str)


def _read_document(chunk: str) -> _Doc:
    try:
        obj = yaml.load(chunk, _ManifestLoader)  # nosec B506: a SafeLoader
    except (yaml.YAMLError, RecursionError):  # a chart can render nesting too deep to read
        obj = None
    found = _SOURCE_LINE.search(chunk)
    source = found.group(1).strip() if found else ""
    if isinstance(obj, dict):
        meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
        kind = str(obj.get("kind", "?"))
        name = str((meta or {}).get("name", "?"))
        return _Doc(f"{kind}/{name}", list(_walk_fields(obj)), source, kind)
    # not parseable: keep line-level text so nothing is silently lost
    lines = [(f"line {i + 1}", t) for i, t in enumerate(chunk.splitlines())]
    return _Doc("(unparsed document)", lines, source)


def _parse(manifest: str, known: dict[str, _Doc] | None = None) -> list[_Doc]:
    """Read every document; ``known`` remembers those that were already read.

    Flipping one switch leaves most manifests as they were, and reading YAML is far
    slower than rendering it.
    """
    known = {} if known is None else known
    docs: list[_Doc] = []
    for chunk in re.split(r"^---\s*$", manifest, flags=re.MULTILINE):
        if chunk.strip():
            if chunk not in known:
                known[chunk] = _read_document(chunk)
            docs.append(known[chunk])
    return _named_as_rendered(docs)


def _clean(text: str) -> str:
    return SENTINEL_RE.sub("{value}", str(text))


def _scan(docs: list[_Doc]) -> dict[int, list[Use]]:
    """Find every marker in the rendered fields -> ``{leaf number: [Use, ...]}``."""
    hits: dict[int, list[Use]] = {}

    def add(n: int, use: Use) -> None:
        bucket = hits.setdefault(n, [])
        if use not in bucket:
            bucket.append(use)

    for doc in docs:
        resource = _clean(doc.resource)
        for fld, val in doc.fields:
            fname = _clean(fld)
            if isinstance(val, bool) or val is None:
                continue
            if isinstance(val, (int, float)):
                # Helm prints large numbers in scientific notation (7.1e+08): read them back
                n = round(val) - INT_BASE
                if 0 <= n < MAX_LEAVES and abs(val - round(val)) < 1e-6:
                    add(n, Use(resource, fname, HOW_EXACT))
                continue
            text = str(val)
            for m in SENTINEL_RE.finditer(text):
                n = int(m.group(1))
                exact = text == m.group(0).upper()
                if exact:
                    how = HOW_EXACT
                elif m.group(0) == m.group(0).upper():
                    how = HOW_PART
                else:
                    how = HOW_CASE
                add(n, Use(resource, fname, how))
            decoded = _b64_text(text)
            if decoded:
                for m in SENTINEL_RE.finditer(decoded):
                    add(int(m.group(1)), Use(resource, fname, HOW_B64))
            for m in re.finditer(r"(?<![\d.])(710\d{6}|7\.1\d{0,8}e\+0?8)(?![\d])", text):
                n = round(float(m.group(1))) - INT_BASE
                if 0 <= n < MAX_LEAVES:  # a quoted number is the value as is
                    add(n, Use(resource, fname, HOW_EXACT if text == m.group(1) else HOW_PART))
    return hits


def _doc_fingerprints(docs: list[_Doc]) -> dict[str, str]:
    out: dict[str, str] = {}
    for d in docs:
        body = "\n".join(f"{f}={_clean(v)}" for f, v in d.fields)
        out[_clean(d.resource)] = body
    return out


def _set_at(root: Any, path: PathKey, value: Any) -> None:
    node = root
    for seg in path[:-1]:
        node = node[seg]
    node[path[-1]] = value


def _kinds(docs: list[_Doc]) -> Counter[str]:
    return Counter(d.resource.split("/")[0] for d in docs if d.resource != "(unparsed document)")


def _find_selectors(
    helm: str,
    a: Analysis,
    marked: Any,
    probe: _Probe,
    real_kinds: Counter[str],
    work: Path,
    report: UsageReport,
    known: dict[str, _Doc],
) -> dict[int, list[Use]]:
    """Find string values that choose *what* is rendered (``kind: Deployment``, ``mode: x``).

    A marker in such a value makes the chart render fewer resources (or fail). Those values
    are found by bisection, put back to their real value, and reported as selectors.
    """
    strings = [n for n, (_p, v) in enumerate(probe.leaves) if isinstance(v, str)]
    vfile = work / "probe.yaml"
    budget = [SELECTOR_BUDGET]

    def kinds_with(restored: list[int]) -> Counter[str] | None:
        if budget[0] <= 0:
            return None
        budget[0] -= 1
        trial = copy.deepcopy(marked)
        for n in restored:
            path, original = probe.leaves[n]
            _set_at(trial, path, original)
        _write_values(vfile, trial)
        out, _err = _render(helm, a.chart.path, vfile, work)
        report.renders += 1
        return _kinds(_parse(out, known)) if out is not None else None

    def complete(k: Counter[str] | None) -> bool:
        return k is not None and not (real_kinds - k)

    found: dict[int, list[Use]] = {}
    current = kinds_with([])
    while not complete(current) and len(found) < MAX_SELECTORS:
        rest = [n for n in strings if n not in found]
        lo, hi = 0, len(rest)  # smallest prefix whose restoration completes the render
        if not complete(kinds_with([*found, *rest])):
            break  # restoring every string is not enough: not a string selector problem
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if complete(kinds_with([*found, *rest[:mid]])):
                hi = mid
            else:
                lo = mid
        culprit = rest[hi - 1]
        lost = sorted(real_kinds - (current or Counter()))
        path = probe.leaves[culprit][0]
        found[culprit] = [
            Use(kind, ".".join(str(x) for x in path), HOW_SELECT) for kind in lost
        ] or [Use("(rendering)", "this value decides whether the chart renders", HOW_SELECT)]
        current = kinds_with(list(found))
    return found


def _flip_effects(
    helm: str,
    a: Analysis,
    marked: Any,
    probe: _Probe,
    base_fp: dict[str, str],
    work: Path,
    report: UsageReport,
    known: dict[str, _Doc],
    limit: int,
) -> tuple[dict[int, list[Use]], dict[int, str]]:
    """Flip switches one at a time. Returns (markers seen, ``{leaf: condition}``)."""
    seen: dict[int, list[Use]] = {}
    when: dict[int, str] = {}
    switches = probe.bools[:limit]

    def flip(index: int) -> tuple[str | None, str]:
        flipped = copy.deepcopy(marked)
        _set_at(flipped, switches[index], not a.raw_at(switches[index]))
        vfile = work / f"switch-{index}.yaml"
        _write_values(vfile, flipped)
        try:
            return _render(helm, a.chart.path, vfile, work)
        finally:
            vfile.unlink()

    with ThreadPoolExecutor(WORKERS) as pool:
        # each thread needs its own copy of the context, which carries the extra Helm flags
        running = [
            pool.submit(contextvars.copy_context().run, flip, index)
            for index in range(len(switches))
        ]
        results = [job.result() for job in running]
    for bpath, (out, _err) in zip(switches, results, strict=True):
        current = a.raw_at(bpath)
        report.renders += 1
        label = ".".join(str(s) for s in bpath)
        if out is None:
            report.incomplete = True
            report.verdict[bpath] = NOT_PROBED
            report.why[bpath] = f"switch: Helm could not render it flipped ({_clean(_err)})"
            if len(report.notes) < 6:
                report.notes.append(f"Could not test switch {label}: {_clean(_err)}")
            continue
        docs = _parse(out, known)
        state = str(not current).lower()
        fp = _doc_fingerprints(docs)
        changed = sorted({r for r in set(fp) | set(base_fp) if fp.get(r) != base_fp.get(r)})
        report.uses[bpath] = [Use(r, f"when {label} = {state}", HOW_FLIP) for r in changed]
        report.verdict[bpath] = USED if changed else UNUSED
        for n, uses in _scan(docs).items():
            if n not in when:
                when[n] = f"{label}={state}"
                seen[n] = uses
    return seen, when


def _all_on_pass(
    helm: str,
    a: Analysis,
    marked: Any,
    probe: _Probe,
    work: Path,
    report: UsageReport,
    known: dict[str, _Doc],
) -> dict[int, list[Use]]:
    """Turn every switch that is off to on at once: finds values behind nested conditions."""
    off = [b for b in probe.bools if a.raw_at(b) is False]
    if not off:
        return {}
    flipped = copy.deepcopy(marked)
    for bpath in off:
        _set_at(flipped, bpath, True)
    vfile = work / "probe.yaml"
    _write_values(vfile, flipped)
    out, err = _render(helm, a.chart.path, vfile, work)
    report.renders += 1
    if out is None:
        report.incomplete = True
        report.notes.append(f"Could not turn all switches on together: {_clean(err)}")
        return {}
    return _scan(_parse(out, known))


def _parents_off(a: Analysis, probe: _Probe, bpath: PathKey) -> list[PathKey]:
    """Switches that are off in a map above ``bpath`` (``ing.enabled`` for
    ``ing.tls.enabled``). Switches at the top level are not counted as parents."""
    parent = bpath[:-1]
    return [
        b
        for b in probe.bools
        if b != bpath
        and 0 < len(b) - 1 < len(parent)
        and parent[: len(b) - 1] == b[:-1]
        and a.raw_at(b) is False
    ]


def _nested_flips(
    helm: str,
    a: Analysis,
    marked: Any,
    probe: _Probe,
    work: Path,
    report: UsageReport,
    known: dict[str, _Doc],
    budget: int = NESTED_BUDGET,
) -> tuple[dict[int, list[Use]], dict[int, str]]:
    """Flip each switch that changed nothing again, now with its parent switches on.

    ``ing.tls.enabled`` changes nothing while ``ing.enabled`` is false; with the parent on
    it does. Returns markers seen only this way, with their condition.
    """
    seen: dict[int, list[Use]] = {}
    when: dict[int, str] = {}
    todo = [
        (b, parents)
        for b in probe.bools
        if report.verdict.get(b) == UNUSED and (parents := _parents_off(a, probe, b))
    ]
    bases: dict[tuple[PathKey, ...], dict[str, str] | None] = {}

    def render(values: Any, name: str) -> list[_Doc] | None:
        vfile = work / name
        _write_values(vfile, values)
        try:
            out, _err = _render(helm, a.chart.path, vfile, work)
        finally:
            vfile.unlink()
        report.renders += 1
        return _parse(out, known) if out is not None else None

    tested = 0
    for index, (bpath, parents) in enumerate(todo):
        key = tuple(parents)
        if budget < (1 if key in bases else 2):
            break
        tested += 1
        with_parents = copy.deepcopy(marked)
        for parent in parents:
            _set_at(with_parents, parent, True)
        if key not in bases:
            budget -= 1
            docs = render(with_parents, f"parents-{index}.yaml")
            bases[key] = _doc_fingerprints(docs) if docs is not None else None
        base_fp = bases[key]
        if base_fp is None:
            continue
        flipped = copy.deepcopy(with_parents)
        _set_at(flipped, bpath, not a.raw_at(bpath))
        budget -= 1
        docs = render(flipped, f"nested-{index}.yaml")
        if docs is None:
            continue
        fp = _doc_fingerprints(docs)
        changed = sorted({r for r in set(fp) | set(base_fp) if fp.get(r) != base_fp.get(r)})
        if not changed:
            continue
        label = ".".join(str(s) for s in bpath)
        names = " and ".join(".".join(str(s) for s in p) for p in parents)
        state = str(not a.raw_at(bpath)).lower()
        report.uses[bpath] = [Use(r, f"when {label} = {state}", HOW_FLIP) for r in changed]
        report.verdict[bpath] = CONDITIONAL
        report.when[bpath] = f"only when {names} = true"
        for n, uses in _scan(docs).items():
            if n not in when:
                when[n] = f"{label}={state} and {names}=true"
                seen[n] = uses
    if tested < len(todo):
        report.incomplete = True
        report.notes.append(
            f"{len(todo)} switch(es) inside other switches; the render budget of "
            f"{NESTED_BUDGET} ran out before all were tested with their parents on."
        )
    return seen, when


def _template_references(a: Analysis) -> set[str]:
    """``.Values`` paths written literally in the chart's templates (and its subcharts')."""
    from .engine_api import find_value_references

    found: set[str] = set()
    with contextlib.suppress(Exception):
        found.update(find_value_references(a.chart.path))
    for sub in a.subcharts_enabled:
        prefix = ".".join(str(s) for s in sub.path_prefix)
        with contextlib.suppress(Exception):
            found.update(f"{prefix}.{key}" for key in find_value_references(Path(sub.chart_dir)))
    return found


def _render_base(
    helm: str, a: Analysis, work: Path, report: UsageReport, probe: _Probe, marked: Any
) -> tuple[str | None, str, _Probe, Any]:
    """Render with all probes; if numbers break the chart, retry without them."""
    vfile = work / "probe.yaml"
    _write_values(vfile, marked)
    has_ints = any(isinstance(v, int) and not isinstance(v, bool) for _p, v in probe.leaves)
    has_empty = any(isinstance(v, (dict, list)) for _p, v in probe.leaves)
    out, err = _render(helm, a.chart.path, vfile, work, INT_PROBE_TIMEOUT if has_ints else 60)
    report.renders += 1
    if out is None and (has_ints or has_empty):
        probe = _Probe(probe_ints=False, probe_empty=False)
        marked = probe.build(copy.deepcopy(a.result.values))
        _write_values(vfile, marked)
        out, err2 = _render(helm, a.chart.path, vfile, work)
        report.renders += 1
        if out is not None:
            kinds = [
                f"{sum(1 for p in probe.skipped if probe.why[p] == reason)} {name}"
                for reason, name in (
                    (NUMBERS_REFUSED, "number(s)"),
                    (EMPTY_REFUSED, "empty map(s) or list(s)"),
                )
                if any(probe.why[p] == reason for p in probe.skipped)
            ]
            report.notes.append(
                "The chart did not accept the probe values, so these were not tested: "
                + ", ".join(kinds)
                + "."
            )
        err = err2 or err
    return out, err, probe, marked


def build_usage(a: Analysis, max_flips: int = MAX_FLIPS) -> UsageReport:
    _STOP.clear()  # a stop of an earlier check never ends this one
    helm = _helm_binary(a)
    if not helm:
        return UsageReport(False, "Helm is not installed, so values cannot be rendered.")
    report = UsageReport(True)
    _REAL_NAMES.set(None)  # never the names of an earlier chart
    known: dict[str, _Doc] = {}  # holds rendered text, so it must not outlive this call
    _EXTRA_FLAGS.set(_capability_flags(a.chart.path))
    probe = _Probe()
    marked = probe.build(copy.deepcopy(a.result.values))
    if len(probe.leaves) > MAX_LEAVES:
        return UsageReport(False, f"Too many values to probe ({len(probe.leaves)}).")
    with tempfile.TemporaryDirectory(prefix="vt-usage-") as tmp:
        work = Path(tmp)
        vfile = work / "probe.yaml"
        # what the chart renders with the real values: probes must not lose any of it
        _write_values(vfile, a.result.values)
        real_out, _err = _render(helm, a.chart.path, vfile, work)
        report.renders += 1
        real_docs = _parse(real_out, known) if real_out is not None else []
        real_kinds = _kinds(real_docs)
        _REAL_NAMES.set(_real_names(real_docs))

        base_out, err, probe, marked = _render_base(helm, a, work, report, probe, marked)
        base_docs = _parse(base_out, known) if base_out is not None else []
        selectors: dict[int, list[Use]] = {}
        if real_kinds and (base_out is None or real_kinds - _kinds(base_docs)):
            selectors = _find_selectors(helm, a, marked, probe, real_kinds, work, report, known)
            for n in selectors:  # selector values keep their real value from now on
                path, original = probe.leaves[n]
                _set_at(marked, path, original)
            _write_values(vfile, marked)
            base_out, err = _render(helm, a.chart.path, vfile, work)
            report.renders += 1
            base_docs = _parse(base_out, known) if base_out is not None else []
            if selectors:
                report.notes.append(
                    f"{len(selectors)} value(s) decide what the chart renders "
                    "and were kept as they are."
                )
        if base_out is None:
            return UsageReport(
                False,
                (
                    f"The chart could not be rendered: {err}. If plain 'helm template' "
                    "also fails on this chart, fix that first."
                ),
            )
        if not base_docs:
            report.incomplete = True
            report.notes.append(
                "The chart renders no resources at all (no templates?), so every value "
                "is reported as not seen. This says nothing about the values themselves."
            )
        seen_base = _scan(base_docs)
        if len(probe.bools) > max_flips:
            report.incomplete = True
            report.notes.append(
                f"{len(probe.bools)} on/off switches found; "
                f"{max_flips} were flipped one by one, all were turned on together once."
            )
        flip_seen, flip_when = _flip_effects(
            helm, a, marked, probe, _doc_fingerprints(base_docs), work, report, known, max_flips
        )
        all_on = _all_on_pass(helm, a, marked, probe, work, report, known)
        nested_seen, nested_when = _nested_flips(helm, a, marked, probe, work, report, known)

    for n, (path, _orig) in enumerate(probe.leaves):
        if n in selectors:
            report.uses[path] = selectors[n]
            report.verdict[path] = USED
        elif n in seen_base:
            report.uses[path] = seen_base[n]
            report.verdict[path] = USED
        elif n in flip_when:
            report.uses[path] = flip_seen[n]
            report.verdict[path] = CONDITIONAL
            report.when[path] = f"only when {flip_when[n]}"
        elif n in nested_when:
            report.uses[path] = nested_seen[n]
            report.verdict[path] = CONDITIONAL
            report.when[path] = f"only when {nested_when[n]}"
        elif n in all_on:
            report.uses[path] = all_on[n]
            report.verdict[path] = CONDITIONAL
            report.when[path] = "only when several switches are on together"
        else:
            report.verdict[path] = UNSURE if report.incomplete else UNUSED
    for path in probe.skipped:
        report.verdict[path] = NOT_PROBED
        report.why[path] = probe.why[path]
    for path in probe.bools:
        if path not in report.verdict:
            report.verdict[path] = NOT_PROBED
            report.why[path] = f"switch: more than {max_flips} switches, not flipped one by one"
    # Not seen, but a template names it directly: it may be used in a way that hides the
    # marker (compared, shortened, hashed). Never claim "not used" for those.
    references = _template_references(a)
    for path, verdict in list(report.verdict.items()):
        if verdict == UNUSED and _reference_text(path) in references:
            report.verdict[path] = UNSURE
            report.why[path] = "not seen, but a template refers to it directly"
        elif report.verdict[path] == UNSURE and path not in report.why:
            report.why[path] = "not seen, but some switch tests could not run"
    return report


def _reference_text(path: PathKey) -> str:
    """The text the template scanner records for ``.Values.<path>``."""
    out = ""
    for segment in path:
        out += f"[{segment}]" if isinstance(segment, int) else ("." if out else "") + str(segment)
    return out


def get_usage(a: Analysis) -> UsageReport:
    cached = getattr(a, "_usage", None)
    if cached is None:
        report = build_usage(a)
        if _STOP.is_set():  # cut short: never remembered, so it is never shown as a result
            return UsageReport(False, STOPPED)
        a._usage = cached = report  # type: ignore[attr-defined]
    return cached
