"""Prepared snapshot inputs and detached, bounded analysis outcomes."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from helm_valuetrace.models import (
    DiffChange,
    DiffEntry,
    DiffSource,
    DiffValue,
    SourceType,
    ValueType,
)


@dataclass(frozen=True)
class SetterInputs:
    set: tuple[str, ...] = field(default=(), repr=False)
    set_string: tuple[str, ...] = field(default=(), repr=False)
    set_file: tuple[str, ...] = field(default=(), repr=False)
    set_json: tuple[str, ...] = field(default=(), repr=False)
    set_literal: tuple[str, ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class SnapshotConfig:
    root: Path = field(repr=False)
    chart: str = field(repr=False)
    values: tuple[str, ...] = field(default=(), repr=False)
    setters: SetterInputs = field(default_factory=SetterInputs, repr=False)
    helm_major_version: int | None = None
    reference_values: str | None = field(default=None, repr=False)
    logical_chart: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class AnalysisPolicy:
    strict_unknown: bool = False
    strict_schema: bool = False
    strict_reference: bool = False
    deny_cli_overrides: bool = False
    deny_sources: tuple[str, ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class AnalysisLimits:
    """Processing budgets are shared by BASE and HEAD; report limits affect display."""

    max_input_files: int = 128
    max_total_input_bytes: int = 16 * 1024 * 1024
    max_file_bytes: int = 2 * 1024 * 1024
    max_resolved_keys: int = 20_000
    max_assignment_events: int = 50_000
    max_nesting_depth: int = 32
    max_report_bytes: int = 256 * 1024
    max_reported_changes: int = 200
    execution_seconds: float = 30.0
    memory_bytes: int = 512 * 1024 * 1024
    require_memory_enforcement: bool = True

    def validate(self) -> None:
        integers = (
            self.max_input_files,
            self.max_total_input_bytes,
            self.max_file_bytes,
            self.max_resolved_keys,
            self.max_assignment_events,
            self.max_nesting_depth,
            self.max_report_bytes,
            self.memory_bytes,
        )
        if any(type(value) is not int or not 0 < value < 2**63 for value in integers):
            raise ValueError("Invalid analysis resource configuration")
        if not 1 <= self.max_nesting_depth <= 64 or self.max_report_bytes < 2048:
            raise ValueError("Invalid analysis resource configuration")
        if type(self.max_reported_changes) is not int or self.max_reported_changes < 0:
            raise ValueError("Invalid analysis resource configuration")
        if (
            type(self.execution_seconds) not in (float, int)
            or not math.isfinite(self.execution_seconds)
            or not 0 < self.execution_seconds <= 300
        ):
            raise ValueError("Invalid analysis resource configuration")
        if (
            self.memory_bytes < 32 * 1024 * 1024
            or type(self.require_memory_enforcement) is not bool
        ):
            raise ValueError("Invalid analysis resource configuration")


class AnalysisOutcome(str, Enum):
    CLEAN = "clean"
    CHANGED = "changed"
    VIOLATIONS = "violations"
    INVALID_INPUT = "invalid_input"
    RESOURCE_LIMIT = "resource_limit"
    CHART_ERROR = "chart_error"
    INTERNAL_ERROR = "internal_error"


@dataclass(frozen=True)
class ComparisonSummary:
    changed_paths: int
    categories: tuple[tuple[DiffChange, int], ...]


@dataclass(frozen=True)
class PRAnalysisReport:
    """Safe public data only; canonical JSON is bounded before it crosses the worker pipe."""

    schema_version: int
    outcome: AnalysisOutcome
    comparison_complete: bool
    summary: ComparisonSummary | None
    changes: tuple[DiffEntry, ...]
    truncated: bool
    omitted_changes: int
    _json: str = field(repr=False)

    def to_dict(self) -> dict[str, Any]:
        return json.loads(self._json)

    def to_json(self) -> str:
        return self._json


@dataclass(frozen=True)
class SnapshotAnalysisResult:
    outcome: AnalysisOutcome
    report: PRAnalysisReport

    @property
    def successful(self) -> bool:
        return self.outcome in (AnalysisOutcome.CLEAN, AnalysisOutcome.CHANGED)

    @property
    def has_changes(self) -> bool:
        return bool(self.report.summary and self.report.summary.changed_paths)


def _source(data):
    return (
        DiffSource(
            data["source"],
            SourceType(data["source_type"]),
            data["line"],
            data["column"],
            data["redacted"],
        )
        if data is not None
        else None
    )


def _value(data):
    return DiffValue(
        data["present"],
        data["value"],
        ValueType(data["value_type"]),
        _source(data["winning_source"]),
        tuple(_source(source) for source in data["contributing_sources"]),
        data["sensitive"],
        data["provenance_complete"],
        data["composite"],
    )


def decode_report(encoded: str) -> SnapshotAnalysisResult:
    """Decode the trusted worker protocol; malformed responses are rejected by the caller."""
    data = json.loads(encoded)
    outcome = AnalysisOutcome(data["status"])
    complete = data["comparison_complete"]
    if data["schema_version"] != 1 or type(complete) is not bool:
        raise ValueError("Unsupported analysis response")
    expected_complete = outcome in (
        AnalysisOutcome.CLEAN,
        AnalysisOutcome.CHANGED,
        AnalysisOutcome.VIOLATIONS,
    )
    if complete != expected_complete:
        raise ValueError("Inconsistent analysis response")
    summary = data["summary"]
    if complete != (summary is not None):
        raise ValueError("Inconsistent comparison summary")
    typed_summary = (
        ComparisonSummary(
            summary["changed_paths"],
            tuple((category, summary["categories"][category.value]) for category in DiffChange),
        )
        if summary is not None
        else None
    )
    entries = tuple(
        DiffEntry(
            tuple(entry["path"]),
            tuple(DiffChange(change) for change in entry["changes"]),
            _value(entry["before"]),
            _value(entry["after"]),
            entry["path_redacted"],
        )
        for entry in data["changes"]
    )
    truncation = data["truncation"]
    if not complete and (entries or truncation["truncated"]):
        raise ValueError("Incomplete response contains comparison data")
    if complete:
        count = summary["changed_paths"]
        if (
            type(count) is not int
            or count < 0
            or count != len(entries) + truncation["omitted_changes"]
        ):
            raise ValueError("Inconsistent change count")
        if (outcome is AnalysisOutcome.CLEAN and count) or (
            outcome is AnalysisOutcome.CHANGED and not count
        ):
            raise ValueError("Inconsistent comparison outcome")
    report = PRAnalysisReport(
        1,
        outcome,
        complete,
        typed_summary,
        entries,
        truncation["truncated"],
        truncation["omitted_changes"],
        encoded,
    )
    return SnapshotAnalysisResult(outcome, report)
