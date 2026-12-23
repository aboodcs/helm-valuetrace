"""Diagnostics derived only from data the engine produced.

Each item explains what was detected and why it matters. Nothing here guesses:
unknown keys, schema errors, missing reference keys and denied sources come
straight from the engine; type changes, explicit nulls and overrides are read
from the engine's recorded assignment history.
"""

from __future__ import annotations

from dataclasses import dataclass

from .analysis import Analysis, value_kind
from .engine_api import PathKey, path_text
from .traps import find_traps

SEVERITIES = ("error", "warning", "info")
OVERRIDE_LIST_CAP = 2000

_CATEGORY = {"integer": "number", "float": "number"}


@dataclass(frozen=True)
class Diagnostic:
    severity: str
    category: str
    title: str
    detail: str
    why: str
    path: PathKey | None = None
    source: str | None = None

    @property
    def key(self) -> str:
        return path_text(self.path) if self.path else ""


def _split_key(text: str) -> PathKey | None:
    """Best-effort path for an engine dotted key; used only as a navigation hint."""
    if not text or "[" in text or "\\" in text:
        return None
    return tuple(text.split("."))


_SCHEMA_WORDS = {
    "additionalProperties": (
        "A key is present that the schema does not allow (see the 'Unknown key' items)."
    ),
    "type": "The value has the wrong type (for example text where a number is required).",
    "enum": "The value is not one of the allowed choices.",
    "required": "A required key is missing.",
    "minimum": "The number is smaller than allowed.",
    "maximum": "The number is larger than allowed.",
    "pattern": "The text does not match the required pattern.",
    "minLength": "The text is shorter than allowed.",
    "maxLength": "The text is longer than allowed.",
    "minItems": "The list has too few items.",
    "maxItems": "The list has too many items.",
    "format": "The text is not in the required format.",
}


def _schema_reason(message: str) -> str:
    for name, words in _SCHEMA_WORDS.items():
        if message.rstrip().endswith(name):
            return words
    return ""


def build_diagnostics(analysis: Analysis) -> list[Diagnostic]:
    out: list[Diagnostic] = []
    result = analysis.result
    value_paths = set(analysis.leaf_paths)

    for err in result.schema_errors:
        path = _split_key(err.key)
        plain_reason = _schema_reason(err.message)
        out.append(
            Diagnostic(
                "error",
                "schema",
                f"Schema validation failed: {err.key}",
                f"{plain_reason} ({err.message})" if plain_reason else err.message,
                "values.schema.json rejects this value. Helm refuses to template, "
                "install or upgrade when schema validation fails.",
                path if path in value_paths else None,
                err.schema_path or None,
            )
        )
    for file, line, key in analysis.rounded_numbers:
        out.append(
            Diagnostic(
                "warning",
                "yaml trap",
                f"Integer Helm does not keep exactly: {key}",
                f"{analysis.short_location(f'{file}:{line}')}: above 2^53 Helm rounds an "
                "integer to the nearest float; a hex, octal or binary number beyond 64 bits "
                "stays text. Quote it to keep it exact.",
                "Helm passes values through JSON, so long IDs lose their last digits.",
                _split_key(key),
                f"{file}:{line}",
            )
        )
    for denied in analysis.denied:
        out.append(
            Diagnostic(
                "error",
                "policy",
                f"Source denied by policy: {denied.source}",
                f"Matched {denied.pattern!r}.",
                "A source policy given at launch (--deny-source / --deny-cli-overrides) "
                "forbids this source.",
                None,
                denied.source,
            )
        )
    for unknown in result.unknown:
        hint = f" Did you mean {unknown.suggestion!r}?" if unknown.suggestion else ""
        out.append(
            Diagnostic(
                "warning",
                "unknown key",
                f"Unknown key: {unknown.key}",
                f"Supplied by {analysis.short_location(unknown.source)} but not defined in "
                f"chart defaults or schema.{hint}",
                "Helm accepts unknown keys silently; templates only read keys they "
                "reference, so this usually indicates a typo or a stale override.",
                _split_key(unknown.key) if _split_key(unknown.key) in value_paths else None,
                unknown.source,
            )
        )
    for missing in result.missing:
        out.append(
            Diagnostic(
                "warning",
                "missing key",
                f"Missing key: {missing.key}",
                f"Present in {missing.reference} but absent from the resolved values.",
                "The reference structure expects this key; templates relying on it "
                "may render empty or fail.",
            )
        )
    if analysis.helm.major is None:
        out.append(
            Diagnostic(
                "warning",
                "environment",
                "Helm version unknown",
                analysis.helm.note or "Helm major version could not be determined.",
                "Helm 3 and Helm 4 treat null defaults differently. Resolution assumed "
                "Helm 3 semantics, the same as the command line. "
                "Use --helm-major-version 3|4 or install helm to be explicit.",
            )
        )
    if analysis.subcharts_all:
        out.append(
            Diagnostic(
                "info",
                "subcharts",
                "Subchart resolution is experimental",
                f"{len(analysis.subcharts_enabled)} local subchart(s) analysed from charts/.",
                "The ValueTrace engine documents subchart support as experimental and "
                "may not match Helm exactly for complex coalescing cases.",
            )
        )

    out.extend(_history_diagnostics(analysis))
    for trap in find_traps(analysis):
        if trap.chart_default:
            # B11: in the chart's own defaults, which the user may not own; a note, so that
            # --report --fail-on warning does not start failing on someone else's chart.
            detail = trap.detail + " (in the chart's own defaults)"
            out.append(
                Diagnostic(
                    "info", "yaml trap", trap.title, detail, trap.fix, trap.path, trap.location
                )
            )
            continue
        out.append(
            Diagnostic(
                "warning", "yaml trap", trap.title, trap.detail, trap.fix, trap.path, trap.location
            )
        )

    for path in analysis.leaf_paths:
        if analysis.is_sensitive(path):
            state = (
                "masked in every view" if analysis.redaction_enabled else "NOT masked (--no-redact)"
            )
            out.append(
                Diagnostic(
                    "info",
                    "sensitive",
                    f"Sensitive value: {path_text(path)}",
                    f"Key name matches a sensitive pattern; value is {state}.",
                    "Detection is heuristic (name patterns). Review reports before "
                    "sharing; absence of this marker is not proof a value is safe.",
                    path,
                )
            )

    order = {s: i for i, s in enumerate(SEVERITIES)}
    out.sort(key=lambda d: (order[d.severity], d.category, d.key, d.title))
    return out


