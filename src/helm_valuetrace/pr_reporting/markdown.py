"""GitHub-flavored Markdown: fixed structure, bounded escaped inline-code data."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from itertools import chain

from helm_valuetrace.analysis.secrets import REDACTED
from helm_valuetrace.models import DiffChange
from helm_valuetrace.snapshot_analysis import (
    AnalysisOutcome,
    PRAnalysisReport,
    SnapshotAnalysisResult,
)

from .models import REPORT_MARKER, MarkdownLimits, MarkdownReport, PRReportError
from .schema import validate_report

_STATUS = {
    "clean": "Clean comparison",
    "changed": "Configuration changes detected",
    "violations": "Validation or policy violations",
    "invalid_input": "Invalid inputs — analysis incomplete",
    "resource_limit": "Resource limit — analysis incomplete",
    "chart_error": "Chart error — analysis incomplete",
    "internal_error": "Internal error — analysis incomplete",
}
_TABLE = (
    "\n| Path | Changes | BASE value | HEAD value | Types (BASE → HEAD) | "
    "Winning sources (BASE → HEAD) | Flags |\n"
    "|---|---|---|---|---|---|---|\n"
)
_FOOTER_RESERVE = 512


# Every untrusted field is one inline-code span in a table cell. GFM processes no
# emphasis, links, images, entities, backslash escapes or HTML inside a code span;
# only a backtick (closes the span), a pipe (splits the cell: tables are split
# before inline parsing) or a line break (ends the row) can leave it. Those,
# controls and every non-ASCII character (bidi, zero-width, homoglyphs) are visible
# escapes; so are <, > and @ as defense in depth for consumers that mishandle code.
# Markdown punctuation such as _ [ ] * # ~ ! is literal there and stays readable.
_CODE_SPAN_ESCAPES = frozenset("`|<>@")


# Fixed diagnostic codes the snapshot/Git analysis can report. A report is data,
# so only an exact match selects this renderer's own constant text; anything else
# stays withheld. tests/test_pr_reporting.py checks the list against the sources.
_DIAGNOSTIC_CODES = frozenset(
    (
        "ANALYSIS_FAILED",
        "ANALYSIS_WORKER_FAILED",
        "APP_UNSUPPORTED_CHART_DEPENDENCIES",
        "APP_UNSUPPORTED_CHART_LAYOUT",
        "ASSIGNMENT_EVENTS_LIMIT",
        "EXECUTION_CANCELLED",
        "EXECUTION_TIME_LIMIT",
        "FILESYSTEM_ENFORCEMENT_UNAVAILABLE",
        "FILE_BYTES_LIMIT",
        "GIT_ANALYSIS_FAILED",
        "GIT_ANALYSIS_WORKER_FAILED",
        "GIT_BLOB_BYTES_LIMIT",
        "GIT_COMMIT_BYTES_LIMIT",
        "GIT_DESCRIPTOR_VIEW_UNAVAILABLE",
        "GIT_EXTRACTED_BYTES_LIMIT",
        "GIT_MEMORY_ENFORCEMENT_UNAVAILABLE",
        "GIT_OBJECTS_LIMIT",
        "GIT_OBJECT_HASH_MISMATCH",
        "GIT_OBJECT_MUTATED",
        "GIT_OBJECT_STORE_BYTES_LIMIT",
        "GIT_OBJECT_STORE_ENTRIES_LIMIT",
        "GIT_OS_RESOURCE_LIMIT",
        "GIT_PREPARATION_TIME_LIMIT",
        "GIT_PROCESS_RESOURCE_LIMIT",
        "GIT_REFERENCE_BYTES_LIMIT",
        "GIT_REFERENCE_ENTRIES_LIMIT",
        "GIT_REPOSITORY_MUTATED",
        "GIT_REQUEST_BYTES_LIMIT",
        "GIT_REVISION_NOT_COMMIT",
        "GIT_RUNTIME_UNAVAILABLE",
        "GIT_RUNTIME_UNSUPPORTED",
        "GIT_SELECTED_FILES_LIMIT",
        "GIT_SETTER_COUNT_LIMIT",
        "GIT_TEMPORARY_BYTES_LIMIT",
        "GIT_TOTAL_TIME_LIMIT",
        "GIT_TRAVERSAL_DEPTH_LIMIT",
        "GIT_TREE_BYTES_LIMIT",
        "GIT_TREE_ENTRIES_LIMIT",
        "INPUT_COUNT_LIMIT",
        "INPUT_ENTRIES_LIMIT",
        "INPUT_FILES_LIMIT",
        "INPUT_NODES_LIMIT",
        "INPUT_REQUEST_BYTES_LIMIT",
        "INVALID_ANALYSIS_CONFIGURATION",
        "INVALID_CHART_INPUT",
        "INVALID_GIT_COMMIT",
        "INVALID_GIT_CONFIGURATION",
        "INVALID_GIT_INPUT",
        "INVALID_GIT_OBJECT",
        "INVALID_GIT_OBJECT_ID",
        "INVALID_GIT_OBJECT_TYPE",
        "INVALID_GIT_PATH",
        "INVALID_GIT_PROTOCOL",
        "INVALID_GIT_REFERENCE_STORAGE",
        "INVALID_GIT_REVISION",
        "INVALID_GIT_REVISION_SELECTOR",
        "INVALID_GIT_TREE",
        "INVALID_GIT_TREE_MODE",
        "INVALID_GIT_TREE_PATH",
        "INVALID_LOCAL_GIT_REPOSITORY",
        "INVALID_SNAPSHOT_INPUT",
        "MISSING_GIT_CHART",
        "MISSING_GIT_OBJECT",
        "MISSING_GIT_PATH",
        "MISSING_GIT_REVISION",
        "NESTING_DEPTH_LIMIT",
        "OS_RESOURCE_LIMIT",
        "PROCESSING_LIMIT",
        "RESOLVED_KEYS_LIMIT",
        "RESOLVED_NODES_LIMIT",
        "SETTER_BYTES_LIMIT",
        "TOTAL_INPUT_BYTES_LIMIT",
        "UNSAFE_GIT_STORAGE",
        "UNSUPPORTED_GIT_CHART",
        "UNSUPPORTED_GIT_DEPENDENCY",
        "UNSUPPORTED_GIT_ENTRY",
        "UNSUPPORTED_GIT_FILENAME",
        "UNSUPPORTED_GIT_REPOSITORY",
        "UNSUPPORTED_GIT_STORAGE",
        "UNTRUSTED_GIT_RUNTIME",
        "VALIDATION_ERRORS_LIMIT",
        "WORKER_REPORT_BYTES_LIMIT",
        "WORKER_RESOURCE_LIMIT",
    )
)
_WORKER_CODES = frozenset(
    (
        "ANALYSIS_FAILED",
        "ANALYSIS_WORKER_FAILED",
        "GIT_ANALYSIS_WORKER_FAILED",
        "GIT_RUNTIME_UNAVAILABLE",
        "GIT_RUNTIME_UNSUPPORTED",
        "UNTRUSTED_GIT_RUNTIME",
    )
)
_SHOWN_REASONS = 3


def _reason_hint(code):
    """Fixed, value-free guidance chosen from the code's family."""
    if code in ("MISSING_GIT_REVISION", "MISSING_GIT_OBJECT"):
        return (
            "a requested commit or Git object is not in the local repository (for example "
            "a shallow or single-branch clone). Fetch both commits or use a full clone."
        )
    if code in ("MISSING_GIT_CHART", "MISSING_GIT_PATH"):
        return "the chart or a values file does not exist at one of the commits. Check the paths."
    if code in ("INVALID_GIT_REVISION_SELECTOR", "INVALID_GIT_REVISION"):
        return "use full commit IDs or refs/heads/<branch> references."
    if code in _WORKER_CODES:
        return (
            "the analysis worker could not run. Check that this helm-valuetrace version is "
            "installed for the Python that runs the analysis and that Git is available."
        )
    if code.endswith("_UNAVAILABLE"):
        return "a required operating-system isolation feature is not available on this host."
    if code.endswith("_LIMIT"):
        return "a configured resource limit was reached. Reduce the input or raise the limit."
    if code.endswith(("_MUTATED", "_HASH_MISMATCH")):
        return "the repository changed or failed verification during the analysis. Run it again."
    if code == "EXECUTION_CANCELLED":
        return "the analysis was cancelled."
    if code.startswith(("UNSUPPORTED_", "APP_UNSUPPORTED_", "UNSAFE_")):
        return "the repository, chart or file uses something the offline analysis does not support."
    return "the analysis inputs were rejected. Check the revisions, chart path and values files."


