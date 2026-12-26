"""Run the real ValueTrace engine and expose redaction-safe accessors for the UI.

``run_analysis`` mirrors the orchestration in the engine CLI (load defaults, load
``-f`` files, parse ``--set*``, discover subcharts, ``trace_values``, schema checks)
using only engine functions. No merge, precedence or provenance logic lives here;
``tests/test_parity.py`` guards against drift from the engine CLI and from Helm.

Redaction contract: every value that reaches a screen goes through
``Analysis.show`` / ``Analysis.preview``, which apply the engine's ``redact_value``.
Raw values are available only through ``raw_at`` and are used for comparisons
(type detection, diff equality) but never rendered.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from . import engine_api as eng
from .config import AnalysisRequest, RedactionPolicy
from .engine_api import PathKey
from .helm import HelmInfo
from .trace import TraceDoc, doc_from_explain_json

MISSING: Any = object()
REDACTED_TEXT = "<redacted>"


class AnalysisError(Exception):
    """A failure that should be shown to the user without a traceback."""

    def __init__(self, message: str, kind: str = "input") -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind  # "input" | "chart" | "internal"


@dataclass(frozen=True)
class ChartInfo:
    path: Path
    name: str
    version: str
    app_version: str
    api_version: str
    chart_type: str
    description: str


@dataclass(frozen=True)
class FileStamp:
    mtime_ns: int
    size: int


@dataclass(frozen=True)
class Layer:
    """One source in precedence order (index 0 is lowest precedence)."""

    label: str  # exact source label the engine records in its history
    display: str
    kind: str  # "subchart-default" | "default" | "values-file" | "set"
    source_type: str
    file: Path | None = None
    detail: str = ""  # e.g. the key a --set option targets (never its value)
    stamp: FileStamp | None = None


@dataclass(frozen=True)
class ChildInfo:
    segment: str | int
    path: PathKey
    kind: str
    count: int | None
    preview: str
    sensitive: bool


@dataclass
class Stats:
    leaf_count: int = 0
    overridden: int = 0
    sensitive: int = 0
    unknown: int = 0
    missing: int = 0
    schema_errors: int = 0
    denied: int = 0


def value_kind(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if value is None:
        return "null"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "string"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    return type(value).__name__


def strict_equal(a: Any, b: Any) -> bool:
    """Equality that does not conflate ``1``, ``1.0`` and ``True``."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(strict_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(strict_equal(x, y) for x, y in zip(a, b, strict=True))
    return bool(a == b)


def lookup(value: Any, path: PathKey) -> Any:
    """Navigate a path through dicts/lists; ``MISSING`` when absent."""
    for segment in path:
        if isinstance(segment, int):
            if not isinstance(value, list) or not 0 <= segment < len(value):
                return MISSING
        elif not isinstance(value, dict) or segment not in value:
            return MISSING
        value = value[segment]
    return value


def format_scalar(value: Any, limit: int = 60) -> str:
    """Compact single-line, terminal-safe rendering of a scalar."""
    if value is None:
        text = "null"
    elif isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, str):
        text = json.dumps(value, ensure_ascii=False)
    elif isinstance(value, (int, float)):
        text = repr(value)
    else:
        text = json.dumps(value, ensure_ascii=False, default=str)
    text = eng.terminal_safe(text)
    return text if len(text) <= limit else text[: max(1, limit - 1)] + "…"


def compact(value: Any, limit: int = 60) -> str:
    """One-line summary of any (already redacted) value."""
    if isinstance(value, dict):
        n = len(value)
        return "{}" if not n else f"{{{n} key{'s' if n != 1 else ''}}}"
    if isinstance(value, list):
        n = len(value)
        return "[]" if not n else f"[{n} item{'s' if n != 1 else ''}]"
    return format_scalar(value, limit)


def display(value: Any, limit: int = 60) -> str:
    """Compact text for an already-redacted value; the redaction marker is never quoted."""
    if isinstance(value, str) and value == REDACTED_TEXT:
        return REDACTED_TEXT
    return compact(value, limit)


def _chart_file(chart: Path, name: str) -> Path:
    """The chart's own file; a link is followed only when it stays inside the chart (B12)."""
    try:
        return eng.chart_file(chart, name)
    except eng.UnsafeChartLink as exc:
        raise AnalysisError(f"Link not followed: {exc.detail}", "chart") from None


