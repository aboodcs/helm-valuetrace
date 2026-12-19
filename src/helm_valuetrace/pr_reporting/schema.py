"""Strict, bounded validation of the safe snapshot/Git report representation.

No raw resolver models or arbitrary mappings are accepted. Unknown free-form
metadata/diagnostics are not reflected. This validates a redacted contract; it
does not authenticate the producer or discover unknown secret encodings.
"""

from __future__ import annotations

import json
import math
import re

from helm_valuetrace.analysis.secrets import REDACTED, redact_value
from helm_valuetrace.models import DiffChange, SourceType, ValueType

# Merge: report keys use Line A's canonical renderer (models.canonical_path_text).
from helm_valuetrace.models import canonical_path_text as path_text
from helm_valuetrace.snapshot_analysis import (
    AnalysisOutcome,
    PRAnalysisReport,
    SnapshotAnalysisResult,
)

from .models import MarkdownLimits

_CATEGORIES = tuple(category.value for category in DiffChange)
_SOURCE_TYPES = {source.value for source in SourceType}
_VALUE_TYPES = {kind.value for kind in ValueType}
_COMPLETE = {"clean", "changed", "violations"}
_MAX_NODES = 100_000
_MAX_DEPTH = 80


def require(condition):
    if not condition:
        raise ValueError("Invalid safe report")


def keys(value, required, optional=()):
    require(type(value) is dict and set(required) <= value.keys())
    require(value.keys() <= set(required) | set(optional))


def count(value, *, nullable=False):
    require((nullable and value is None) or (type(value) is int and 0 <= value < 2**63))


def boolean(value, *, nullable=False):
    require(type(value) is bool or (nullable and value is None))


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result)
        result[key] = value
    return result


def _integer(text):
    require(len(text) <= 128)
    return int(text)


def _constant(_text):
    raise ValueError("Invalid safe report")


def _preflight(text, maximum):
    require(type(text) is str and len(text) <= maximum)
    size = 0
    depth = 0
    structure = 0
    quoted = escaped = False
    for start in range(0, len(text), 4096):
        chunk = text[start : start + 4096]
        size += len(chunk.encode("utf-8"))
        require(size <= maximum)
        for char in chunk:
            if quoted:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    quoted = False
            elif char == '"':
                quoted = True
            elif char in "[{":
                depth += 1
                structure += 1
                require(depth <= _MAX_DEPTH)
            elif char in "]}":
                depth -= 1
                require(depth >= 0)
            elif char in ",:":
                structure += 1
            require(structure <= _MAX_NODES)
    require(depth == 0 and not quoted)


def _json_tree(document):
    # A depth-first iterator stack avoids a wide pending-node copy.
    stack = [iter((document,))]
    nodes = 0
    while stack:
        try:
            value = next(stack[-1])
        except StopIteration:
            stack.pop()
            continue
        nodes += 1
        require(nodes <= _MAX_NODES and len(stack) <= _MAX_DEPTH + 1)
        if type(value) is dict:
            require(all(type(key) is str for key in value))
            stack.append(iter(value.values()))
        elif type(value) is list:
            stack.append(iter(value))
        else:
            require(type(value) in (str, int, float, bool, type(None)))
            require(type(value) is not float or math.isfinite(value))


def source(value):
    if value is None:
        return
    keys(value, ("source", "source_type", "line", "column", "redacted"))
    require(type(value["source"]) is str and value["source_type"] in _SOURCE_TYPES)
    for key in ("line", "column"):
        count(value[key], nullable=True)
    boolean(value["redacted"])
    require(not value["redacted"] or REDACTED in value["source"])
    if not value["redacted"]:
        # Snapshot/Git sources are logical labels, never physical absolute paths.
        require(not value["source"].startswith(("/", "\\")))
        require(re.match(r"[A-Za-z]:[\\/]", value["source"]) is None)


def _redacted_tree(value, path):
    if redact_value(None, path) == REDACTED:
        require(type(value) is str and value == REDACTED)
    elif type(value) is dict:
        for key, child in value.items():
            _redacted_tree(child, (*path, key))
    elif type(value) is list:
        for index, child in enumerate(value):
            _redacted_tree(child, (*path, index))