def _reasons(diagnostics):
    # Exact membership: the printed text is always one of this module's constants.
    codes = [d["code"] for d in diagnostics]
    known = list(dict.fromkeys(code for code in codes if code in _DIAGNOSTIC_CODES))
    unknown = sum(code not in _DIAGNOSTIC_CODES for code in codes)
    lines = [f"\n**Reason:** `{code}`: {_reason_hint(code)}\n" for code in known[:_SHOWN_REASONS]]
    if len(known) > _SHOWN_REASONS:
        lines.append(f"\nOther recognized reasons: {len(known) - _SHOWN_REASONS}.\n")
    if unknown:
        lines.append(f"\nUnrecognized diagnostics withheld: {unknown}.\n")
    return "".join(lines)


def _escape(char, escapes=_CODE_SPAN_ESCAPES):
    code = ord(char)
    if char == "\\":
        return "\\\\"
    if char in "\n\r\t":
        return {"\n": "\\n", "\r": "\\r", "\t": "\\t"}[char]
    if code < 32 or code >= 127 or char in escapes:
        return f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}"
    return char


def _escape_json(char):
    """A character of ASCII JSON text: JSON already escaped backslashes and controls.

    The result stays valid JSON (``\\u0060`` is a JSON escape), so a value reads as
    the JSON it is instead of having each of JSON's backslashes doubled again.
    """
    code = ord(char)
    if code < 32 or code >= 127 or char in _CODE_SPAN_ESCAPES:
        return f"\\u{code:04x}"
    return char