def validate_chart(path: Path) -> ChartInfo:
    """Same validation the engine CLI performs before analysing a chart directory."""
    chart = path.expanduser()
    try:
        chart = chart.resolve()
    except OSError as exc:
        raise AnalysisError(f"Cannot access path: {exc.strerror}", "input") from None
    if not chart.exists():
        raise AnalysisError(f"Path does not exist: {chart}", "input")
    if not chart.is_dir():
        raise AnalysisError(
            f"Not a directory: {chart} (open a chart archive from the command line: vt CHART.tgz)",
            "input",
        )
    chart_yaml = _chart_file(chart, "Chart.yaml")
    if not chart_yaml.is_file():
        raise AnalysisError(f"No Chart.yaml in {chart}: not a Helm chart", "chart")
    try:
        meta, _, _ = eng.load_values_file(chart_yaml)
    except eng.ValueTraceError as exc:
        raise AnalysisError(f"Malformed Chart.yaml in {chart}: {exc}", "chart") from None
    if not all(isinstance(meta.get(k), str) and meta[k] for k in ("name", "apiVersion")):
        raise AnalysisError(f"Malformed Chart.yaml in {chart}: name/apiVersion required", "chart")
    return ChartInfo(
        path=chart,
        name=meta["name"],
        version=str(meta.get("version", "")),
        app_version=str(meta.get("appVersion", "")),
        api_version=meta["apiVersion"],
        chart_type=str(meta.get("type", "application")),
        description=str(meta.get("description", "")),
    )


def _stamp(path: Path) -> FileStamp | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return FileStamp(st.st_mtime_ns, st.st_size)


def short_path(path: Path, chart_dir: Path) -> str:
    if eng.is_piped(path):
        return eng.values_label(path)
    candidates = [str(path)]
    with contextlib.suppress(ValueError):
        candidates.append(str(path.relative_to(chart_dir)))
    try:
        rel = os.path.relpath(path, Path.cwd())
        if not rel.startswith(".."):
            candidates.append(rel)
    except ValueError:
        pass
    home = str(Path.home())
    if str(path).startswith(home + os.sep):
        candidates.append("~" + str(path)[len(home) :])
    return min(candidates, key=len)


