"""Versioned internal contracts. Manifest-bearing objects are never report payloads."""

from __future__ import annotations

import math
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

SCHEMA_VERSION = "valuetrace.render/v1"
# All other diagnostic codes represent failure or unknown evidence, never success.
RENDER_WARNINGS = frozenset({"HELM_DIAGNOSTICS_WITHHELD"})
RENDER_LIMITATIONS = (
    "No differences observed is a finite observation, not a determinism guarantee.",
    "Experimental local client rendering; no cluster validation or live lookup results.",
    "Helm schema validation is disabled to prevent remote schema retrieval; use trace validation.",
    "Process deadlines, input/output bounds and private files are not an OS sandbox.",
    "Fingerprints are confidential HMACs stable only within this engine session.",
)


class RenderStatus(str, Enum):
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"


class CheckStatus(str, Enum):
    NO_DIFFERENCES_OBSERVED = "NO_DIFFERENCES_OBSERVED"
    DIFFERENCES_OBSERVED = "DIFFERENCES_OBSERVED"
    INCONCLUSIVE = "INCONCLUSIVE"


@dataclass(frozen=True)
class ExecutionLimits:
    timeout_seconds: float = 20
    max_output_bytes: int = 8 * 1024 * 1024
    max_input_bytes: int = 32 * 1024 * 1024
    max_files: int = 4096
    max_resources: int = 1000
    max_changes: int = 2000


def validate_execution_limits(limits: ExecutionLimits) -> None:
    if (
        type(limits.timeout_seconds) not in (int, float)
        or not math.isfinite(limits.timeout_seconds)
        or not 0 < limits.timeout_seconds <= 300
    ):
        raise RenderFailure("INVALID_EXECUTION_LIMITS")
    for value, ceiling in (
        (limits.max_output_bytes, 32 * 1024 * 1024),
        (limits.max_input_bytes, 64 * 1024 * 1024),
        (limits.max_files, 10000),
        (limits.max_resources, 10000),
        (limits.max_changes, 10000),
    ):
        if type(value) is not int or not 0 < value <= ceiling:
            raise RenderFailure("INVALID_EXECUTION_LIMITS")


@dataclass(frozen=True, repr=False)
class HelmOverride:
    flag: str
    value: str


@dataclass(frozen=True, repr=False)
class RenderRequest:
    chart: Path
    values_files: tuple[Path, ...] = ()
    overrides: tuple[HelmOverride, ...] = ()
    release_name: str = "valuetrace-check"
    namespace: str = "default"
    helm_executable: str = "helm"
    expected_helm_version: str | None = None
    kube_version: str = "1.30.0"
    api_versions: tuple[str, ...] = ()
    is_upgrade: bool = False
    limits: ExecutionLimits = field(default_factory=ExecutionLimits)


def render_context(request: RenderRequest) -> dict:
    return {
        "release_name": request.release_name,
        "namespace": request.namespace,
        "kube_version": request.kube_version,
        "api_versions": list(request.api_versions),
        "is_upgrade": request.is_upgrade,
        "include_crds": True,
        "schema_validation": False,
        "mode": "client",
        "fingerprint_scope": "engine-session",
    }


@dataclass(frozen=True, order=True, repr=False)
class ResourceIdentity:
    """API version is a field, not part of Kubernetes object identity."""

    group: str
    kind: str
    namespace: str
    name: str


@dataclass(frozen=True, repr=False)
class RenderedResource:
    identity: ResourceIdentity
    manifest: dict[str, Any]


@dataclass(frozen=True)
class RenderResult:
    """Adapter observation; capture_observation enforces the shared state contract.

    Complete SUCCESS requires a fingerprint, validated resources/context/version
    and only RENDER_WARNINGS diagnostics. Incomplete SUCCESS is not usable evidence.
    FAILED must be incomplete, without resources or a fingerprint. Its diagnostic
    details are sanitized; a failed observation can never establish comparison.
    """

    status: RenderStatus
    resources: tuple[RenderedResource, ...] = field(default=(), repr=False)
    fingerprint: str | None = None
    diagnostics: tuple[str, ...] = ()
    helm_version: str | None = None
    context: dict[str, Any] = field(default_factory=dict, repr=False)
    complete: bool = False
    limitations: tuple[str, ...] = ()
    schema_version: str = SCHEMA_VERSION


@dataclass(frozen=True, repr=False)
class FieldChange:
    path: tuple[str | int, ...]
    operation: str
    before: Any = None
    after: Any = None


@dataclass(frozen=True, repr=False)
class ResourceChange:
    identity: ResourceIdentity
    operation: str
    fields: tuple[FieldChange, ...] = ()


@dataclass(frozen=True)
class SampleComparison:
    baseline_sample: int
    sample: int
    changes: tuple[ResourceChange, ...] = field(default=(), repr=False)


