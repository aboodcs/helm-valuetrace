"""Where does each value end up? Observed by rendering, not guessed from templates.

Method (sentinel probing). The resolved values are written to a temporary file in which
every text is replaced by a unique marker (``VTZ00042Z``). ``helm template`` renders the
chart with that file and we look for the markers in the rendered manifests. A marker found
in ``Deployment/app`` at ``spec.type`` proves that this value reaches that field. Booleans
and integers cannot carry a marker: a boolean is flipped and an integer is changed by a few
units (never a large number: a chart may loop that many times), and the manifests are
compared.

What it proves: a value that shows up is really used there (for the probe values).
What it does not prove: a value that does *not* show up is only "not seen". It can be
used through a function that hides the marker (a hash, ``tpl`` with computed names) or
only under a condition we did not flip. Every result therefore carries a confidence.

Privacy and isolation: only paths and resource/field names leave this module, never a
value. ``helm template`` runs without a kubeconfig, from a temporary directory, with a
limit on its memory, its output and its time.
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
import selectors
import signal
import subprocess
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

try:
    import resource
except ImportError:  # not on this system: no memory limit there
    resource = None  # type: ignore[assignment]

from .analysis import Analysis
from .engine_api import PathKey
from .helm import find_helm

SENTINEL_RE = re.compile(r"vtz(\d{5})z", re.IGNORECASE)
_DIGITS = re.compile(r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")
MAX_LEAVES = 20_000
MAX_FLIPS = 200
EMPTY_BUDGET = 150  # renders spent finding the empty maps and lists that a chart refuses
NESTED_BUDGET = 40  # renders spent flipping a switch with its parent switches on
TEXT_BUDGET = 200  # renders spent on empty texts, after everything else
MAX_SELECTORS = 8
SELECTOR_BUDGET = 80  # renders spent looking for selector values
RENDER_TIMEOUT = 60
WORKERS = min(4, os.cpu_count() or 1)  # Helm processes at the same time
MAX_RENDERS = 600  # all renders of one check together
MAX_SECONDS = 120  # and all the time it may take
HELM_MEMORY = 400 * 1024 * 1024  # the memory one Helm process may allocate
HELM_OUTPUT = 16 * 1024 * 1024  # the manifests one Helm process may print
MAX_STEP = 9  # a number is changed by at most this much
NUMBER_GROUP = MAX_STEP**3  # numbers changed together: each has its own three steps
LARGEST_NUMBER = 2**52  # beyond this Helm's floats cannot show a change of a few units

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
HOW_CHANGE = "changes this"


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
    started: float = field(default_factory=time.monotonic)
    empties_refused: bool = False  # a switched render worked only without the entries in {} and []
    limit_reached: bool = False  # MAX_RENDERS or MAX_SECONDS ended the check early
    secret_numbers: list[int] = field(default_factory=list, repr=False)  # not in any message
    # ``sub.global.x``, which Helm copies from ``global.x`` -> the path it is copied from
    copies: dict[PathKey, PathKey] = field(default_factory=dict)

    def of(self, path: PathKey) -> str:
        return self.verdict.get(self.origin(path), NOT_PROBED)

    def origin(self, path: PathKey) -> PathKey:
        """The path that was tested for *path*: itself, unless Helm copied it from there."""
        for length in range(len(path), 0, -1):
            if path[:length] in self.copies:
                return self.origin(self.copies[path[:length]] + path[length:])
        return path

    def count(self, verdict: str) -> int:
        return sum(1 for v in self.verdict.values() if v == verdict)


NUMBERS_REFUSED = "number: the chart refuses a changed number"
NUMBER_TOO_LARGE = "number: too large to show a small change"
ADDED_BY_HELM = "Helm adds an empty global to every subchart"
TEXT_NOT_SEEN = "empty text: a text put there did not show up"
TEXT_REFUSED = "empty text: the chart does not accept a probe text in it"
HOOK_VALUE = "Helm hook setting: Helm accepts only its own words there"
EMPTY_UNSURE = "not seen, but with a switch turned on the chart refused an entry in it"
EMPTY_REFUSED = "empty map or list: the chart did not accept a probe entry in it"


class _Probe:
    """Numbered leaves: ``leaves[n] = (path, original)``.

    Every value gets one place: a marker (``leaves``), a switch to flip (``bools``), a number
    to change (``numbers``) or ``skipped`` with the reason in ``why``. Empty maps and lists
    get one marked entry, so ``resources: {}`` shows up where the chart writes it; they are
    added after the rest (``empties``), because a chart may refuse some of them.
    """

    def __init__(self) -> None:
        self.empties: dict[int, Any] = {}  # leaf -> the map or list with a marked entry
        self.leaves: list[tuple[PathKey, Any]] = []
        self.bools: list[PathKey] = []
        self.numbers: dict[PathKey, int] = {}
        self.texts: list[PathKey] = []  # empty texts: see _Texts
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
            n = len(self.leaves)
            self.leaves.append((path, node))
            mark = f"VTZ{n:05d}Z"
            self.empties[n] = {mark.lower(): mark} if isinstance(node, dict) else [mark]
            return node
        if isinstance(node, dict):
            return {k: self._walk(v, (*path, k)) for k, v in node.items()}
        if isinstance(node, list):
            return [self._walk(v, (*path, i)) for i, v in enumerate(node)]
        if isinstance(node, bool):
            self.bools.append(path)
            return node
        if isinstance(node, str):
            if str(path[-1]).startswith("helm.sh/"):
                return self._skip(path, node, HOOK_VALUE)
            if not node:
                self.texts.append(path)
                return node
            n = len(self.leaves)
            self.leaves.append((path, node))
            return f"VTZ{n:05d}Z"
        if isinstance(node, int):
            if abs(node) > LARGEST_NUMBER:
                return self._skip(path, node, NUMBER_TOO_LARGE)
            self.numbers[path] = node
            return node  # changed later, by a few units
        if node is None:
            return self._skip(path, node, "null: nothing to mark")
        return self._skip(path, node, "decimal number: cannot carry a marker")

    @property
    def values(self) -> list[PathKey]:
        """Every value, each once."""
        return [
            *(p for p, _v in self.leaves),
            *self.bools,
            *self.numbers,
            *self.texts,
            *self.skipped,
        ]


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
_RUNNING: set[subprocess.Popen[bytes]] = set()
_LOCK = threading.RLock()  # a signal handler may call stop_all() while it is held
STOPPED = "stopped before it was finished"


def stop_all() -> None:
    """End every running check now. The next check starts again from the beginning."""
    with _LOCK:
        _STOP.set()
        for proc in _RUNNING:
            _kill(proc)


def _kill(proc: subprocess.Popen[bytes]) -> None:
    """End helm and everything it started; a child would keep the output open."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