@dataclass
class Analysis:
    request: AnalysisRequest
    chart: ChartInfo
    helm: HelmInfo
    result: Any  # engine TraceResult
    layers: list[Layer]
    patterns: list[str] | None  # None => redaction disabled
    subcharts_all: list[Any]
    subcharts_enabled: list[Any]
    denied: list[Any]
    declared_dependencies: list[dict[str, Any]] = field(default_factory=list)
    base_patterns: list[str] | None = None  # patterns without what this setup's values add
    # (file, line, key) of integers Helm does not keep exactly (above 2**53)
    rounded_numbers: list[tuple[str, int, str]] = field(default_factory=list)
    # Keeps unpacked charts/*.tgz files readable; removed when this object goes away.
    unpacked: Any = field(default=None, repr=False)
    _trace_cache: dict[PathKey, TraceDoc] = field(default_factory=dict, repr=False)
    _all_paths: list[PathKey] | None = field(default=None, repr=False)
    _leaves: list[PathKey] | None = field(default=None, repr=False)
    _sensitive_cache: dict[PathKey, bool] = field(default_factory=dict, repr=False)

    # ----- redaction ---------------------------------------------------------
    @property
    def redaction_enabled(self) -> bool:
        return self.patterns is not None

    def redact(self, value: Any, path: PathKey) -> Any:
        if self.patterns is None:
            return value
        return eng.redact_value(value, path, self.patterns)

    def is_sensitive(self, path: PathKey) -> bool:
        """True when the engine's redaction policy masks this path."""
        cached = self._sensitive_cache.get(path)
        if cached is None:
            # Probe with the real value: a URL with a password is secret under any name,
            # and a boolean never is. Containers are probed by name only.
            raw = self.raw_at(path)
            value = 0 if raw is MISSING or isinstance(raw, (dict, list)) else raw
            patterns = self.patterns or list(eng.DEFAULT_SENSITIVE_PATTERNS)
            cached = eng.redact_value(value, path, patterns) == eng.REDACTED
            if cached and isinstance(raw, dict):  # a section with a plain setting stays open
                cached = eng.redact_value(raw, path, patterns) == eng.REDACTED
            if len(self._sensitive_cache) > 200_000:
                self._sensitive_cache.clear()
            self._sensitive_cache[path] = cached
        return cached

    def is_sensitive_name(self, path: PathKey) -> bool:
        """True when the path's names alone (not its value) make it secret."""
        patterns = self.patterns or list(eng.DEFAULT_SENSITIVE_PATTERNS)
        return eng.redact_value(0, path, patterns) == eng.REDACTED

    def show(self, path: PathKey) -> Any:
        """Redacted value at ``path`` (safe to render)."""
        raw = self.raw_at(path)
        return MISSING if raw is MISSING else self.redact(raw, path)

    # ----- value tree --------------------------------------------------------
    @property
    def values(self) -> dict[str, Any]:
        return self.result.values

    def raw_at(self, path: PathKey) -> Any:
        return lookup(self.result.values, path) if path else self.result.values

    def preview(self, path: PathKey, limit: int = 60) -> str:
        raw = self.raw_at(path)
        if raw is MISSING:
            return "<absent>"
        if self.redaction_enabled and self.is_sensitive(path):
            return REDACTED_TEXT
        return compact(raw, limit)

    def child_segments(self, path: PathKey = ()) -> list[str | int]:
        """Child keys/indexes of a node (dict keys sorted; list indexes in order)."""
        raw = self.raw_at(path)
        if isinstance(raw, dict):
            return sorted(raw)
        if isinstance(raw, list):
            return list(range(len(raw)))
        return []

    def child_info(self, path: PathKey, segment: str | int) -> ChildInfo:
        raw = self.raw_at(path)
        child = raw[segment]  # type: ignore[index]
        child_path = (*path, segment)
        sensitive = self.redaction_enabled and self.is_sensitive(child_path)
        count = len(child) if isinstance(child, (dict, list)) else None
        return ChildInfo(
            segment,
            child_path,
            value_kind(child),
            count,
            REDACTED_TEXT if sensitive else compact(child),
            sensitive,
        )

    def children(self, path: PathKey = ()) -> list[ChildInfo]:
        return [self.child_info(path, seg) for seg in self.child_segments(path)]

    @property
    def leaf_paths(self) -> list[PathKey]:
        """Same row set as the engine CLI table (lists and empty maps are leaves)."""
        if self._leaves is None:
            flat = eng.flatten_values(self.result.values)
            self._leaves = sorted(flat, key=eng.path_text)
        return self._leaves

    @property
    def all_paths(self) -> list[PathKey]:
        """Every node (containers, leaves and list items), for search."""
        if self._all_paths is None:
            found: list[PathKey] = []
            stack: list[tuple[PathKey, Any]] = [((), self.result.values)]
            while stack:
                path, value = stack.pop()
                if path:
                    found.append(path)
                if isinstance(value, dict):
                    stack.extend(((*path, k), v) for k, v in value.items())
                elif isinstance(value, list):
                    stack.extend(((*path, i), v) for i, v in enumerate(value))
            self._all_paths = sorted(found, key=eng.path_text)
        return self._all_paths

    # ----- provenance --------------------------------------------------------
    def trace(self, path: PathKey) -> TraceDoc:
        cached = self._trace_cache.get(path)
        if cached is not None:
            return cached

        def redactor(value: Any, p: PathKey) -> Any:
            return self.redact(value, p)

        text = eng.format_explain(eng.path_text(path), path, self.result, redactor, "json")
        doc = doc_from_explain_json(text, path)
        if len(self._trace_cache) > 512:
            self._trace_cache.clear()
        self._trace_cache[path] = doc
        return doc

    def events_for(self, path: PathKey) -> list[tuple[PathKey, Any]]:
        history = self.result.history
        if hasattr(history, "related_events"):
            return history.related_events(path)
        return [(path, a) for a in history.get(path, [])]

    def assignment_count(self, path: PathKey) -> int:
        return len(self.events_for(path))

    def final_location(self, path: PathKey) -> str | None:
        final = eng.final_assignment(path, self.result.history)
        return final.location if final is not None else None

    def layer_index(self, label: str) -> int | None:
        for i, layer in enumerate(self.layers):
            if layer.label == label:
                return i
        return None

    def short_location(self, location: str | None) -> str:
        """Shorten an engine ``label[:line]`` location using the layer display names."""
        if not location:
            return "-"
        label, sep, line = location.rpartition(":")
        if sep and line.isdigit():
            index = self.layer_index(label)
            if index is not None:
                return f"{self.layers[index].display}:{line}"
        index = self.layer_index(location)
        return self.layers[index].display if index is not None else eng.terminal_safe(location)

    def compute_stats(self) -> Stats:
        stats = Stats(leaf_count=len(self.leaf_paths))
        for path in self.leaf_paths:
            if self.assignment_count(path) > 1:
                stats.overridden += 1
            if self.is_sensitive(path):
                stats.sensitive += 1
        stats.unknown = len(self.result.unknown)
        stats.missing = len(self.result.missing)
        stats.schema_errors = len(self.result.schema_errors)
        stats.denied = len(self.denied)
        return stats


