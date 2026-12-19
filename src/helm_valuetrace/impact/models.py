"""Immutable internal impact evidence. These objects are not report payloads."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from helm_valuetrace.models import PathKey, SourceType
from helm_valuetrace.rendering.contracts import RenderRequest, RenderStatus, ResourceIdentity

SCHEMA_VERSION = "valuetrace.impact/v1"


class Classification(str, Enum):
    VERIFIED = "VERIFIED"
    ASSOCIATED = "ASSOCIATED"
    INCONCLUSIVE = "INCONCLUSIVE"


class ChangeCategory(str, Enum):
    ADDED = "added"
    REMOVED = "removed"
    MODIFIED = "modified"
    TYPE_CHANGED = "type_changed"


class EdgeKind(str, Enum):
    SOURCE_CONTRIBUTED_VALUE = "SOURCE_CONTRIBUTED_VALUE"
    VALUE_CHANGED_WITH_RESOURCE = "VALUE_CHANGED_WITH_RESOURCE"
    RESOURCE_CONTAINS_FIELD_CHANGE = "RESOURCE_CONTAINS_FIELD_CHANGE"
    VALUE_IMPACT_VERIFIED = "VALUE_IMPACT_VERIFIED"


class EvidenceKind(str, Enum):
    CONTROLLED_INPUTS = "CONTROLLED_INPUTS"
    PROVENANCE = "PROVENANCE"
    BEFORE_REPEATABILITY = "BEFORE_REPEATABILITY"
    AFTER_REPEATABILITY = "AFTER_REPEATABILITY"
    SEMANTIC_COMPARISON = "SEMANTIC_COMPARISON"
    SINGLE_CHANGE_IMPACT = "SINGLE_CHANGE_IMPACT"


class ValueEffect(str, Enum):
    OBSERVED = "OBSERVED"
    NO_EFFECT_OBSERVED = "NO_EFFECT_OBSERVED"
    NOT_ISOLATED = "NOT_ISOLATED"


class Side(str, Enum):
    BEFORE = "before"
    AFTER = "after"


class Diagnostic(str, Enum):
    INVALID_REQUEST = "INVALID_IMPACT_REQUEST"
    UNSUPPORTED_CHART = "UNSUPPORTED_IMPACT_CHART"
    INPUT_FAILED = "INPUT_CAPTURE_OR_RESOLUTION_FAILED"
    INPUT_CHANGED = "CAPTURED_INPUT_CHANGED"
    VALUE_LIMIT = "VALUE_PROCESSING_LIMIT"
    GRAPH_LIMIT = "IMPACT_GRAPH_LIMIT"
    RENDER_FAILED = "RENDER_COMPARISON_INCOMPLETE"
    NON_REPRODUCIBLE = "NON_REPRODUCIBLE_RENDERING"
    CONTROL_MISMATCH = "RENDER_CONTROL_MISMATCH"
    HELM_MAJOR_MISMATCH = "HELM_MAJOR_VERSION_MISMATCH"
    INCONSISTENT_OBSERVATION = "INCONSISTENT_PAIRED_OBSERVATION"
    UNSUPPORTED_CHANGE = "UNSUPPORTED_SINGLE_VALUE_TRANSITION"
    UNEXPLAINED_CHANGE = "RENDER_CHANGE_WITHOUT_EFFECTIVE_VALUE_CHANGE"
    FAILED = "IMPACT_FAILED_DETAILS_WITHHELD"
    DEPENDENCY_MODE_REQUIRED = "LOCAL_DEPENDENCY_MODE_REQUIRED"
    DEPENDENCY_LAYOUT = "LOCAL_DEPENDENCY_LAYOUT_UNSUPPORTED"
    DEPENDENCY_MISSING = "LOCAL_DEPENDENCY_MISSING"
    DEPENDENCY_VERSION = "LOCAL_DEPENDENCY_VERSION_UNSUPPORTED"
    DEPENDENCY_TAGS = "LOCAL_DEPENDENCY_TAGS_UNSUPPORTED"
    DEPENDENCY_IMPORT = "LOCAL_DEPENDENCY_IMPORT_VALUES_UNSUPPORTED"
    DEPENDENCY_NESTED = "LOCAL_DEPENDENCY_NESTED_UNSUPPORTED"
    DEPENDENCY_LIBRARY = "LOCAL_DEPENDENCY_LIBRARY_UNSUPPORTED"
    DEPENDENCY_GLOBALS = "LOCAL_DEPENDENCY_GLOBALS_UNSUPPORTED"
    DEPENDENCY_VALUES = "LOCAL_DEPENDENCY_VALUES_UNSUPPORTED"
    DEPENDENCY_CONDITION = "LOCAL_DEPENDENCY_CONDITION_UNSUPPORTED"
    DEPENDENCY_LIMIT = "LOCAL_DEPENDENCY_LIMIT"


LIMITATIONS = (
    "VERIFIED means a repeatable local manifest observation under one controlled value change.",
    "Finite observations do not establish universal necessity, sufficiency or determinism.",
    "Runtime Kubernetes behavior, admission and deployment safety are not verified.",
    "Multiple changed values form one group association; individual responsibility is unresolved.",
    "No observed effect applies only to this configuration pair and observation budget.",
    "Dependencies require explicit validated local mode; excluded shapes are inconclusive.",
    "The renderer uses process limits and private inputs, not an OS sandbox; Helm must be trusted.",
    "Public reports withhold values, source metadata, configuration paths and manifest identities.",
)


@dataclass(frozen=True)
class GraphLimits:
    max_nodes: int = 5000
    max_edges: int = 5000
    max_value_changes: int = 256


@dataclass(frozen=True, repr=False)
class ImpactRequest:
    render: RenderRequest
    helm_major_version: int
    before_values: tuple[Path, ...] = ()
    after_values: tuple[Path, ...] = ()
    samples: int = 3
    limits: GraphLimits = field(default_factory=GraphLimits)
    local_dependencies: bool = False


@dataclass(frozen=True, repr=False)
class AssignmentRecord:
    source: str
    source_type: SourceType
    line: int | None
    column: int | None
    value_json: bytes


@dataclass(frozen=True, repr=False)
class ProvenanceRecord:
    winner: AssignmentRecord | None
    origin: AssignmentRecord | None
    contributors: tuple[AssignmentRecord, ...]
    generated: AssignmentRecord | None
    history: tuple[tuple[PathKey, AssignmentRecord], ...]


@dataclass(frozen=True, repr=False)
class SourceNode:
    id: str
    source_type: SourceType
    source: str


@dataclass(frozen=True, repr=False)
class ValueChangeNode:
    id: str
    path: PathKey
    category: ChangeCategory
    before_json: bytes | None
    after_json: bytes | None
    before_provenance: ProvenanceRecord
    after_provenance: ProvenanceRecord
    effect: ValueEffect


@dataclass(frozen=True, repr=False)
class ResourceChangeNode:
    id: str
    identity: ResourceIdentity
    category: ChangeCategory
    before_json: bytes | None
    after_json: bytes | None


@dataclass(frozen=True, repr=False)
class FieldChangeNode:
    id: str
    resource_id: str
    path: PathKey
    category: ChangeCategory
    before_json: bytes | None
    after_json: bytes | None


@dataclass(frozen=True)
class ImpactEdge:
    id: str
    kind: EdgeKind
    source_ids: tuple[str, ...]
    target_ids: tuple[str, ...]
    classification: Classification
    evidence_refs: tuple[str, ...]
    side: Side | None = None


@dataclass(frozen=True)
class EvidenceRecord:
    id: str
    kind: EvidenceKind
    classification: Classification
    observation_refs: tuple[str, ...] = ()
    chart_token: str | None = field(default=None, repr=False)


@dataclass(frozen=True, repr=False)
class ResourceObservation:
    identity: ResourceIdentity
    manifest_json: bytes


@dataclass(frozen=True, repr=False)
class Observation:
    id: str
    side: Side
    sample: int
    helm_version: str | None
    context_json: bytes
    fingerprint: str | None
    resources: tuple[ResourceObservation, ...]
    status: RenderStatus
    complete: bool
    diagnostics: tuple[str, ...]


@dataclass(frozen=True)
class ImpactGraph:
    sources: tuple[SourceNode, ...] = field(default=(), repr=False)
    values: tuple[ValueChangeNode, ...] = field(default=(), repr=False)
    resources: tuple[ResourceChangeNode, ...] = field(default=(), repr=False)
    fields: tuple[FieldChangeNode, ...] = field(default=(), repr=False)
    edges: tuple[ImpactEdge, ...] = ()
    evidence: tuple[EvidenceRecord, ...] = ()
    schema_version: str = SCHEMA_VERSION


@dataclass(frozen=True)
class ImpactResult:
    classification: Classification
    complete: bool
    graph: ImpactGraph = field(default_factory=ImpactGraph)
    observations: tuple[Observation, ...] = field(default=(), repr=False)
    before_values_json: bytes | None = field(default=None, repr=False)
    after_values_json: bytes | None = field(default=None, repr=False)
    manifest_difference_observed: bool | None = None
    requested_samples: int = 3
    diagnostics: tuple[Diagnostic, ...] = ()
    render_diagnostics: tuple[str, ...] = ()
    limitations: tuple[str, ...] = LIMITATIONS
    schema_version: str = SCHEMA_VERSION