class HelmLimitError(Exception):
    """Helm passed a limit; the text says which one."""


def _limit_memory(proc: subprocess.Popen[bytes]) -> None:
    """Refuse Helm more than HELM_MEMORY, whatever a template asks for (Linux).

    Set right after the start, before Helm has read the chart. RLIMIT_DATA counts memory
    that is really allocated; Go reserves far more address space than it uses.
    """
    if resource is None or not hasattr(resource, "prlimit"):
        return
    # The process can be gone already, and a stricter limit of the user stays.
    with contextlib.suppress(OSError, ValueError):
        soft, hard = resource.prlimit(proc.pid, resource.RLIMIT_DATA)
        limit = min([HELM_MEMORY, *(x for x in (soft, hard) if x != resource.RLIM_INFINITY)])
        resource.prlimit(proc.pid, resource.RLIMIT_DATA, (limit, limit))


def _read_limited(proc: subprocess.Popen[bytes], timeout: float) -> tuple[bytes, bytes]:
    """Both outputs of Helm. Too much of the first one is an error, of the second is cut."""
    assert proc.stdout is not None and proc.stderr is not None
    out, err = bytearray(), bytearray()
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as ready:
        ready.register(proc.stdout, selectors.EVENT_READ, out)
        ready.register(proc.stderr, selectors.EVENT_READ, err)
        while ready.get_map():
            left = deadline - time.monotonic()
            if left <= 0:
                raise subprocess.TimeoutExpired(proc.args, timeout)
            for key, _events in ready.select(left):
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    ready.unregister(key.fileobj)
                elif key.data is out or len(err) < 65536:
                    key.data.extend(chunk)
            if len(out) > HELM_OUTPUT:
                raise HelmLimitError(
                    f"helm printed more than the limit of {HELM_OUTPUT // 1024**2} MB"
                )
    proc.wait(max(0.1, deadline - time.monotonic()))
    return bytes(out), bytes(err)


def _result(job: Future[Any]) -> Any:
    """``job.result()`` in short steps: a signal that comes just before Python starts to wait
    does not end the wait, and would be noticed only when Helm is finished."""
    while not wait([job], timeout=0.2).done:
        pass
    return job.result()


def _run_helm(args: list[str], timeout: int, **kw: Any) -> subprocess.CompletedProcess[str]:
    """``subprocess.run`` that stop_all() can end, with limits on memory and output.

    Python raises Ctrl+C and ``kill`` in the main thread only, also in the middle of
    starting a process: Helm would run, and nobody would know it. So the main thread never
    starts Helm itself; it waits for a thread that does.
    """
    if threading.current_thread() is not threading.main_thread():
        return _run_helm_here(args, timeout, **kw)
    with ThreadPoolExecutor(1) as pool:
        job = None
        try:
            job = pool.submit(_run_helm_here, args, timeout, **kw)
            return _result(job)
        finally:
            if job is None or not job.done():  # interrupted; an error of Helm is "done"
                stop_all()


def _run_helm_here(args: list[str], timeout: int, **kw: Any) -> subprocess.CompletedProcess[str]:
    with _LOCK:
        if _STOP.is_set():
            raise ProcessLookupError(STOPPED)
        proc = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,  # its own group, so _kill reaches every child
            **kw,
        )
        _RUNNING.add(proc)
    try:
        _limit_memory(proc)
        out, err = _read_limited(proc, timeout)
    except BaseException:  # a limit, but also Ctrl+C: never leave Helm behind
        _kill(proc)
        proc.wait()
        raise
    finally:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
        with _LOCK:
            _RUNNING.discard(proc)
    text = [part.decode("utf-8", "replace") for part in (out, err)]
    # Go ends in one of these ways when it is refused memory; about one time in eight its
    # own runtime then reads an address it did not get.
    if proc.returncode and re.search(
        r"out of memory|cannot allocate memory|^SIGSEGV: segmentation violation", text[1], re.M
    ):
        raise HelmLimitError(f"helm needed more than the limit of {HELM_MEMORY // 1024**2} MB")
    return subprocess.CompletedProcess(args, proc.returncode, *text)