def _json_tokens(value) -> Iterator[str]:
    """Stop when the field fills; do not serialize a complete large scalar/tree."""
    if type(value) is str:
        yield '"'
        for char in value:
            yield json.dumps(char, ensure_ascii=True)[1:-1]
        yield '"'
    elif type(value) is list:
        yield "["
        for index, child in enumerate(value):
            if index:
                yield ","
            yield from _json_tokens(child)
        yield "]"
    elif type(value) is dict:
        yield "{"
        for index, key in enumerate(sorted(value)):
            if index:
                yield ","
            yield from _json_tokens(key)
            yield ":"
            yield from _json_tokens(value[key])
        yield "}"
    else:
        yield json.dumps(value, allow_nan=False)


class _Fields:
    def __init__(self, maximum):
        self.maximum = maximum
        self.truncated = 0

    def field(self, parts: Iterable[str], *, json_text: bool = False):
        escape = _escape_json if json_text else _escape
        chunks: list[str] = []
        size = 0
        for part in parts:
            for char in part:
                escaped = "\\u0020" if char == " " and not chunks else escape(char)
                if size + len(escaped) > self.maximum - 7:
                    self.truncated += 1
                    return "`" + "".join(chunks) + " ...`"
                chunks.append(escaped)
                size += len(escaped)
        if not chunks:
            return "`<empty>`"
        if chunks[-1] == " ":
            chunks[-1] = "\\u0020"
        return "`" + "".join(chunks) + "`"

    def text(self, text):
        return self.field((text,))

    def path(self, change):
        return "`<redacted path>`" if change["path_redacted"] else self.text(change["key"])

    def value(self, side):
        if not side["present"]:
            return "`<absent>`"
        if side["sensitive"] or side["value"] == REDACTED:
            return "`<redacted>`"
        return self.field(_json_tokens(side["value"]), json_text=True)

    def source(self, source):
        if source is None:
            return "`unavailable`"
        if source["redacted"]:
            return "`<redacted source>`"
        # Source type and coordinates are validated enums/integers, not free text.
        location = ""
        if source["line"] is not None:
            location = f":{source['line']}"
            if source["column"] is not None:
                location += f":{source['column']}"
        return self.field((source["source"], location, f" ({source['source_type']})"))