def _null_diagnostics(analysis: Analysis) -> list[Diagnostic]:
    """Explicit nulls from user sources. Scans the whole history, not only surviving
    keys, because a null typically *removes* its key from the resolved values."""
    out: list[Diagnostic] = []
    for path, assignments in analysis.result.history.items():
        for a in assignments:
            if a.value is None and a.source_type.value != "default":
                out.append(
                    Diagnostic(
                        "info",
                        "null",
                        f"Explicit null: {path_text(path)}",
                        f"{analysis.short_location(a.location)} assigns null.",
                        "In Helm a null in a user-supplied source typically removes the "
                        "chart default for that key (Helm 3 and 4 differ in some cases). "
                        "Verify the rendered output.",
                        path if path in set(analysis.leaf_paths) else None,
                        a.location,
                    )
                )
    return out


def _history_diagnostics(analysis: Analysis) -> list[Diagnostic]:
    out: list[Diagnostic] = []
    history = analysis.result.history
    listed_overrides = 0
    skipped_overrides = 0
    for path in analysis.leaf_paths:
        exact = list(history.get(path, []))
        sensitive = analysis.redaction_enabled and analysis.is_sensitive(path)

        kinds = []
        for a in exact:
            kind = value_kind(a.value)
            kinds.append((_CATEGORY.get(kind, kind), kind, a))
        distinct = {c for c, _, _ in kinds if c != "null"}
        if len(distinct) > 1:
            first = kinds[0]
            change = next((k for k in kinds if k[0] != "null" and k[0] != first[0]), None)
            if first[0] == "null":
                first = next(k for k in kinds if k[0] != "null")
                change = next((k for k in kinds if k[0] not in ("null", first[0])), None)
            if change is not None:
                out.append(
                    Diagnostic(
                        "warning",
                        "type change",
                        f"Type changes across sources: {path_text(path)}",
                        f"{first[1]} at {analysis.short_location(first[2].location)} becomes "
                        f"{change[1]} at {analysis.short_location(change[2].location)}.",
                        "Templates and schemas usually expect one type. A string where a "
                        "number or boolean is expected can silently change behaviour.",
                        path,
                        change[2].location,
                    )
                )
        count = analysis.assignment_count(path)
        if count > 1:
            if listed_overrides >= OVERRIDE_LIST_CAP:
                skipped_overrides += 1
                continue
            listed_overrides += 1
            final = analysis.final_location(path)
            shown_final = analysis.short_location(final) if final else "multiple sources"
            out.append(
                Diagnostic(
                    "info",
                    "override",
                    f"Overridden: {path_text(path)}",
                    f"Assigned {count} times; final source {shown_final}."
                    + (" Values are masked." if sensitive else ""),
                    "A later source replaced an earlier one. Open the trace to see "
                    "every assignment in precedence order.",
                    path,
                    final,
                )
            )
    out.extend(_null_diagnostics(analysis))
    if skipped_overrides:
        out.append(
            Diagnostic(
                "info",
                "override",
                f"{skipped_overrides} more overridden keys not listed",
                f"The list is capped at {OVERRIDE_LIST_CAP} entries.",
                "Use the Values view filter (f) to browse overridden keys.",
            )
        )
    return out