def _set_groups(request: AnalysisRequest) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {
        k: [] for k in ("set", "set-string", "set-file", "set-json", "set-literal")
    }
    for option in request.set_options:
        groups[option.kind].append(option.raw)
    return groups


def _unique_labels(files: tuple[Path, ...]) -> list[str]:
    seen: dict[str, int] = {}
    labels = []
    for file in files:
        base = eng.values_label(file)
        seen[base] = seen.get(base, 0) + 1
        labels.append(base if seen[base] == 1 else f"{base} [{seen[base]}]")
    return labels


def build_patterns(policy: RedactionPolicy) -> list[str] | None:
    if not policy.enabled:
        return None
    patterns = list(eng.DEFAULT_SENSITIVE_PATTERNS)
    patterns.extend(policy.extra_patterns)
    patterns.extend("path:" + p for p in policy.extra_paths)
    return patterns


def run_analysis(
    request: AnalysisRequest,
    redaction: RedactionPolicy | None = None,
    helm: HelmInfo | None = None,
) -> Analysis:
    """Resolve values with the real engine. Raises ``AnalysisError`` on bad input."""
    redaction = redaction or RedactionPolicy()
    helm = helm or HelmInfo(None, None, None, "not checked")
    for path in request.values_files:
        if path.is_dir():
            # C9: the safe-input check said "Unsafe or changing local input".
            raise AnalysisError(f"{path} is a folder; -f needs a values file", "input")
    try:
        # Helm 3 reads only the first YAML document of a values file, Helm 4 all.
        # Without a known Helm every rule is that of Helm 3.
        with eng.helm3_values_documents(helm.major != 4), eng.collect_rounded_numbers() as rounded:
            analysis = _run(request, redaction, helm)
        analysis.rounded_numbers = list(dict.fromkeys(rounded))
        return analysis
    except AnalysisError:
        raise
    except eng.ChartError as exc:
        raise AnalysisError(eng.terminal_safe(str(exc)), "chart") from None
    except eng.ValueTraceError as exc:
        raise AnalysisError(eng.terminal_safe(str(exc)), "input") from None
    except (RecursionError, MemoryError):
        raise AnalysisError(
            "Analysis failed: input too deeply nested or too large", "internal"
        ) from None
    except Exception:  # mirrors the engine CLI: never leak values through tracebacks
        raise AnalysisError(
            "Internal error: analysis failed (details suppressed to protect values)", "internal"
        ) from None


