"""Immutable diagnostic contracts. Every public explanation is fixed policy text."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from helm_valuetrace.impact.models import EvidenceRecord
from helm_valuetrace.rendering.contracts import ResourceIdentity

SCHEMA_VERSION = "valuetrace.diagnostics/v1"


class RuleId(str, Enum):
    ENV_REFRESH = "ENV_CONFIG_CHANGE_WITHOUT_POD_TEMPLATE_UPDATE"
    SERVICE_SELECTOR = "SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH"


class EvidenceClass(str, Enum):
    OBSERVED = "OBSERVED"
    INFERRED = "INFERRED"
    INCONCLUSIVE = "INCONCLUSIVE"


class Severity(str, Enum):
    ADVISORY = "ADVISORY"


class Status(str, Enum):
    FINDINGS = "FINDINGS"
    NO_FINDINGS = "NO_FINDINGS"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    PARTIAL = "PARTIAL"
    INCONCLUSIVE = "INCONCLUSIVE"


class Reason(str, Enum):
    IMPACT = "COMPLETE_IMPACT_OBSERVATIONS_REQUIRED"
    INVALID = "INVALID_DIAGNOSTIC_INPUT_DETAILS_WITHHELD"
    LIMIT = "DIAGNOSTIC_PROCESSING_LIMIT"
    ENV = "UNSUPPORTED_OR_AMBIGUOUS_ENVIRONMENT_CONFIGURATION"
    TARGET = "REFERENCE_NOT_RESOLVED_IN_BOTH_RENDERED_NAMESPACES"
    DATA = "UNSUPPORTED_CONFIGURATION_DATA_REPRESENTATION"
    IMMUTABLE = "IMMUTABLE_CONFIGURATION_CHANGE_REQUIRES_SEPARATE_VERIFICATION"
    OVERRIDE = "ENV_FROM_EFFECTIVE_VARIABLES_NOT_ESTABLISHED"
    DEPLOYMENT = "UNSUPPORTED_DEPLOYMENT_POD_TEMPLATE"
    SELECTOR = "UNSUPPORTED_SERVICE_SELECTOR"


class FactCode(str, Enum):
    DATA_CHANGED = "REFERENCED_CONFIGURATION_DATA_CHANGED"
    ENV_REFERENCE = "ENVIRONMENT_REFERENCE_PRESENT_BEFORE_AND_AFTER"
    TEMPLATE_UNCHANGED = "DEPLOYMENT_POD_TEMPLATE_UNCHANGED"
    BEFORE_MATCH = "SERVICE_MATCHED_RENDERED_DEPLOYMENT_BEFORE"
    AFTER_NO_MATCH = "NO_RENDERED_DEPLOYMENT_MATCHES_SERVICE_AFTER"


@dataclass(frozen=True)
class DiagnosticLimits:
    max_resources: int = 2000
    max_references: int = 10000
    max_comparisons: int = 50000
    max_findings: int = 256
    max_checks: int = 256


@dataclass(frozen=True)
class ResourceReference:
    id: str
    kind: str
    impact_resource_ref: str | None = None
    identity: ResourceIdentity | None = field(default=None, repr=False)


@dataclass(frozen=True, repr=False)
class FindingIdentity:
    rule_id: RuleId
    resources: tuple[ResourceIdentity, ...]


@dataclass(frozen=True)
class ObservedFact:
    code: FactCode
    resource_refs: tuple[str, ...]
    observation_refs: tuple[str, ...]
    field_change_refs: tuple[str, ...]
    impact_evidence_refs: tuple[str, ...]
    classification: EvidenceClass = EvidenceClass.OBSERVED


@dataclass(frozen=True)
class DiagnosticFinding:
    id: str
    rule_id: RuleId
    severity: Severity
    classification: EvidenceClass
    resource_refs: tuple[str, ...]
    observation_refs: tuple[str, ...]
    field_change_refs: tuple[str, ...]
    impact_evidence_refs: tuple[str, ...]
    facts: tuple[ObservedFact, ...]
    explanation: str
    limitations: tuple[str, ...]
    suggested_verification: str
    schema_version: str = SCHEMA_VERSION


@dataclass(frozen=True)
class InconclusiveCheck:
    rule_id: RuleId
    reason: Reason
    resource_refs: tuple[str, ...] = ()
    classification: EvidenceClass = EvidenceClass.INCONCLUSIVE


@dataclass(frozen=True)
class RuleEvaluation:
    rule_id: RuleId
    status: Status
    applicable_checks: int
    finding_refs: tuple[str, ...]
    inconclusive_checks: tuple[InconclusiveCheck, ...]


LIMITATIONS = (
    "Offline rendered observations do not establish live application failure or deployment safety.",
    "Finite reproducibility samples do not guarantee universal determinism.",
    "Other Pods, workload kinds, releases and externally managed endpoints "
    "are outside Deployment scope.",
    "External controllers or manual actions may trigger a rollout; none are inspected here.",
    "Helm execution limits and private inputs are not an OS sandbox; "
    "Helm/adapters must be trusted.",
    "Values, dynamic keys, names, source metadata and manifest fingerprints remain confidential.",
)

EXPLANATIONS = {
    RuleId.ENV_REFRESH: (
        "Referenced configuration data changed while the rendered Deployment Pod Template "
        "and environment reference stayed unchanged. Existing Pods consuming the old environment "
        "value will not automatically receive the new value from this configuration update."
    ),
    RuleId.SERVICE_SELECTOR: (
        "The Service matched at least one rendered Deployment Pod Template before, but matches "
        "none afterward in the same namespace. This is a newly observed mismatch within the "
        "analyzed Deployment scope; it does not establish zero live endpoints or broken traffic."
    ),
}
RULE_LIMITATIONS = {
    RuleId.ENV_REFRESH: (
        "This is a static refresh risk, not evidence that a live application "
        "currently uses stale data.",
        "envFrom findings establish a data-source refresh risk, "
        "not every effective variable or application use.",
        "Immutable resources, stringData and ambiguous environment overrides "
        "require separate verification.",
    ),
    RuleId.SERVICE_SELECTOR: (
        "Only supported rendered Deployment Pod Template labels are matched; "
        "Deployment metadata labels are not used.",
        "Other rendered workload kinds may provide matching Pods "
        "and are not evaluated by this rule.",
        "Existing cluster workloads, other releases and externally managed "
        "endpoints are not inspected.",
    ),
}
ACTIONS = {
    RuleId.ENV_REFRESH: (
        "Verify whether the intended delivery process replaces the consuming Pods and whether "
        "new Pods receive the intended environment configuration."
    ),
    RuleId.SERVICE_SELECTOR: (
        "Verify the intended Service selector against Pod Template labels and review the "
        "actual EndpointSlices and intended workload scope before concluding traffic is affected."
    ),
}


@dataclass(frozen=True)
class DiagnosticResult:
    status: Status
    complete: bool
    rules: tuple[RuleEvaluation, ...]
    findings: tuple[DiagnosticFinding, ...] = ()
    resources: tuple[ResourceReference, ...] = ()
    observation_refs: tuple[str, ...] = ()
    impact_evidence_refs: tuple[str, ...] = ()
    evidence_records: tuple[EvidenceRecord, ...] = field(default=(), repr=False)
    limitations: tuple[str, ...] = LIMITATIONS
    schema_version: str = SCHEMA_VERSION