def _header(document):
    metadata = document["metadata"]
    git = metadata.get("git", {})
    base, head = (git.get(key) or "not supplied" for key in ("base_commit", "head_commit"))
    major = metadata["helm_semantics"]
    parts = [
        REPORT_MARKER + "\n\n## Helm ValueTrace\n\n",
        f"**Status:** {_STATUS[document['status']]}\n\n",
        f"**BASE:** `{base}`  \n**HEAD:** `{head}`\n\n",
        f"**Helm semantics:** BASE {major['base'] or 'unavailable'}; "
        f"HEAD {major['head'] or 'unavailable'}.\n\n",
    ]
    if not document["comparison_complete"]:
        parts.append(
            "**Analysis incomplete.** No change summary is available. "
            "This result is not a clean comparison.\n"
        )
        if document["diagnostics"]:
            parts.append(
                f"\nDiagnostics recorded: {len(document['diagnostics'])}; raw details withheld.\n"
            )
            parts.append(_reasons(document["diagnostics"]))
        return "".join(parts)
    summary = document["summary"]
    parts.append(f"**Total changed paths:** {summary['changed_paths']}\n\n")
    parts.append("| Change dimension | Count |\n|---|---:|\n")
    for category in DiffChange:
        parts.append(f"| {category.value} | {summary['categories'][category.value]} |\n")
    parts.append("\n### Validation and policy findings\n\n")
    parts.append(
        "| Side | Status | Unknown | Reference missing | Schema errors | Policy denials |\n"
        "|---|---|---:|---:|---:|---:|\n"
    )
    for side in ("base", "head"):
        counts = document["validation"][side]
        parts.append(
            f"| {side.upper()} | {counts['status']} | {counts['unknown_keys']} | "
            f"{counts['missing_reference_keys']} | {counts['schema_errors']} | "
            f"{counts['denied_sources']} |\n"
        )
    completeness = [
        "yes" if metadata[key] is True else "no" if metadata[key] is False else "unknown"
        for key in ("before_provenance_complete", "after_provenance_complete")
    ]
    parts.append(f"\n**Provenance complete:** BASE {completeness[0]}; HEAD {completeness[1]}.\n")
    if metadata["scope"] == "selected_resolved_helm_values":
        parts.append(
            "\nSummary covers the selected paths; validation covers both configurations.\n"
        )
    return "".join(parts)


def _row(change, fields):
    before, after = change["before"], change["after"]
    dimensions = ", ".join(
        category.value for category in DiffChange if category.value in change["changes"]
    )
    flags = []
    if change["sensitive"]:
        flags.append("sensitive values redacted")
    if change["path_redacted"] or any(
        source and source["redacted"]
        for side in (before, after)
        for source in chain((side["winning_source"],), side["contributing_sources"])
    ):
        flags.append("metadata redacted")
    if not before["provenance_complete"] or not after["provenance_complete"]:
        flags.append("provenance incomplete")
    return (
        f"| {fields.path(change)} | {dimensions} | {fields.value(before)} | "
        f"{fields.value(after)} | {before['value_type']} → {after['value_type']} | "
        f"{fields.source(before['winning_source'])} → {fields.source(after['winning_source'])} | "
        f"{'; '.join(flags) or '—'} |\n"
    )


def _detail(change, fields, maximum, budget):
    parts = [f"- {fields.path(change)}: "]
    size = len(parts[0])
    if size + 256 > budget:
        return None, True
    omitted = 0
    for index, side in enumerate(("before", "after")):
        if index:
            parts.append("; ")
        parts.append("BASE contributors: " if index == 0 else "HEAD contributors: ")
        sources = change[side]["contributing_sources"]
        shown = 0
        for source in sources[:maximum]:
            previous = fields.truncated
            rendered = fields.source(source)
            if size + len(rendered) + 256 > budget:
                fields.truncated = previous
                break
            if shown:
                parts.append(", ")
                size += 2
            parts.append(rendered)
            size += len(rendered)
            shown += 1
        if not shown:
            parts.append("none shown")
        omitted += len(sources) - shown
        if len(sources) > shown:
            parts.append(f" (+{len(sources) - shown} omitted)")
    return "".join(parts) + "\n", bool(omitted)