def _run(request: AnalysisRequest, redaction: RedactionPolicy, helm: HelmInfo) -> Analysis:
    chart_info = validate_chart(request.chart)
    chart = chart_info.path

    default_path = _chart_file(chart, "values.yaml")
    default_stamp = _stamp(default_path)
    if default_path.is_file():
        default_values, default_lines, default_cols = eng.load_values_file(default_path)
    else:
        default_values, default_lines, default_cols = {}, {}, {}

    labels = _unique_labels(request.values_files)
    overrides = []
    stamps: list[FileStamp | None] = []
    for value_path, label in zip(request.values_files, labels, strict=True):
        stamps.append(_stamp(value_path.resolve()))
        values, lines, cols = eng.load_values_file(value_path.resolve())
        overrides.append((values, label, lines, cols))

    denied = eng.find_denied_sources(list(request.values_files), list(request.deny_source))

    reference_values = reference_source = None
    if request.reference_values is not None:
        reference_values, _, _ = eng.load_values_file(request.reference_values.resolve())
        reference_source = eng.values_label(request.reference_values)

    groups = _set_groups(request)
    set_entries = eng.parse_all_set_arguments(
        set_args=groups["set"],
        set_string_args=groups["set-string"],
        set_file_args=groups["set-file"],
        set_json_args=groups["set-json"],
        set_literal_args=groups["set-literal"],
        helm_major_version=helm.major,
    )
    if request.deny_cli_overrides:
        for kind, flag in (
            ("set", "--set"),
            ("set-json", "--set-json"),
            ("set-string", "--set-string"),
            ("set-file", "--set-file"),
            ("set-literal", "--set-literal"),
        ):
            for index, _ in enumerate(groups[kind], 1):
                denied.append(eng.DeniedSource(f"{flag}[{index}]", "--deny-cli-overrides"))

    # The Files view opens subchart files later, so unpacked packages must live as
    # long as this analysis does; the folder is deleted together with the result.
    unpacked = tempfile.TemporaryDirectory(prefix="valuetrace-charts-")
    subcharts = eng.discover_subcharts(chart, displayed_chart=chart, unpack_to=Path(unpacked.name))
    options: dict[str, Any] = {
        "default_values": default_values,
        "default_source": str(default_path),
        "default_lines": default_lines,
        "overrides": overrides,
        "set_arguments": (),
        "reference_values": reference_values,
        "reference_source": reference_source,
        "helm_major_version": helm.major,
        "default_cols": default_cols,
        "extra_set_entries": set_entries if set_entries else None,
        "subcharts": subcharts,
    }
    result = eng.trace_values(**options)
    subcharts_enabled = result.subcharts

    schema = eng.load_schema(chart)
    schema_errors = []
    if schema is not None:
        schema_errors = eng.validate_schema_values(result.values, schema)
        if result.unknown and request.reference_values is None:
            result.unknown = [
                u
                for u in result.unknown
                if not eng.schema_permits_key(schema, u.key, getattr(u, "path", None))
            ]
    if request.reference_values is None:
        # B6, N2: the engine's rule; a key a template names is not unknown, a near miss is.
        defaults = [((), default_values), *((s.path_prefix, s.values) for s in subcharts_enabled)]
        words = eng.words_in_chart([chart, *(Path(s.chart_dir) for s in subcharts_enabled)])
        if result.unknown:
            result.unknown = eng.still_unknown(
                result.unknown, eng.referenced_keys(chart), defaults, words
            )
        result.unknown += eng.typos_in_lists(result.history, defaults, words)
    for subchart in subcharts_enabled:
        child_schema = eng.load_schema(subchart.chart_dir)
        child_values = lookup(result.values, subchart.path_prefix)
        if child_schema is not None and child_values is not MISSING:
            for error in eng.validate_schema_values(child_values, child_schema):
                prefix = eng.path_text(subchart.path_prefix)
                schema_errors.append(
                    replace(
                        error, key=prefix if error.key == "(root)" else prefix + "." + error.key
                    )
                )
    result.schema_errors = schema_errors

    layers: list[Layer] = []
    for sc in subcharts_enabled:
        sc_values = Path(sc.chart_dir) / "values.yaml"
        layers.append(
            Layer(
                sc.source_label,
                f"subchart {sc.alias} defaults",
                "subchart-default",
                "default",
                sc_values if sc_values.is_file() else None,
                stamp=_stamp(sc_values),
            )
        )
    layers.append(
        Layer(
            str(default_path),
            "chart defaults (values.yaml)",
            "default",
            "default",
            default_path if default_path.is_file() else None,
            stamp=default_stamp,
        )
    )
    for value_path, label, stamp in zip(request.values_files, labels, stamps, strict=True):
        shown = eng.values_label(value_path)
        suffix = label[len(shown) :]
        name = shown if shown != str(value_path) else short_path(value_path, chart)
        layers.append(
            Layer(
                label,
                name + suffix,
                "values-file",
                "values-file",
                value_path.resolve(),
                stamp=stamp,
            )
        )
    for entry in set_entries:
        layers.append(
            Layer(
                entry.source_label,
                entry.source_label,
                "set",
                entry.source_type.value,
                None,
                detail=eng.path_text(entry.path),
            )
        )

    declared: list[dict[str, Any]] = []
    try:
        meta, _, _ = eng.load_values_file(chart / "Chart.yaml")
        deps = meta.get("dependencies")
        if isinstance(deps, list):
            declared = [d for d in deps if isinstance(d, dict)]
    except eng.ValueTraceError:
        pass

    patterns = base_patterns = build_patterns(redaction)
    if patterns is not None:
        # env-style entries: ``value`` is secret when the entry's ``name`` is.
        patterns = eng.with_context(patterns, result)
    return Analysis(
        request=request,
        chart=chart_info,
        helm=helm,
        result=result,
        layers=layers,
        patterns=patterns,
        subcharts_all=subcharts,
        subcharts_enabled=subcharts_enabled,
        denied=denied,
        declared_dependencies=declared,
        base_patterns=base_patterns,
        unpacked=unpacked,
    )
