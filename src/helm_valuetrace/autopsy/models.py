"""Immutable versioned reduction contracts; sensitive identities and values are private."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from helm_valuetrace.diagnostics.models import DiagnosticResult, FindingIdentity, RuleId
from helm_valuetrace.impact.models import (
    ImpactRequest,
    ImpactResult,
    ProvenanceRecord,
    ResourceObservation,
)

SCHEMA_VERSION = "valuetrace.autopsy/v1"


class Outcome(str, Enum):
    REPRODUCES = "REPRODUCES"
    DOES_NOT_REPRODUCE = "DOES_NOT_REPRODUCE"
    INCONCLUSIVE = "INCONCLUSIVE"


class Status(str, Enum):
    MINIMIZED_1MINIMAL = "MINIMIZED_1MINIMAL"
    REDUCED_NOT_PROVEN_MINIMAL = "REDUCED_NOT_PROVEN_MINIMAL"
    NO_REGRESSION_TO_ISOLATE = "NO_REGRESSION_TO_ISOLATE"
    NOT_REPRODUCED = "NOT_REPRODUCED"
    INCONCLUSIVE = "INCONCLUSIVE"


class Phase(str, Enum):
    EMPTY = "EMPTY"
    FULL_REPLAY = "FULL_REPLAY"
    SUBSET = "SUBSET"
    COMPLEMENT = "COMPLEMENT"
    VERIFY = "INDEPENDENT_VALIDATION"
    REMOVAL = "SINGLE_CHANGE_REMOVAL"


class Reason(str, Enum):
    DEPENDENCIES = "LOCAL_DEPENDENCIES_UNSUPPORTED_FOR_CONTROLLED_MUTATION"
    REQUEST = "INVALID_AUTOPSY_REQUEST"
    INPUT = "INPUT_CAPTURE_OR_RESOLUTION_FAILED"
    UNSUPPORTED = "UNSUPPORTED_EFFECTIVE_VALUE_TRANSITION"
    CHANGES = "EFFECTIVE_CHANGE_BUDGET_EXCEEDED"
    PROVENANCE = "AMBIGUOUS_CHANGE_PROVENANCE"
    TARGET = "AMBIGUOUS_SELECTED_FINDING"
    RENDER = "COMPLETE_REPRODUCIBLE_RENDERING_REQUIRED"
    CONTROL = "RENDER_CONTROL_OR_BASELINE_CHANGED"
    INPUT_CHANGED = "CAPTURED_INPUT_CHANGED"
    MUTATION = "INTENDED_EFFECTIVE_SUBSET_NOT_ESTABLISHED"
    DIAGNOSTIC = "COMPLETE_DIAGNOSTIC_EVALUATION_REQUIRED"
    REPLAY = "COMPLETE_AFTER_REPLAY_MISMATCH"
    VERIFY = "INDEPENDENT_REDUCTION_NOT_REPRODUCED"
    INCONSISTENT = "IDENTICAL_SUBSET_OBSERVATIONS_DISAGREE"
    EMPTY = "EMPTY_CHANGE_SET_MUST_NOT_REPRODUCE"
    EVALUATIONS = "SUBSET_EVALUATION_BUDGET_EXHAUSTED"
    RENDERS = "OVERALL_RENDER_BUDGET_EXHAUSTED"
    TIME = "OVERALL_EXECUTION_DEADLINE_EXHAUSTED"
    EVIDENCE = "AUTOPSY_EVIDENCE_LIMIT"
    FAILED = "AUTOPSY_FAILED_DETAILS_WITHHELD"


@dataclass(frozen=True)
class AutopsyLimits:
    max_changes: int = 16
    max_evaluations: int = 64
    max_renders: int = 300
    total_seconds: float = 180
    max_evidence_bytes: int = 32 * 1024 * 1024


@dataclass(frozen=True, repr=False)
class AutopsyRequest:
    impact: ImpactRequest
    rule: RuleId
    limits: AutopsyLimits = field(default_factory=AutopsyLimits)


@dataclass(frozen=True, repr=False)
class ScalarChange:
    id: str
    path: tuple[str, ...]
    before_json: bytes
    after_json: bytes
    before_provenance: ProvenanceRecord
    after_provenance: ProvenanceRecord


@dataclass(frozen=True, repr=False)
class CapturedObservation:
    id: str
    phase: str
    resources: tuple[ResourceObservation, ...]
    context_json: bytes
    helm_version: str | None


@dataclass(frozen=True)
class SubsetEvaluation:
    id: str
    phase: Phase
    change_refs: tuple[str, ...]
    outcome: Outcome
    observation_refs: tuple[str, ...]
    baseline_control_ref: str | None = None
    impact: ImpactResult | None = field(default=None, repr=False)
    diagnostic: DiagnosticResult | None = field(default=None, repr=False)
    diagnostics: tuple[Reason, ...] = ()


LIMITATIONS = (
    "The target is an offline diagnostic warning, not a live cluster or application failure.",
    "1-minimal means no single retained change can be removed in these tested observations.",
    "1-minimal does not mean globally smallest, unique or a guaranteed runtime root cause.",
    "Finite rendering samples and baseline controls do not guarantee universal determinism.",
    "Only supported existing mapping-leaf scalars are reconstructed; no input files are modified.",
    "Values, paths, actual identities, source metadata and fingerprints remain confidential.",
    "Trusted Helm execution and bounded processing are not an OS sandbox.",
)


@dataclass(frozen=True)
class AutopsyResult:
    status: Status
    rule: RuleId
    baseline_validated: bool = False
    after_validated: bool = False
    full_set_reproduced: bool = False
    independently_validated: bool = False
    one_minimal: bool = False
    original_change_count: int | None = None
    changes: tuple[ScalarChange, ...] = field(default=(), repr=False)
    retained_change_refs: tuple[str, ...] = ()
    target: FindingIdentity | None = field(default=None, repr=False)
    evaluations: tuple[SubsetEvaluation, ...] = ()
    observations: tuple[CapturedObservation, ...] = field(default=(), repr=False)
    initial_impact: ImpactResult | None = field(default=None, repr=False)
    initial_diagnostic: DiagnosticResult | None = field(default=None, repr=False)
    initial_observation_refs: tuple[str, ...] = ()
    independent_evaluation_ref: str | None = None
    best_evaluation_ref: str | None = None
    removal_evaluation_refs: tuple[str, ...] = ()
    render_calls: int = 0
    cache_hits: int = 0
    budget_exhausted: bool = False
    diagnostics: tuple[Reason, ...] = ()
    render_diagnostics: tuple[str, ...] = ()
    limitations: tuple[str, ...] = LIMITATIONS
    schema_version: str = SCHEMA_VERSION