def side(value, path):
    keys(
        value,
        (
            "present",
            "value",
            "value_type",
            "winning_source",
            "contributing_sources",
            "sensitive",
            "provenance_complete",
            "composite",
        ),
    )
    for key in ("present", "sensitive", "provenance_complete", "composite"):
        boolean(value[key])
    require(value["value_type"] in _VALUE_TYPES)
    source(value["winning_source"])
    require(type(value["contributing_sources"]) is list)
    for item in value["contributing_sources"]:
        require(item is not None)
        source(item)
    if not value["present"]:
        require(value["value_type"] == "absent" and value["value"] is None)
        require(value["winning_source"] is None and not value["contributing_sources"])
        require(not value["sensitive"] and not value["composite"])
        return
    require(value["value_type"] != "absent")
    body = value["value"]
    if type(body) is str and body == REDACTED:
        return  # Original type metadata deliberately survives value redaction.
    expected = {
        "null": type(None),
        "boolean": bool,
        "integer": int,
        "number": float,
        "string": str,
        "object": dict,
        "array": list,
    }
    require(type(body) is expected[value["value_type"]])
    _redacted_tree(body, path)
    # Sensitive scalar contracts must have been redacted upstream. Sensitive
    # composites may contain safe siblings; rendering masks them as a whole.
    require(not value["sensitive"] or type(body) in (dict, list))


def entry(value):
    keys(value, ("key", "path", "path_redacted", "changes", "before", "after", "sensitive"))
    path = value["path"]
    require(type(path) is list and 0 < len(path) <= 64)
    require(all(type(part) is str or (type(part) is int and 0 <= part < 2**63) for part in path))
    require(type(value["key"]) is str and value["key"] == path_text(tuple(path)))
    boolean(value["path_redacted"])
    boolean(value["sensitive"])
    if value["path_redacted"]:
        require(any(type(part) is str and REDACTED in part for part in path))
    changes = value["changes"]
    require(type(changes) is list and bool(changes))
    require(all(type(change) is str and change in _CATEGORIES for change in changes))
    require(len(set(changes)) == len(changes))
    for name in ("before", "after"):
        side(value[name], tuple(path))
    before, after = value["before"], value["after"]
    require(value["sensitive"] == (before["sensitive"] or after["sensitive"]))
    if not before["present"]:
        require(after["present"] and changes == ["ADDED"])
    elif not after["present"]:
        require(changes == ["REMOVED"])
    else:
        require("ADDED" not in changes and "REMOVED" not in changes)
        require(("TYPE_CHANGED" in changes) == (before["value_type"] != after["value_type"]))
        require("TYPE_CHANGED" not in changes or "MODIFIED" in changes)


def validation(value, complete):
    keys(value, ("base", "head"))
    failed = False
    for item in value.values():
        if not complete:
            require(item is None)
            continue
        keys(
            item,
            (
                "unknown_keys",
                "missing_reference_keys",
                "schema_errors",
                "denied_sources",
                "subcharts",
                "failed",
                "status",
            ),
        )
        for key in (
            "unknown_keys",
            "missing_reference_keys",
            "schema_errors",
            "denied_sources",
            "subcharts",
        ):
            count(item[key])
        boolean(item["failed"])
        require(item["status"] in ("passed", "warnings", "violations"))
        require(item["failed"] == (item["status"] == "violations"))
        findings = any(
            item[key]
            for key in ("unknown_keys", "missing_reference_keys", "schema_errors", "denied_sources")
        )
        require((item["status"] == "passed") == (not findings))
        failed |= item["failed"]
    return failed


def metadata(value):
    keys(
        value,
        (
            "helm_semantics",
            "comparison_version",
            "arrays",
            "source_identity",
            "before_provenance_complete",
            "after_provenance_complete",
            "input_files",
            "input_bytes",
            "assignment_events",
            "before_value_count",
            "after_value_count",
            "enforcement",
            "scope",
        ),
        ("git", "path_filter_count", "subcharts_mode"),
    )
    keys(value["helm_semantics"], ("base", "head"))
    require(
        all(
            major is None or (type(major) is int and major in (3, 4))
            for major in value["helm_semantics"].values()
        )
    )
    require(type(value["comparison_version"]) is int and value["comparison_version"] == 1)
    require(value["arrays"] == "atomic" and value["source_identity"] == ["source_type", "source"])
    require(value["scope"] in ("resolved_helm_values", "selected_resolved_helm_values"))
    for key in ("before_provenance_complete", "after_provenance_complete"):
        boolean(value[key], nullable=True)
    for key in (
        "input_files",
        "input_bytes",
        "assignment_events",
        "before_value_count",
        "after_value_count",
    ):
        count(value[key], nullable=True)
    keys(
        value["enforcement"],
        (
            "process",
            "wall_time",
            "memory",
            "descriptor_filesystem",
            "os_filesystem_sandbox",
            "os_network_sandbox",
        ),
    )
    for flag in value["enforcement"].values():
        boolean(flag)
    if "path_filter_count" in value:
        count(value["path_filter_count"])
    if "subcharts_mode" in value:
        require(value["subcharts_mode"] in ("root_only", "experimental_local_subset"))
    if "git" not in value:
        return
    git = value["git"]
    keys(
        git,
        ("base_commit", "head_commit", "object_format"),
        (
            "objects_inspected",
            "tree_entries",
            "selected_files",
            "extracted_bytes",
            "temporary_payload_bound_bytes",
            "git_process_memory_limited",
        ),
    )
    require(git["object_format"] in (None, "sha1", "sha256"))
    pattern = r"[0-9a-f]{40}" if git["object_format"] == "sha1" else r"[0-9a-f]{64}"
    for key in ("base_commit", "head_commit"):
        require(
            git[key] is None
            or (
                git["object_format"] is not None
                and type(git[key]) is str
                and re.fullmatch(pattern, git[key]) is not None
            )
        )
    require((git["base_commit"] is None) == (git["head_commit"] is None))
    for key in (
        "objects_inspected",
        "tree_entries",
        "selected_files",
        "extracted_bytes",
        "temporary_payload_bound_bytes",
    ):
        if key in git:
            count(git[key])
    if "git_process_memory_limited" in git:
        boolean(git["git_process_memory_limited"])


