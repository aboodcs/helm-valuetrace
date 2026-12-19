"""Immutable confidential experiment contracts; public reports are separate."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from enum import Enum

from helm_valuetrace.impact.models import ImpactGraph, ProvenanceRecord, ResourceObservation
from helm_valuetrace.rendering.contracts import RenderRequest, ResourceIdentity

SCHEMA_VERSION = "valuetrace.whynot/v1"
GOAL_SCHEMA = "valuetrace.goal/v1"


class GoalType(str, Enum):
    RESOURCE_EXISTS = "RESOURCE_EXISTS"


class Status(str, Enum):
    WITNESS_FOUND = "WITNESS_FOUND"
    GOAL_ALREADY_SATISFIED = "GOAL_ALREADY_SATISFIED"
    NO_WITNESS_OBSERVED = "NO_WITNESS_OBSERVED"
    INCONCLUSIVE = "INCONCLUSIVE"


class ExperimentStatus(str, Enum):
    GOAL_OBSERVED = "GOAL_OBSERVED"
    GOAL_NOT_OBSERVED = "GOAL_NOT_OBSERVED"
    INCONCLUSIVE = "INCONCLUSIVE"


class Reason(str, Enum):
    DEPENDENCIES = "LOCAL_DEPENDENCIES_UNSUPPORTED_FOR_CONTROLLED_MUTATION"
    REQUEST = "INVALID_WHYNOT_REQUEST"
    INPUT = "INPUT_CAPTURE_OR_RESOLUTION_FAILED"
    SELECTION = "UNSUPPORTED_OR_AMBIGUOUS_CANDIDATE_SELECTION"
    MUTATION = "SINGLE_EFFECTIVE_BOOLEAN_CHANGE_NOT_ESTABLISHED"
    RENDER = "COMPLETE_COMPATIBLE_RENDER_OBSERVATIONS_REQUIRED"
    UNSTABLE_BASELINE = "BASELINE_NOT_REPRODUCIBLE"
    UNSTABLE_CANDIDATE = "CANDIDATE_NOT_REPRODUCIBLE"
    CONTROL = "RENDER_CONTROLS_OR_BASELINE_CHANGED"
    IDENTITY = "EXPECTED_RESOURCE_IDENTITY_AMBIGUOUS"
    INPUT_CHANGED = "CAPTURED_EXPERIMENT_INPUT_CHANGED"
    RENDERS = "OVERALL_RENDER_BUDGET_EXHAUSTED"
    TIME = "OVERALL_EXECUTION_DEADLINE_EXHAUSTED"
    EVIDENCE = "EXPERIMENT_EVIDENCE_LIMIT"
    FAILED = "WHYNOT_FAILED_DETAILS_WITHHELD"


class Exclusion(str, Enum):
    INDEXED_OR_UNSAFE_PATH = "INDEXED_OR_UNSAFE_MAPPING_PATH"
    UNKNOWN_KEY = "NOT_DECLARED_IN_CHART_DEFAULTS"
    PROVENANCE = "AMBIGUOUS_OR_UNSUPPORTED_PROVENANCE"


@dataclass(frozen=True, repr=False)
class GoalSpec:
    kind: str
    name: str | None = None
    type: GoalType = GoalType.RESOURCE_EXISTS
    schema_version: str = GOAL_SCHEMA


@dataclass(frozen=True)
class SearchLimits:
    max_candidates: int = 12
    max_renders: int = 60
    total_seconds: float = 120
    max_evidence_bytes: int = 32 * 1024 * 1024


@dataclass(frozen=True, repr=False)
class WhyNotRequest:
    render: RenderRequest
    helm_major_version: int
    goal: GoalSpec
    candidate_paths: tuple[tuple[str, ...], ...] = ()
    samples: int = 3
    limits: SearchLimits = field(default_factory=SearchLimits)


@dataclass(frozen=True, repr=False)
class CandidateMutation:
    id: str
    path: tuple[str, ...]
    before: bool
    after: bool
    provenance: ProvenanceRecord
    template_reference_observed: bool


@dataclass(frozen=True, repr=False)
class ExperimentObservation:
    id: str
    phase: str
    candidate_ref: str | None
    goal_matches: tuple[ResourceIdentity, ...]
    resources: tuple[ResourceObservation, ...]
    helm_version: str | None
    context_json: bytes


@dataclass(frozen=True)
class ExperimentResult:
    id: str
    candidate_ref: str
    status: ExperimentStatus
    observation_refs: tuple[str, ...]
    baseline_control_ref: str | None = None
    semantic_resource_changes: int = 0
    diagnostics: tuple[Reason, ...] = ()


@dataclass(frozen=True)
class VerifiedWitness:
    id: str
    candidate_ref: str
    observation_refs: tuple[str, ...]
    baseline_observation_refs: tuple[str, ...]
    baseline_control_ref: str
    graph: ImpactGraph = field(repr=False)


LIMITATIONS = (
    "A witness is one repeated local render experiment, not production deployment success.",
    "Witnesses are not claimed unique, globally minimal, necessary or universally sufficient.",
    "No witness observed concerns only the eligible candidates tested within this budget.",
    "Finite observations and baseline controls do not guarantee universal determinism.",
    "Static template references rank candidates; they do not prove dynamic template behavior.",
    "Only declared Boolean mapping leaves are flipped; "
    "lists, unknown keys and inline overrides are unsupported.",
    "Values, paths, identities, source metadata and fingerprints are withheld; export is explicit.",
    "Trusted Helm uses private inputs and execution limits, not an OS sandbox.",
)


@dataclass(frozen=True)
class WhyNotResult:
    status: Status
    baseline_validated: bool
    goal: GoalSpec = field(repr=False)
    candidates_considered: int = 0
    eligible_candidates: int = 0
    candidates: tuple[CandidateMutation, ...] = field(default=(), repr=False)
    experiments: tuple[ExperimentResult, ...] = ()
    witnesses: tuple[VerifiedWitness, ...] = ()
    observations: tuple[ExperimentObservation, ...] = field(default=(), repr=False)
    render_calls: int = 0
    budget_exhausted: bool = False
    search_complete: bool = False
    exclusions: tuple[tuple[Exclusion, int], ...] = ()
    diagnostics: tuple[Reason, ...] = ()
    render_diagnostics: tuple[str, ...] = ()
    limitations: tuple[str, ...] = LIMITATIONS
    schema_version: str = SCHEMA_VERSION


@dataclass(frozen=True)
class ConfidentialReport:
    """Immutable serialized allowlisted payload; callers receive copies when decoding."""

    payload_json: bytes = field(repr=False)
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict:
        return json.loads(self.payload_json)