@dataclass(frozen=True)
class ReproducibilityResult:
    status: CheckStatus
    requested_samples: int
    samples: tuple[RenderResult, ...] = field(default=(), repr=False)
    comparisons: tuple[SampleComparison, ...] = field(default=(), repr=False)
    differences_observed: bool | None = None
    complete: bool = False
    diagnostics: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()
    schema_version: str = SCHEMA_VERSION


class RenderSession(Protocol):
    def render(self) -> RenderResult: ...


class RenderAdapter(Protocol):
    """Prepare immutable inputs once; implementations may use CLI or Go SDK."""

    def prepare(self, request: RenderRequest) -> AbstractContextManager[RenderSession]: ...


class RenderFailure(Exception):
    """Only fixed, value-free diagnostic codes may cross this boundary."""

    _CODES = frozenset(
        [
            "AMBIGUOUS_YAML_MAPPING",
            "UNSUPPORTED_YAML_TAG",
            "OUTPUT_LIMIT",
            "MANIFEST_PROCESSING_LIMIT",
            "UNRECOGNIZED_MANIFEST_DOCUMENT",
            "RESOURCE_LIMIT",
            "INVALID_OR_UNSUPPORTED_MANIFEST_YAML",
            "INVALID_RESOURCE_IDENTITY",
            "CONFLICTING_RESOURCE_SCOPE",
            "UNSUPPORTED_RESOURCE_SCOPE",
            "INVALID_RESOURCE_NAMESPACE",
            "DUPLICATE_RESOURCE_IDENTITY",
            "COMPARISON_LIMIT",
            "INVALID_SAMPLE_COUNT",
            "RENDER_COMPARISON_INCOMPLETE",
            "RENDER_CONTEXT_CHANGED",
            "INCONSISTENT_SEMANTIC_FINGERPRINT",
            "UNSUPPORTED_EXECUTION_PLATFORM",
            "HELM_EXECUTION_UNAVAILABLE",
            "EXECUTION_TIMEOUT",
            "INVALID_EXECUTION_LIMITS",
            "INVALID_RENDER_CONTEXT",
            "INVALID_HELM_VERSION_SELECTION",
            "INPUT_LIMIT",
            "UNSUPPORTED_HELM_OVERRIDE",
            "INVALID_HELM_OVERRIDE",
            "INPUT_FILE_LIMIT",
            "UNSUPPORTED_INPUT_FILE",
            "INPUT_SIZE_LIMIT",
            "INVALID_HELMIGNORE_PATTERN",
            "UNSUPPORTED_HELMIGNORE_PATTERN",
            "UNSUPPORTED_HELMIGNORE_ENCODING",
            "HELMIGNORE_LIMIT",
            "HELMIGNORE_MATCH_LIMIT",
            "INPUT_CHANGED_DURING_SNAPSHOT",
            "INPUT_DEPTH_LIMIT",
            "UNSUPPORTED_INPUT_SYMLINK",
            "PACKAGED_DEPENDENCIES_UNSUPPORTED",
            "HELM_EXECUTABLE_CHANGED",
            "HELM_RENDER_FAILED_OUTPUT_WITHHELD",
            "INVALID_LOCAL_CHART",
            "HELM_VERSION_UNAVAILABLE",
            "INCOMPATIBLE_HELM_VERSION",
            "HELM_VERSION_MISMATCH",
            "LOCAL_INPUT_OR_EXECUTABLE_UNAVAILABLE",
            "INVALID_ADAPTER_RESULT",
            "PREPARED_INPUT_CHANGED",
            "RENDER_CHECK_FAILED_DETAILS_WITHHELD",
            "HELM_RENDER_FAILED_DETAILS_WITHHELD",
            "HELM_DIAGNOSTICS_WITHHELD",
        ]
    )

    def __init__(self, code: str):
        super().__init__(self.safe_code(code))

    @classmethod
    def safe_code(cls, code: str) -> str:
        return (
            code
            if isinstance(code, str) and code in cls._CODES
            else ("RENDER_CHECK_FAILED_DETAILS_WITHHELD")
        )


class UnsafeChartLink(RenderFailure):
    """A link in the chart that is not followed; names the link (a chart path) and why."""

    def __init__(self, link: str, reason: str):
        super().__init__("UNSUPPORTED_INPUT_SYMLINK")
        self.detail = f"{link} {reason}"


class UnsafeChartFile(RenderFailure):
    """A file in the chart that is not read (a pipe, socket or device); names it and why."""

    def __init__(self, path: str, reason: str):
        super().__init__("UNSUPPORTED_INPUT_FILE")
        self.detail = f"{path} {reason}"


def safe_limitation(message: str) -> str:
    return message if message in RENDER_LIMITATIONS else "Additional adapter limitations withheld."