def _render(document, limits):
    parts = [_header(document)]
    size = len(parts[0].encode("utf-8"))
    fields = _Fields(min(limits.max_field_bytes, limits.max_markdown_bytes // 8))
    displayed = 0
    complete = document["comparison_complete"]
    details_truncated = False
    total = document["summary"]["changed_paths"] if complete else None
    if complete and document["changes"] and limits.max_displayed_changes:
        table = "\n### Changes\n" + _TABLE
        # Rows are bounded by seven capped fields plus fixed enum labels.
        if size + len(table.encode("utf-8")) + _FOOTER_RESERVE <= limits.max_markdown_bytes:
            parts.append(table)
            size += len(table.encode("utf-8"))
            for change in document["changes"][: limits.max_displayed_changes]:
                previous = fields.truncated
                row = _row(change, fields)
                row_size = len(row.encode("utf-8"))
                if size + row_size + _FOOTER_RESERVE > limits.max_markdown_bytes:
                    fields.truncated = previous
                    break
                parts.append(row)
                size += row_size
                displayed += 1
    details_header = "\n### Contributing sources\n\n"
    has_details = any(
        change[side]["contributing_sources"]
        for change in document["changes"][:displayed]
        for side in ("before", "after")
    )
    if has_details:
        if limits.include_details:
            details_size = len(details_header.encode("utf-8"))
            details = [details_header]
            for change in document["changes"][:displayed]:
                previous = fields.truncated
                available = min(
                    limits.max_details_bytes - details_size,
                    limits.max_markdown_bytes - size - details_size - _FOOTER_RESERVE,
                )
                line, omitted = _detail(change, fields, limits.max_detail_sources, available)
                if line is None:
                    fields.truncated = previous
                    details_truncated = True
                    break
                line_size = len(line.encode("utf-8"))
                if (
                    details_size + line_size > limits.max_details_bytes
                    or size + details_size + line_size + _FOOTER_RESERVE > limits.max_markdown_bytes
                ):
                    fields.truncated = previous
                    details_truncated = True
                    break
                details.append(line)
                details_size += line_size
                details_truncated |= omitted
            if len(details) > 1:
                parts.extend(details)
                size += details_size
        else:
            details_truncated = True
    omitted = total - displayed if complete else None
    input_truncated = document["truncation"]["truncated"]
    display_truncated = bool(complete and (omitted or fields.truncated or details_truncated))
    footer = (
        "\nResolved Helm configuration only; "
        "this report does not predict Kubernetes runtime behavior.\n"
    )
    if complete:
        footer = (
            f"\n**Comparison complete.** Displaying {displayed} of {total} changed paths.\n"
            + footer
        )
        if omitted:
            upstream = document["truncation"]["omitted_changes"]
            footer += (
                f"\n**Display truncated:** {upstream} changes omitted by the structured report; "
                f"{len(document['changes']) - displayed} additional changes omitted "
                "by Markdown limits.\n"
            )
        if fields.truncated:
            footer += f"\nField previews shortened: {fields.truncated}.\n"
        if details_truncated:
            footer += "\nContributing-source details were limited or disabled.\n"
    if (
        len(footer.encode("utf-8")) > _FOOTER_RESERVE
        or size + len(footer.encode("utf-8")) > limits.max_markdown_bytes
    ):
        raise ValueError("Renderer envelope exceeds limit")
    parts.append(footer)
    markdown = "".join(parts)
    return MarkdownReport(
        markdown,
        AnalysisOutcome(document["status"]),
        complete,
        total,
        displayed,
        omitted,
        input_truncated,
        display_truncated,
        fields.truncated,
        details_truncated,
        len(markdown.encode("utf-8")),
    )


def render_pr_report(
    report: SnapshotAnalysisResult | PRAnalysisReport | str,
    *,
    limits: MarkdownLimits = MarkdownLimits(),
) -> MarkdownReport:
    """Render redacted schema-1 data; fixed errors never echo rejected payloads.

    The stable marker identifies report format, not authenticated comment ownership.
    The canonical JSON is validated independently of the typed wrapper fields.
    """
    valid_limits = False
    try:
        if type(limits) is MarkdownLimits:
            limits.validate()
            valid_limits = True
    except Exception:
        pass
    if not valid_limits:
        limits = None
        report = None
        raise PRReportError("Invalid Markdown limit configuration")
    result = None
    document = None
    try:
        document = validate_report(report, limits)
        result = _render(document, limits)
    except Exception:
        pass
    # Do not retain rejected payloads in this renderer's exception frame.
    report = None
    document = None
    if result is None:
        # Raise outside the except block: parser exceptions can retain raw input.
        raise PRReportError("Invalid or unsupported safe PR report")
    return result