def validate_report(report, limits: MarkdownLimits):
    wrapper = None
    if type(report) is SnapshotAnalysisResult:
        wrapper = report.outcome
        report = report.report
    if type(report) is PRAnalysisReport:
        require(wrapper is None or wrapper is report.outcome)
        wrapper = report.outcome
        require(report.schema_version == 1)
        text = report._json  # The detached redacted wire representation is authoritative.
    else:
        require(wrapper is None)
        text = report
    _preflight(text, limits.max_input_bytes)
    document = json.loads(
        text, object_pairs_hook=_pairs, parse_int=_integer, parse_constant=_constant
    )
    _json_tree(document)
    keys(
        document,
        (
            "schema_version",
            "status",
            "comparison_complete",
            "summary",
            "changes",
            "validation",
            "truncation",
            "metadata",
            "diagnostics",
        ),
    )
    require(type(document["schema_version"]) is int and document["schema_version"] == 1)
    require(document["status"] in {outcome.value for outcome in AnalysisOutcome})
    require(
        wrapper is None
        or (type(wrapper) is AnalysisOutcome and wrapper.value == document["status"])
    )
    complete = document["comparison_complete"]
    boolean(complete)
    require(complete == (document["status"] in _COMPLETE))
    changes = document["changes"]
    require(type(changes) is list and len(changes) <= 10_000)
    visible_paths = set()
    for change in changes:
        entry(change)
        if not change["path_redacted"]:
            require(change["key"] not in visible_paths)
            visible_paths.add(change["key"])
    truncation = document["truncation"]
    keys(truncation, ("truncated", "omitted_changes", "change_limit", "byte_limit"))
    for key in ("truncated", "change_limit", "byte_limit"):
        boolean(truncation[key])
    count(truncation["omitted_changes"])
    require(truncation["truncated"] == (truncation["omitted_changes"] > 0))
    require(not truncation["truncated"] or truncation["change_limit"] or truncation["byte_limit"])
    if complete:
        summary = document["summary"]
        keys(summary, ("changed_paths", "categories"))
        count(summary["changed_paths"])
        require(summary["changed_paths"] == len(changes) + truncation["omitted_changes"])
        require(document["status"] != "clean" or summary["changed_paths"] == 0)
        require(document["status"] != "changed" or summary["changed_paths"] > 0)
        keys(summary["categories"], _CATEGORIES)
        for category, total in summary["categories"].items():
            count(total)
            visible = sum(category in change["changes"] for change in changes)
            require(visible <= total <= visible + truncation["omitted_changes"])
        require(sum(summary["categories"].values()) >= summary["changed_paths"])
        totals = summary["categories"]
        require(
            totals["ADDED"] + totals["REMOVED"] + totals["MODIFIED"] <= summary["changed_paths"]
        )
        require(totals["TYPE_CHANGED"] <= totals["MODIFIED"])
        paired = summary["changed_paths"] - totals["ADDED"] - totals["REMOVED"]
        require(totals["WINNING_SOURCE_CHANGED"] <= paired)
        require(totals["CONTRIBUTING_SOURCES_CHANGED"] <= paired)
    else:
        require(document["summary"] is None and not changes and not any(truncation.values()))
    failed = validation(document["validation"], complete)
    require(failed == (document["status"] == "violations"))
    metadata(document["metadata"])
    require(type(document["diagnostics"]) is list and len(document["diagnostics"]) <= 128)
    for diagnostic in document["diagnostics"]:
        keys(diagnostic, ("code",))
        require(type(diagnostic["code"]) is str)
    return document
