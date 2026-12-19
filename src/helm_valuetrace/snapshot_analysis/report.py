"""Incremental canonical JSON reports; truncation never changes analysis outcome."""

from __future__ import annotations

import json
from dataclasses import fields
from typing import Any

from helm_valuetrace.models import DiffChange, DiffEntry, DiffResult, DiffSource, DiffValue

from .models import AnalysisLimits, AnalysisOutcome


class ReportEncoder(json.JSONEncoder):
    def default(self, value):
        if isinstance(value, (DiffEntry, DiffValue, DiffSource)):
            # Shallow views preserve the existing typed models without duplicating
            # safe value trees or materializing all contributor dictionaries.
            document = {item.name: getattr(value, item.name) for item in fields(value)}
            if isinstance(value, DiffEntry):
                document.update(key=value.key, sensitive=value.sensitive)
            return document
        raise TypeError("Unsupported report object")


_ENCODER = ReportEncoder(ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def encode_bounded(data: Any, maximum: int) -> str | None:
    # iterencode still constructs a whole JSON string token at once. Check
    # string expansion first, so a huge scalar cannot allocate beyond the cap.
    pending = [data]
    string_bytes = 0
    while pending:
        value = pending.pop()
        if (
            isinstance(value, DiffEntry)
            and sum(len(part) for part in value.path if isinstance(part, str)) > maximum
        ):
            return None
        if isinstance(value, (DiffEntry, DiffValue, DiffSource)):
            pending.append(_ENCODER.default(value))
            continue
        if isinstance(value, str):
            string_bytes += 2
            for char in value:
                code = ord(char)
                string_bytes += (
                    2
                    if char in '"\\\b\f\n\r\t'
                    else 6
                    if code < 32 or 127 <= code <= 0xFFFF
                    else 12
                    if code > 0xFFFF
                    else 1
                )
                if string_bytes > maximum:
                    return None
        elif isinstance(value, dict):
            pending.extend(value.keys())
            pending.extend(value.values())
        elif isinstance(value, (tuple, list)):
            pending.extend(value)
    chunks = []
    size = 0
    for chunk in _ENCODER.iterencode(data):
        # ensure_ascii guarantees ASCII byte size equals character size.
        size += len(chunk)
        if size > maximum:
            return None
        chunks.append(chunk)
    return "".join(chunks)


def envelope(outcome, majors, enforcement, *, code=None):
    return {
        "schema_version": 1,
        "status": outcome.value,
        "comparison_complete": False,
        "summary": None,
        "changes": [],
        "validation": {"base": None, "head": None},
        "truncation": {
            "truncated": False,
            "omitted_changes": 0,
            "change_limit": False,
            "byte_limit": False,
        },
        "metadata": {
            "helm_semantics": {"base": majors[0], "head": majors[1]},
            "comparison_version": 1,
            "arrays": "atomic",
            "source_identity": ["source_type", "source"],
            "before_provenance_complete": None,
            "after_provenance_complete": None,
            "input_files": None,
            "input_bytes": None,
            "assignment_events": None,
            "before_value_count": None,
            "after_value_count": None,
            "enforcement": enforcement,
            "scope": "resolved_helm_values",
        },
        "diagnostics": [{"code": code}] if code else [],
    }


def failure_report(outcome, code, *, majors=(None, None), enforcement=None) -> str:
    return _ENCODER.encode(
        envelope(
            outcome,
            majors,
            enforcement
            or {
                "process": False,
                "wall_time": False,
                "memory": False,
                "descriptor_filesystem": False,
                "os_filesystem_sandbox": False,
                "os_network_sandbox": False,
            },
            code=code,
        )
    )


def comparison_report(
    result: DiffResult,
    validation,
    majors,
    enforcement,
    limits: AnalysisLimits,
    budget,
    *,
    filter_count: int = 0,
    experimental_subcharts: bool = False,
) -> str:
    violations = any(counts["failed"] for counts in validation)
    outcome = (
        AnalysisOutcome.VIOLATIONS
        if violations
        else AnalysisOutcome.CHANGED
        if result.entries
        else AnalysisOutcome.CLEAN
    )
    doc = envelope(outcome, majors, enforcement)
    doc["comparison_complete"] = True
    doc["summary"] = {
        "changed_paths": len(result.entries),
        "categories": {
            category.value: sum(category in entry.changes for entry in result.entries)
            for category in DiffChange
        },
    }
    doc["validation"] = dict(zip(("base", "head"), validation, strict=True))
    doc["metadata"].update(
        {
            "before_provenance_complete": result.before_provenance_complete,
            "after_provenance_complete": result.after_provenance_complete,
            "before_value_count": result.before_value_count,
            "after_value_count": result.after_value_count,
            "input_files": budget.files,
            "input_bytes": budget.bytes,
            "assignment_events": budget.events,
            "path_filter_count": filter_count,
            "scope": "selected_resolved_helm_values" if filter_count else "resolved_helm_values",
            "subcharts_mode": "experimental_local_subset"
            if experimental_subcharts
            else "root_only",
        }
    )
    selected: list[str] = []
    byte_limited = False
    change_limited = len(result.entries) > limits.max_reported_changes

    def header():
        omitted = len(result.entries) - len(selected)
        doc["truncation"] = {
            "truncated": omitted > 0,
            "omitted_changes": omitted,
            "change_limit": change_limited,
            "byte_limit": byte_limited,
        }
        # Entries are already encoded separately without constructing a full report tree.
        encoded = _ENCODER.encode(doc)
        return encoded, encoded.index('"changes":[]') + len('"changes":[')

    entry_bytes = 0
    for entry in result.entries[: limits.max_reported_changes]:
        base, _position = header()
        available = limits.max_report_bytes - len(base) - entry_bytes - (1 if selected else 0) - 64
        encoded = encode_bounded(entry, max(0, available))
        if encoded is None:
            byte_limited = True
            break  # Stable prefix: never reorder entries to fit smaller later changes.
        selected.append(encoded)
        entry_bytes += len(encoded) + (1 if len(selected) > 1 else 0)
    base, position = header()
    document = base[:position] + ",".join(selected) + base[position:]
    if len(document) > limits.max_report_bytes:
        raise RuntimeError("Bounded report envelope exceeds configured limit")
    return document
