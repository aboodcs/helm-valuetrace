"""Bounded offline GitHub-flavored Markdown from safe schema-1 analysis reports."""

from .markdown import render_pr_report
from .models import REPORT_MARKER, MarkdownLimits, MarkdownReport, PRReportError

__all__ = ["REPORT_MARKER", "MarkdownLimits", "MarkdownReport", "PRReportError", "render_pr_report"]
