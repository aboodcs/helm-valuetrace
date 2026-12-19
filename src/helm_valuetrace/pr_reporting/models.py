"""Trusted renderer controls and detached Markdown output."""

from __future__ import annotations

from dataclasses import dataclass

from helm_valuetrace.snapshot_analysis import AnalysisOutcome

REPORT_MARKER = "<!-- helm-valuetrace:pr-report:v1 -->"


class PRReportError(ValueError):
    """Fixed messages only; never includes rejected data or parser diagnostics."""


@dataclass(frozen=True)
class MarkdownLimits:
    max_markdown_bytes: int = 24 * 1024
    max_displayed_changes: int = 50
    max_field_bytes: int = 256
    include_details: bool = True
    max_detail_sources: int = 3
    max_details_bytes: int = 8 * 1024
    max_input_bytes: int = 1024 * 1024

    def validate(self):
        ranges = {
            "max_markdown_bytes": (2048, 1024 * 1024),
            "max_displayed_changes": (0, 1000),
            "max_field_bytes": (32, 16 * 1024),
            "max_detail_sources": (0, 100),
            "max_details_bytes": (0, 1024 * 1024),
            "max_input_bytes": (2048, 8 * 1024 * 1024),
        }
        if (
            any(
                type(getattr(self, key)) is not int or not low <= getattr(self, key) <= high
                for key, (low, high) in ranges.items()
            )
            or type(self.include_details) is not bool
        ):
            raise PRReportError("Invalid Markdown limit configuration")


@dataclass(frozen=True)
class MarkdownReport:
    markdown: str
    analysis_outcome: AnalysisOutcome
    comparison_complete: bool
    total_changed_paths: int | None
    displayed_changes: int
    omitted_changes: int | None
    input_truncated: bool
    display_truncated: bool
    truncated_fields: int
    details_truncated: bool
    byte_count: int