def _render(
    helm: str, chart: Path, values_file: Path, workdir: Path, timeout: int = RENDER_TIMEOUT
) -> tuple[str | None, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KUBE", "HELM_KUBE"))}
    env["KUBECONFIG"] = os.devnull
    env["HOME"] = str(workdir)
    env.setdefault("GOMEMLIMIT", str(HELM_MEMORY * 3 // 4))  # clean up before the hard limit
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
        except HelmLimitError as exc:
            return None, str(exc)
        except subprocess.TimeoutExpired:
            return None, f"helm needed more than the limit of {timeout} seconds"
        except OSError as exc:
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


LIMIT_REACHED = "the check reached its limit of renders or time"


def _counted(
    report: UsageReport,
    helm: str,
    chart: Path,
    values_file: Path,
    work: Path,
    timeout: int = RENDER_TIMEOUT,
) -> tuple[str | None, str]:
    """``_render`` within the one limit on renders and time for the whole check."""
    with _LOCK:
        spent = time.monotonic() - report.started
        if report.renders >= MAX_RENDERS or spent > MAX_SECONDS:
            report.limit_reached = report.incomplete = True
            return None, LIMIT_REACHED
        report.renders += 1
    out, err = _render(helm, chart, values_file, work, min(timeout, int(MAX_SECONDS - spent) + 1))
    return out, _without_secrets(err, report.secret_numbers)


def _without_secrets(message: str, numbers: list[int]) -> str:
    """A chart's error can print a number, and a number can be a password."""

    def hide(match: re.Match[str]) -> str:
        value = float(match.group())
        return "{value}" if any(abs(value - abs(n)) <= MAX_STEP for n in numbers) else match[0]

    return _DIGITS.sub(hide, message) if numbers else message


def _render_all(
    report: UsageReport, helm: str, chart: Path, work: Path, trees: Iterable[Any]
) -> list[tuple[str | None, str]]:
    """Render several sets of values side by side; the answers keep their order."""

    def one(index: int, tree: Any) -> tuple[str | None, str]:
        vfile = work / f"values-{threading.get_ident()}-{index}.yaml"
        _write_values(vfile, tree)
        try:
            return _counted(report, helm, chart, vfile, work)
        finally:
            vfile.unlink()

    with ThreadPoolExecutor(WORKERS) as pool:
        try:
            # each thread needs its own copy of the context, which carries the extra Helm flags
            running = [
                pool.submit(contextvars.copy_context().run, one, index, tree)
                for index, tree in enumerate(trees)
            ]
            return [_result(job) for job in running]
        except BaseException:  # Ctrl+C: do not wait for renders that have not started
            stop_all()
            raise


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


ALL_ON = "only when several switches are on together"
OTHER_TEXTS = "other empty texts are set"
SEVERAL_ON = f"several switches are on together and {OTHER_TEXTS}"


@dataclass(frozen=True)
class _State:
    """The chart with some switches set differently: the switches, its manifests, its name."""

    switches: tuple[tuple[PathKey, bool], ...]
    docs: list[_Doc]
    when: str
    bare: bool = False  # rendered without the entries in empty maps and lists
    texts: tuple[PathKey, ...] = ()  # empty texts that have a marker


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
_MARKED_NAME = re.compile(r"vtz", re.IGNORECASE)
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
            if not isinstance(val, str):
                continue
            text = val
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
        out, _err = _counted(report, helm, a.chart.path, vfile, work)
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
    states: list[_State],
    bare: Any,
    bare_fp: dict[str, str],
    real_docs: list[_Doc],
) -> tuple[dict[int, list[Use]], dict[int, str]]:
    """Flip switches one at a time. Returns (markers seen, ``{leaf: condition}``).

    A switch can turn on a part that refuses an entry in an empty map: such a switch is
    flipped again in ``bare``, the values without those entries. A part can also refuse any
    marker, in a version for example: then the switch alone is tested, in the real values.

    What each switch rendered is added to ``states``, to look for numbers behind it.
    """
    seen: dict[int, list[Use]] = {}
    when: dict[int, str] = {}
    switches = probe.bools[:limit]

    def flip(base: Any, paths: list[PathKey]) -> list[tuple[str | None, str]]:
        trees = [copy.deepcopy(base) for _ in paths]
        for tree, bpath in zip(trees, paths, strict=True):
            _set_at(tree, bpath, not a.raw_at(bpath))
        return _render_all(report, helm, a.chart.path, work, trees)

    results = flip(marked, switches)
    failed = [b for b, (out, _err) in zip(switches, results, strict=True) if out is None]
    again = dict(zip(failed, flip(bare, failed), strict=True)) if bare != marked else {}
    failed = [b for b in failed if again.get(b, (None, ""))[0] is None]
    real_uses = _flip_real_values(helm, a, failed, flip, real_docs, work, report, known)
    for bpath, (out, _err) in zip(switches, results, strict=True):
        used_bare = out is None and bpath in again
        if used_bare:
            out, _err = again[bpath]
            report.empties_refused |= out is not None
        current = a.raw_at(bpath)
        label = ".".join(str(s) for s in bpath)
        if out is None and bpath in real_uses:
            report.incomplete = True  # what is behind the switch was not tested
            report.uses[bpath] = [
                Use(r, f"when {label} = {str(not current).lower()}", HOW_FLIP)
                for r in real_uses[bpath]
            ]
            report.verdict[bpath] = USED if real_uses[bpath] else UNUSED
            continue
        if out is None:
            report.incomplete = True
            report.verdict[bpath] = NOT_PROBED
            report.why[bpath] = f"switch: Helm could not render it flipped ({_clean(_err)})"
            if len(report.notes) < 6 and _err != LIMIT_REACHED:
                report.notes.append(f"Could not test switch {label}: {_clean(_err)}")
            continue
        docs = _parse(out, known)
        state = str(not current).lower()
        fp, old = _doc_fingerprints(docs), bare_fp if used_bare else base_fp
        changed = sorted({r for r in set(fp) | set(old) if fp.get(r) != old.get(r)})
        report.uses[bpath] = [Use(r, f"when {label} = {state}", HOW_FLIP) for r in changed]
        report.verdict[bpath] = USED if changed else UNUSED
        if changed:
            states.append(_State(((bpath, not current),), docs, f"{label}={state}", used_bare))
        for n, uses in _scan(docs).items():
            if n not in when:
                when[n] = f"{label}={state}"
                seen[n] = uses
    return seen, when


def _flip_real_values(
    helm: str,
    a: Analysis,
    switches: list[PathKey],
    flip: Callable[[Any, list[PathKey]], list[tuple[str | None, str]]],
    real_docs: list[_Doc],
    work: Path,
    report: UsageReport,
    known: dict[str, _Doc],
) -> dict[PathKey, list[str]]:
    """The resources that each switch changes in the real values, if they render at all."""
    found: dict[PathKey, list[str]] = {}
    if not switches or not real_docs:
        return found
    values = a.result.values
    answers = flip(values, switches)
    ((again, _err),) = _render_all(report, helm, a.chart.path, work, [values])
    if again is None:
        return found
    base = _field_map(real_docs)
    noise = _changes(base, _field_map(_parse(again, known)))  # random, or the time
    for bpath, (out, _err) in zip(switches, answers, strict=True):
        if out is not None:
            docs = _parse(out, known)
            names = _real_names(docs) | _real_names(real_docs)
            changed = _changes(base, _field_map(docs)) - noise
            found[bpath] = sorted({_clean(names[place[0]]) for place in changed})
    return found


def _all_on_pass(
    helm: str,
    a: Analysis,
    marked: Any,
    probe: _Probe,
    work: Path,
    report: UsageReport,
    known: dict[str, _Doc],
    states: list[_State],
    bare: Any,
) -> dict[int, list[Use]]:
    """Turn every switch that is off to on at once: finds values behind nested conditions."""
    off = [b for b in probe.bools if a.raw_at(b) is False]
    if not off:
        return {}
    vfile = work / "probe.yaml"
    out, err, base = None, "", marked
    for base in [marked] if bare == marked else [marked, bare]:
        flipped = copy.deepcopy(base)
        for bpath in off:
            _set_at(flipped, bpath, True)
        _write_values(vfile, flipped)
        out, err = _counted(report, helm, a.chart.path, vfile, work)
        if out is not None:
            break
    if out is None:
        report.incomplete = True
        if err != LIMIT_REACHED:
            report.notes.append(f"Could not turn all switches on together: {_clean(err)}")
        return {}
    docs = _parse(out, known)
    report.empties_refused |= base is not marked
    states.append(_State(tuple((b, True) for b in off), docs, ALL_ON, base is not marked))
    _switches_in_all_on(helm, a, flipped, probe, docs, work, report, known)
    return _scan(docs)


def _switches_in_all_on(
    helm: str,
    a: Analysis,
    all_on: Any,
    probe: _Probe,
    docs: list[_Doc],
    work: Path,
    report: UsageReport,
    known: dict[str, _Doc],
) -> None:
    """Turn each switch that changed nothing off while all the others are on.

    A part of a chart can need two switches that are not inside each other. All of them
    together first: when that changes nothing either, one render is enough.
    """
    left = [b for b in probe.bools if report.verdict.get(b) == UNUSED]
    before = _doc_fingerprints(docs)

    def changed(groups: list[list[PathKey]]) -> list[list[str] | None]:
        trees = [copy.deepcopy(all_on) for _ in groups]
        for tree, group in zip(trees, groups, strict=True):
            for bpath in group:
                _set_at(tree, bpath, False)
        answers = []
        for out, _err in _render_all(report, helm, a.chart.path, work, trees):
            fp = None if out is None else _doc_fingerprints(_parse(out, known))
            answers.append(
                fp if fp is None else sorted(r for r in fp | before if fp.get(r) != before.get(r))
            )
        return answers

    if not left or changed([left]) == [[]]:
        return
    for bpath, resources in zip(left, changed([[b] for b in left]), strict=True):
        if resources is None:
            report.incomplete = True
        elif resources:
            label = ".".join(str(s) for s in bpath)
            report.uses[bpath] = [Use(r, f"when {label} = false", HOW_FLIP) for r in resources]
            report.verdict[bpath], report.when[bpath] = CONDITIONAL, ALL_ON


_Place = tuple[tuple[str, str, int], str]  # which document, which field in it


def _field_map(docs: list[_Doc]) -> dict[_Place, str]:
    """Every field by its place; field "" is the document itself."""
    out: dict[_Place, str] = {}
    for key, doc in zip(_positions(docs), docs, strict=True):
        out[key, ""] = ""
        for name, value in doc.fields:
            out[key, name] = str(value)
    return out


def _changes(old: dict[_Place, str], new: dict[_Place, str]) -> set[_Place]:
    return {p for p in old.keys() | new.keys() if old.get(p) != new.get(p)}


class _Numbers:
    """Where do integers end up? Change them by a few units and compare the manifests.

    A chart can use a number for anything, also ``until``, ``repeat`` or nested loops, so it
    is never given a number far from its own. Many numbers are changed in the same render,
    each by its own three steps in three renders. A field that shows the number and follows
    those steps uses it. Numbers behind any other change (a loop, a comparison, a sum, a
    hash) are found by testing half of the group at a time, and so are numbers that the
    chart refuses. Fields that differ without any change (random or time) are left out.
    """

    def __init__(
        self,
        helm: str,
        a: Analysis,
        marked: Any,
        numbers: dict[PathKey, int],
        work: Path,
        report: UsageReport,
        known: dict[str, _Doc],
        bare: Any,
    ) -> None:
        self.helm, self.a, self.marked, self.numbers = helm, a, marked, numbers
        self.bare = bare
        self.work, self.report, self.known = work, report, known
        self.noise: set[_Place] = set()  # fields that differ without any change

    def test(self, docs: list[_Doc], states: list[_State]) -> None:
        """Give every number a verdict: first as the chart is, then behind each switch."""
        report = self.report
        found, refused = self._search(self.marked, docs, list(self.numbers))
        for path, uses in found.items():
            report.uses[path], report.verdict[path] = uses, USED
        for path, reason in refused.items():
            report.verdict[path], report.why[path] = NOT_PROBED, reason
        left = [p for p in self.numbers if p not in found and p not in refused]
        doubtful: set[PathKey] = set()
        for at in range(0, len(states), 2 * WORKERS):
            if not left:
                break
            some = states[at : at + 2 * WORKERS]
            trees = [self._switched(state) for state in some]
            # one render tells whether any of the numbers left matters in this state
            steps = {path: _steps(i)[0] for i, path in enumerate(left[:NUMBER_GROUP])}
            quick = self._render([self._changed(tree, steps) for tree in trees])
            for state, tree, (out, _err) in zip(some, trees, quick, strict=True):
                if (
                    len(left) <= NUMBER_GROUP
                    and out is not None
                    and not _changes(_field_map(state.docs), _field_map(self._read(out)))
                    - self.noise
                ):
                    continue
                found, refused = self._search(tree, state.docs, left)
                doubtful.update(refused)
                for path, uses in found.items():
                    report.uses[path], report.verdict[path] = uses, CONDITIONAL
                    when = state.when
                    report.when[path] = when if when == ALL_ON else f"only when {when}"
                left = [p for p in left if p not in found]
        for path in left:
            report.verdict[path] = UNSURE if report.incomplete or path in doubtful else UNUSED

    def _switched(self, state: _State) -> Any:
        tree = copy.deepcopy(self.bare if state.bare else self.marked)
        for path, value in state.switches:
            _set_at(tree, path, value)
        return tree

    def _changed(self, tree: Any, steps: dict[PathKey, int]) -> Any:
        tree = copy.deepcopy(tree)
        for path, step in steps.items():
            _set_at(tree, path, self.numbers[path] + step)
        return tree

    def _render(self, trees: list[Any]) -> list[tuple[str | None, str]]:
        return _render_all(self.report, self.helm, self.a.chart.path, self.work, trees)

    def _read(self, out: str) -> list[_Doc]:
        return _parse(out, self.known)

    def _search(
        self, tree: Any, docs: list[_Doc], paths: list[PathKey]
    ) -> tuple[dict[PathKey, list[Use]], dict[PathKey, str]]:
        """``(uses of the numbers that matter, reason for those that cannot be tested)``."""
        base = _field_map(docs)
        names = {key: _clean(name) for key, name in _real_names(docs).items()}
        found: dict[PathKey, list[Use]] = {}
        refused: dict[PathKey, str] = {}
        groups = [
            (paths[i : i + NUMBER_GROUP], 1) for i in range(0, len(paths), NUMBER_GROUP) if paths
        ]
        while groups:
            plans = [_plan(group, sign) for group, sign in groups]
            answers = iter(
                self._render([self._changed(tree, steps) for plan in plans for steps in plan])
            )
            todo: list[tuple[list[PathKey], int]] = []
            open_changes = []
            for (group, sign), plan in zip(groups, plans, strict=True):
                results = [next(answers) for _ in plan]
                errors = [err for out, err in results if out is None]
                if errors:
                    if len(group) > 1 and not {LIMIT_REACHED, STOPPED} & set(errors):
                        todo += _halves(group)
                    elif sign > 0 and len(group) == 1 and errors[0] != LIMIT_REACHED:
                        todo.append((group, -1))  # refused when larger; perhaps not smaller
                    else:
                        refused.update(dict.fromkeys(group, _refusal(errors[0])))
                    continue
                read = [self._read(out) for out, _err in results if out is not None]
                maps = [_field_map(d) for d in read]
                changed = set().union(*(_changes(base, m) for m in maps)) - self.noise
                index = {
                    (abs(self.numbers[p]), tuple(self._shown_step(p, s[p]) for s in plan)): p
                    for p in group
                }
                unexplained = set()
                for place in sorted(changed):
                    hits = _follow(base.get(place), [m.get(place) for m in maps], index)
                    if not hits:
                        unexplained.add(place)
                    for path, how in hits:
                        found.setdefault(path, []).append(
                            Use(names[place[0]], _clean(place[1]), how)
                        )
                if unexplained:
                    open_changes.append((group, unexplained, read[0]))
            if open_changes:
                # the same values again: what differs now is random or the time
                ((again, _err),) = self._render([tree])
                if again is not None:
                    self.noise |= _changes(base, _field_map(self._read(again)))
            for group, unexplained, new_docs in open_changes:
                places = unexplained - self.noise
                rest = [p for p in group if p not in found]
                if not places or not rest:
                    continue
                if len(group) == 1:
                    new_names = {k: _clean(name) for k, name in _real_names(new_docs).items()}
                    found[group[0]] = _changed_uses(places, new_names | names)
                elif len(rest) == 1:
                    todo.append((rest, 1))
                else:
                    todo += _halves(rest)
            groups = todo
        return {p: _ordered(uses) for p, uses in found.items()}, refused

    def _shown_step(self, path: PathKey, step: int) -> int:
        """The change of the digits: -3 changed by 1 shows as 3 -> 2."""
        value = self.numbers[path]
        return abs(value + step) - abs(value)


class _Texts:
    """Would an empty text be used if somebody set it? Put a marker there and look.

    This is the last step and changes no other verdict: a text can hide other values
    (``override | default name``). Only what shows counts: the marker in a field, or a
    manifest that differs. A text that shows nothing stays "not tested", because another
    text, or a check in the chart, can be the reason.

    All texts together first. Those that show are taken out and the rest is tried again; a
    group that the chart refuses, or that changes something else, is split in halves.

    An empty text can also be what turns a part of the chart on (a license, a token). So all
    texts that go together are set at once, and the switches that did nothing are tried again
    there. ``others`` collects the markers of other values that show only then.
    """

    def __init__(self, tester: _Numbers, probe: _Probe) -> None:
        self.tester, self.report = tester, tester.report
        first = len(probe.leaves)
        self.marks = {first + i: path for i, path in enumerate(probe.texts)}
        self.left = dict.fromkeys(probe.texts, TEXT_NOT_SEEN)  # and why, if that stays so
        self.others: dict[int, tuple[list[Use], str]] = {}
        self.probe = probe
        self.renders = 0
        self.limited = first + len(self.marks) > 99_999  # a marker has five digits

    def test(self, docs: list[_Doc], states: list[_State]) -> None:
        self._work([(_State((), docs, ""), list(self.left))])
        if not self.marks:
            return
        company = self._together(docs)
        # Renders are limited, so first the switches that make the chart show something new.
        base = _field_map(docs).keys()
        new = [state for state in states if _field_map(state.docs).keys() - base]
        old = [state for state in states if state not in new]
        if company is not None:
            self._switched_on(company)
            self._behind(new, company.texts)
            self._switches(company)
            self._behind(old, company.texts)
        alone = tuple(p for p, why in self.left.items() if why != TEXT_REFUSED)
        self._behind([*new, *old], alone)  # one of those texts can hide the others
        self._without_others(states)
        for path, why in self.left.items():
            self.report.verdict[path] = NOT_PROBED
            limit = self.limited and why == TEXT_NOT_SEEN
            self.report.why[path] = f"empty text: {LIMIT_REACHED}" if limit else why

    def _together(self, docs: list[_Doc]) -> _State | None:
        """The chart with every text filled that goes with the others."""
        state = _State((), docs, "")
        refused = {p for p, why in self.left.items() if why == TEXT_REFUSED}
        shown = [p for p in self.marks.values() if p not in self.left]
        groups = [shown, [p for p in self.left if p not in refused]]
        while groups:
            group = groups.pop(0)
            if not group:
                continue
            answers = self._render([self._filled(state, group)])
            if not answers:
                return None
            if answers[0][0] is not None:
                read = self.tester._read(answers[0][0])
                state = _State((), read, OTHER_TEXTS, False, (*state.texts, *group))
            elif len(group) > 1:
                groups[:0] = _split(group)
        if not state.texts:
            return None
        self._shown(state, state.docs)
        return state

    def _switched_on(self, company: _State) -> None:
        """Turn on every switch that goes with the others, and look once behind all of them.

        A chart often refuses some pairs, so turning on really everything fails.
        """
        state = _State((), [], "", False, company.texts)
        groups = [[b for b in self.probe.bools if self.tester.a.raw_at(b) is False]]
        docs: list[_Doc] = []
        refused: list[PathKey] = []
        for again in (False, True):  # a switch can need one that comes after it
            while groups:
                group = groups.pop(0)
                if not group:
                    continue
                more = (*state.switches, *((b, True) for b in group))
                trial = _State(more, [], "", False, company.texts)
                answers = self._render([self._filled(trial, [])])
                if not answers:
                    groups = []
                elif answers[0][0] is not None:
                    state, docs = trial, self.tester._read(answers[0][0])
                elif len(group) > 1 and not again:
                    groups[:0] = _split(group)
                elif not again:
                    refused += group
            groups = [[b] for b in refused]
        if docs:
            self._shown(_State(state.switches, docs, SEVERAL_ON, False, company.texts), docs)

    def _behind(self, states: list[_State], texts: tuple[PathKey, ...]) -> None:
        """One look behind each switch with those texts; nothing is claimed if it fails."""
        for at in range(0, len(states), 2 * WORKERS):
            if not texts or not (self.left or self._vague()):
                return
            part = [
                _State(state.switches, [], _both(state.when), state.bare, texts)
                for state in states[at : at + 2 * WORKERS]
            ]
            answers = self._render([self._filled(state, []) for state in part])
            for state, (out, _err) in zip(part, answers, strict=False):
                if out is not None:
                    self._shown(state, self.tester._read(out))

    def _without_others(self, states: list[_State]) -> None:
        """Leave "and other empty texts" out of a condition when they are not needed."""
        when = self.report.when
        todo = [
            (state, found)
            for state in states
            if (found := [p for p in self.marks.values() if when.get(p) == _only(state)])
        ]
        for at in range(0, len(todo), 2 * WORKERS):
            part = todo[at : at + 2 * WORKERS]
            answers = self._render([self._filled(state, found) for state, found in part])
            for (state, found), (out, _err) in zip(part, answers, strict=False):
                shown = set() if out is None else _scan(self.tester._read(out)).keys()
                for n in shown & self.marks.keys():
                    if self.marks[n] in found:
                        text = state.when
                        when[self.marks[n]] = text if text == ALL_ON else f"only when {text}"

    def _switches(self, state: _State) -> None:
        """Flip the switches without effect again, now with those texts."""
        verdict, why = self.report.verdict, self.report.why
        switches = [
            b
            for b in self.probe.bools
            if verdict.get(b) == UNUSED
            or (verdict.get(b) == NOT_PROBED and why.get(b, "").startswith("switch: Helm could"))
        ]
        noise: set[_Place] | None = None
        flipped = [((b, not self.tester.a.raw_at(b)),) for b in switches]
        groups = [tuple(x for one in flipped for x in one)] if len(flipped) > 1 else []
        groups += flipped
        for at in range(0, len(groups), 2 * WORKERS):
            some = [
                _State(group, [], "", False, state.texts) for group in groups[at : at + 2 * WORKERS]
            ]
            answers = self._render([self._filled(one, []) for one in some])
            for one, (out, _err) in zip(some, answers, strict=False):
                if out is None:
                    continue
                docs = self.tester._read(out)
                changed = _changes(_field_map(state.docs), _field_map(docs))
                if changed and noise is None:
                    noise = self._noise(state)
                changed -= noise or set()
                if not changed:
                    if len(one.switches) > 1:
                        return  # all of them together change nothing
                    continue
                if len(one.switches) > 1:
                    continue
                ((path, value),) = one.switches
                label = ".".join(str(x) for x in path)
                when = f"{label}={str(value).lower()} and {OTHER_TEXTS}"
                names = _real_names(docs) | _real_names(state.docs)
                resources = sorted({_clean(names[place[0]]) for place in changed})
                self.report.uses[path] = [
                    Use(r, f"when {label} = {str(value).lower()}", HOW_FLIP) for r in resources
                ]
                self.report.verdict[path] = CONDITIONAL
                self.report.when[path] = f"only when {OTHER_TEXTS}"
                self.report.why.pop(path, None)
                self._shown(_State(one.switches, docs, when, False, state.texts), docs)

    def _work(self, queue: list[tuple[_State, list[PathKey]]]) -> None:
        noise: dict[int, set[_Place]] = {}
        while queue and self.left and not self.limited:
            batch = [(s, [p for p in g if p in self.left]) for s, g in queue[: 2 * WORKERS]]
            batch = [(state, group) for state, group in batch if group]
            queue = queue[2 * WORKERS :]
            answers = self._render([self._filled(state, group) for state, group in batch])
            for (state, group), (out, err) in zip(batch, answers, strict=False):
                if out is None:
                    if len(group) > 1:
                        queue += [(state, half) for half in _split(group)]
                    elif not state.when and "limit" not in err:
                        self.left[group[0]] = TEXT_REFUSED
                    continue
                docs = self.tester._read(out)
                shown = self._shown(state, docs)
                rest = [p for p in group if p not in shown and p in self.left]
                if shown:
                    queue.append((state, rest))
                    continue
                changed = _changes(_field_map(state.docs), _field_map(docs))
                if changed and rest and id(state) not in noise:
                    noise[id(state)] = self._noise(state)
                changed -= noise.get(id(state), set())
                if changed and len(rest) == 1:
                    names = _real_names(docs) | _real_names(state.docs)
                    names = {key: _clean(name) for key, name in names.items()}
                    self._found(state, rest[0], _changed_uses(changed, names))
                elif changed and rest:
                    queue += [(state, half) for half in _split(rest)]

    def _render(self, trees: list[Any]) -> list[tuple[str | None, str]]:
        """Nothing at all when the limit is near: it must not end the check for others."""
        self.renders += len(trees)
        report = self.report
        late = time.monotonic() - report.started > MAX_SECONDS * 0.8
        if self.renders > TEXT_BUDGET or report.renders + len(trees) > MAX_RENDERS or late:
            self.limited = True
            return []
        return self.tester._render(trees)

    def _filled(self, state: _State, group: list[PathKey]) -> Any:
        tree = self.tester._switched(state)
        chosen = {*group, *state.texts}
        for n, path in self.marks.items():
            if path in chosen:
                _set_at(tree, path, f"VTZ{n:05d}Z")
        return tree

    def _shown(self, state: _State, docs: list[_Doc]) -> set[PathKey]:
        hits = _scan(docs)
        if state.texts:
            for n in hits.keys() - self.marks.keys():
                if n not in self.others or self.others[n][1] == SEVERAL_ON:
                    self.others[n] = (hits[n], state.when)
        shown = {self.marks[n]: uses for n, uses in hits.items() if n in self.marks}
        for path, uses in shown.items():
            if path in self.left or path in self._vague():
                self._found(state, path, uses)
        return set(shown)

    def _found(self, state: _State, path: PathKey, uses: list[Use]) -> None:
        self.left.pop(path, None)
        self.report.uses[path] = uses
        self.report.verdict[path] = CONDITIONAL if state.when else USED
        if state.when:
            when = state.when
            self.report.when[path] = when if when == ALL_ON else f"only when {when}"

    def _vague(self) -> set[PathKey]:
        """Texts that showed behind several switches; one switch alone says more."""
        when = self.report.when
        return {p for p in self.marks.values() if when.get(p) == f"only when {SEVERAL_ON}"}

    def _noise(self, state: _State) -> set[_Place]:
        """What differs when the same values are rendered again: random, or the time."""
        answers = self._render([self._filled(state, [])])
        if not answers or answers[0][0] is None:
            return set(_field_map(state.docs))
        return _changes(_field_map(state.docs), _field_map(self.tester._read(answers[0][0])))


def _both(when: str) -> str:
    return f"{when.removeprefix('only when ')} and {OTHER_TEXTS}"


def _only(state: _State) -> str:
    return f"only when {_both(state.when)}"


def _split(group: list[PathKey]) -> list[list[PathKey]]:
    middle = len(group) // 2
    return [group[:middle], group[middle:]]


def _steps(index: int) -> tuple[int, int, int]:
    """Three changes from 1 to MAX_STEP, different for every index below NUMBER_GROUP."""
    first, rest = index % MAX_STEP, index // MAX_STEP
    return first + 1, rest % MAX_STEP + 1, rest // MAX_STEP % MAX_STEP + 1


def _plan(group: list[PathKey], sign: int) -> list[dict[PathKey, int]]:
    """The renders for a group: how much each number changes in each of them."""
    if len(group) == 1:
        return [{group[0]: sign}]
    return [{path: _steps(i)[turn] for i, path in enumerate(group)} for turn in range(3)]


def _halves(group: list[PathKey]) -> list[tuple[list[PathKey], int]]:
    middle = len(group) // 2
    return [(group[:middle], 1), (group[middle:], 1)]


def _refusal(error: str) -> str:
    """Why a number was not tested. Helm's own text could show the number, so it is left out."""
    if error in (LIMIT_REACHED, STOPPED) or "limit of" in error:
        return f"number: {error}"
    return NUMBERS_REFUSED


def _follow(
    old: str | None,
    new: Sequence[str | None],
    index: dict[tuple[int, tuple[int, ...]], PathKey],
) -> list[tuple[PathKey, str]]:
    """The numbers that explain a changed field completely, or nothing."""
    if old is None or any(text is None for text in new):
        return []
    how_exact, how_part = HOW_EXACT, HOW_PART
    texts = [old, *(text for text in new if text is not None)]
    decoded = [_b64_text(text) for text in texts]
    if all(decoded):
        texts, how_exact, how_part = [d for d in decoded if d], HOW_B64, HOW_B64
    if len({_DIGITS.sub("#", text) for text in texts}) != 1:
        return []
    hits: list[tuple[PathKey, str]] = []
    alone = _DIGITS.fullmatch(texts[0].removeprefix("-"))
    for shown in zip(*(_DIGITS.findall(text) for text in texts), strict=True):
        first, *others = (float(x) for x in shown)  # Helm writes 1000000 as 1e+06
        steps = tuple(x - first for x in others)
        if not any(steps):
            continue
        path = index.get((first, steps))  # type: ignore[arg-type]
        if path is None:
            return []
        hits.append((path, how_exact if alone else how_part))
    return hits


def _changed_uses(places: set[_Place], names: dict[tuple[str, str, int], str]) -> list[Use]:
    """What one number changes when no field shows it: a loop, a comparison, a hash."""
    whole = {key for key, name in places if not name}
    uses = [Use(names[key], "(the whole resource)", HOW_CHANGE) for key in sorted(whole)]
    uses += [
        Use(names[key], _clean(name), HOW_CHANGE)
        for key, name in sorted(places)
        if key not in whole
    ]
    return uses[:20]


def _ordered(uses: list[Use]) -> list[Use]:
    """Without repeats, the fields that hold just the number first."""
    unique = list(dict.fromkeys(uses))
    return sorted(unique, key=lambda use: use.how != HOW_EXACT)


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
    states: list[_State],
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
            out, _err = _counted(report, helm, a.chart.path, vfile, work)
        finally:
            vfile.unlink()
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
        on = tuple((parent, True) for parent in parents)
        states.append(
            _State((*on, (bpath, not a.raw_at(bpath))), docs, f"{label}={state} and {names}=true")
        )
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


def _add_empties(
    helm: str,
    a: Analysis,
    bare: Any,
    probe: _Probe,
    base_kinds: Counter[str],
    work: Path,
    report: UsageReport,
    known: dict[str, _Doc],
) -> tuple[Any, dict[int, list[Use]]]:
    """Put a marked entry in every empty map and list that the chart accepts it in.

    All together first. A group that breaks the chart, or makes it leave out a resource, is
    split in halves until the values behind that are found; the rest keep their entries.
    Returns the values with those entries, and the values that decide what is rendered.
    """
    marked = copy.deepcopy(bare)
    deciding: dict[int, list[Use]] = {}
    spent = 0

    def with_entries(tree: Any, group: list[int]) -> Any:
        tree = copy.deepcopy(tree)
        for n in group:
            _set_at(tree, probe.leaves[n][0], copy.deepcopy(probe.empties[n]))
        return tree

    def split(group: list[int]) -> list[list[int]]:
        middle = len(group) // 2
        return [group[:middle], group[middle:]]

    def fine(missing: Counter[str] | None) -> bool:
        return missing is not None and not missing

    def give_up(group: list[int], err: str) -> None:
        limit = err in (LIMIT_REACHED, STOPPED) or "limit of" in err
        for n in group:
            why = f"empty map or list: {err}" if limit else EMPTY_REFUSED
            probe.why[probe.leaves[n][0]] = why

    def test(groups: list[list[int]]) -> list[tuple[Counter[str] | None, str]]:
        """For each group: the kinds that are missing with it (None: it did not render)."""
        nonlocal spent
        spent += len(groups)
        trees = [with_entries(marked, group) for group in groups]
        return [
            (None if out is None else base_kinds - _kinds(_parse(out, known)), err)
            for out, err in _render_all(report, helm, a.chart.path, work, trees)
        ]

    groups = [list(probe.empties)] if probe.empties else []
    while groups:
        if spent + len(groups) > EMPTY_BUDGET:
            give_up([n for group in groups for n in group], LIMIT_REACHED)
            report.incomplete = report.limit_reached = True
            break
        accepted: list[list[int]] = []
        halves: list[list[int]] = []
        for group, (missing, err) in zip(groups, test(groups), strict=True):
            if fine(missing):
                accepted.append(group)
            elif len(group) > 1 and err not in (LIMIT_REACHED, STOPPED):
                halves += split(group)
            elif missing:
                path = probe.leaves[group[0]][0]
                name = ".".join(str(x) for x in path)
                deciding[group[0]] = [Use(kind, name, HOW_SELECT) for kind in sorted(missing)]
            else:
                give_up(group, err)
        together = [n for group in accepted for n in group]
        if len(accepted) > 1 and not fine(test([together])[0][0]):
            # each group is fine alone, but not with the others: one after the other
            for group in accepted:
                missing, err = test([group])[0]
                if fine(missing):
                    marked = with_entries(marked, group)
                elif len(group) > 1 and err not in (LIMIT_REACHED, STOPPED):
                    halves += split(group)
                else:
                    give_up(group, err)
        else:
            marked = with_entries(marked, together)
        groups = halves
    return marked, deciding


def _own_values(a: Analysis, report: UsageReport) -> Any:
    """The values without what Helm itself writes into ``<subchart>.global``.

    Helm copies every ``global`` value into each subchart, over what is there, and gives
    each subchart an empty ``global``. Those are not values that somebody set: they are
    tested, and reported, once, at the place they come from. Helm adds them again.
    """
    values = copy.deepcopy(a.result.values)

    def at(tree: Any, path: PathKey) -> Any:
        for part in path:
            tree = tree.get(part) if isinstance(tree, dict) else None
        return tree

    def drop_copies(node: dict[Any, Any], path: PathKey, source: Any, origin: PathKey) -> None:
        for key in [k for k in node if k in source]:
            ours, theirs = node[key], source[key]
            if isinstance(ours, dict) and isinstance(theirs, dict) and theirs:
                drop_copies(ours, (*path, key), theirs, (*origin, key))
                if ours:
                    continue
            elif type(ours) is not type(theirs) or ours != theirs:
                continue
            del node[key]
            report.copies[(*path, key)] = (*origin, key)

    prefixes = {tuple(sub.path_prefix) for sub in a.subcharts_enabled}
    for prefix in sorted(prefixes, key=len, reverse=True):
        around = [p for p in prefixes if p != prefix and prefix[: len(p)] == p]
        above = max(around, key=len, default=())
        section, path = at(values, prefix), (*prefix, "global")
        ours = at(section, ("global",))
        if not isinstance(ours, dict):
            continue
        theirs = at(a.result.values, (*above, "global"))
        if ours and isinstance(theirs, dict):
            drop_copies(ours, path, theirs, (*above, "global"))
        elif not ours and not a.result.history.get(path):
            report.why[path] = ADDED_BY_HELM
        else:
            continue
        if not ours:
            del section["global"]
        if not section and not a.result.history.get(prefix):
            del at(values, prefix[:-1])[prefix[-1]]  # Helm made the section for its global
    return values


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
    bare = probe.build(_own_values(a, report))
    report.secret_numbers = [n for p, n in probe.numbers.items() if a.is_sensitive(p)]
    count = len(probe.leaves) + len(probe.numbers)
    if count > MAX_LEAVES:
        return UsageReport(False, f"Too many values to probe ({count}).")
    with tempfile.TemporaryDirectory(prefix="vt-usage-") as tmp:
        work = Path(tmp)
        vfile = work / "probe.yaml"
        # what the chart renders with the real values: probes must not lose any of it
        _write_values(vfile, a.result.values)
        real_out, _err = _counted(report, helm, a.chart.path, vfile, work)
        real_docs = _parse(real_out, known) if real_out is not None else []
        real_kinds = _kinds(real_docs)
        _REAL_NAMES.set(_real_names(real_docs))

        _write_values(vfile, bare)
        base_out, err = _counted(report, helm, a.chart.path, vfile, work)
        base_docs = _parse(base_out, known) if base_out is not None else []
        selectors: dict[int, list[Use]] = {}
        if real_kinds and (base_out is None or real_kinds - _kinds(base_docs)):
            selectors = _find_selectors(helm, a, bare, probe, real_kinds, work, report, known)
            for n in selectors:  # selector values keep their real value from now on
                path, original = probe.leaves[n]
                _set_at(bare, path, original)
            _write_values(vfile, bare)
            base_out, err = _counted(report, helm, a.chart.path, vfile, work)
            base_docs = _parse(base_out, known) if base_out is not None else []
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
        bare_fp = _doc_fingerprints(base_docs)
        marked, deciding = _add_empties(
            helm, a, bare, probe, _kinds(base_docs), work, report, known
        )
        selectors |= deciding
        if selectors:
            report.notes.append(
                f"{len(selectors)} value(s) decide what the chart renders "
                "and were kept as they are."
            )
        if marked != bare:
            _write_values(vfile, marked)
            full_out, _err = _counted(report, helm, a.chart.path, vfile, work)
            if full_out is None:  # random, or the limit: go on without the entries
                marked = bare
            else:
                base_docs = _parse(full_out, known)
                # a value can be the default for an empty map: seen in either render counts
                seen_base = _scan(base_docs) | seen_base
        if len(probe.bools) > max_flips:
            report.incomplete = True
            report.notes.append(
                f"{len(probe.bools)} on/off switches found; "
                f"{max_flips} were flipped one by one, all were turned on together once."
            )
        states: list[_State] = []
        base_fp = _doc_fingerprints(base_docs)
        flip_seen, flip_when = _flip_effects(
            helm,
            a,
            marked,
            probe,
            base_fp,
            work,
            report,
            known,
            max_flips,
            states,
            bare,
            bare_fp,
            real_docs,
        )
        nested_seen, nested_when = _nested_flips(
            helm, a, marked, probe, work, report, known, states
        )
        with_all_on: list[_State] = []
        all_on = _all_on_pass(helm, a, marked, probe, work, report, known, with_all_on, bare)
        tester = _Numbers(helm, a, marked, probe.numbers, work, report, known, bare)
        tester.test(base_docs, [*states, *with_all_on])
        texts = _Texts(tester, probe)
        texts.test(base_docs, [*states, *with_all_on])

    for n, (path, _orig) in enumerate(probe.leaves):
        if path in probe.why:  # an empty map or list that the chart refused
            report.verdict[path] = NOT_PROBED
            report.why[path] = probe.why[path]
        elif n in selectors:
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
            report.when[path] = ALL_ON
        elif n in texts.others:
            report.uses[path], when_shown = texts.others[n]
            report.verdict[path] = CONDITIONAL
            report.when[path] = f"only when {when_shown}"
        elif n in probe.empties and report.empties_refused:
            report.verdict[path], report.why[path] = UNSURE, EMPTY_UNSURE
        else:
            report.verdict[path] = UNSURE if report.incomplete else UNUSED
    if report.incomplete:  # like every other value: a part that did not render may use them
        for path in probe.bools:
            if report.verdict.get(path) == UNUSED:
                report.verdict[path] = UNSURE
    for path in probe.skipped:
        report.verdict[path] = NOT_PROBED
        report.why[path] = probe.why[path]
    refused = {
        name: sum(1 for p, why in report.why.items() if why == reason)
        for reason, name in (
            (NUMBERS_REFUSED, "number(s)"),
            (EMPTY_REFUSED, "empty map(s) or list(s)"),
        )
    }
    if any(refused.values()):
        report.notes.append(
            "The chart did not accept the probe values, so these were not tested: "
            + ", ".join(f"{count} {name}" for name, count in refused.items() if count)
            + "."
        )
    if report.limit_reached:
        report.notes.append(
            f"The check stopped at its limit of {MAX_RENDERS} renders or {MAX_SECONDS} seconds, "
            "so some values were not tested."
        )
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
