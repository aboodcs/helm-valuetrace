"""An analysis plus everything derived from it that screens need up front."""

from __future__ import annotations

from dataclasses import dataclass

from .analysis import Analysis, Stats, run_analysis
from .config import AnalysisRequest, RedactionPolicy
from .diagnostics import Diagnostic, build_diagnostics
from .helm import HelmInfo


@dataclass
class Bundle:
    analysis: Analysis
    stats: Stats
    diagnostics: list[Diagnostic]

    def count(self, severity: str) -> int:
        return sum(1 for d in self.diagnostics if d.severity == severity)

    @property
    def status(self) -> str:
        errors, warnings = self.count("error"), self.count("warning")
        if errors:
            return f"completed with {errors} error(s), {warnings} warning(s)"
        if warnings:
            return f"completed with {warnings} warning(s)"
        return "completed"


def build_bundle(request: AnalysisRequest, redaction: RedactionPolicy, helm: HelmInfo) -> Bundle:
    analysis = run_analysis(request, redaction, helm)
    return Bundle(analysis, analysis.compute_stats(), build_diagnostics(analysis))
