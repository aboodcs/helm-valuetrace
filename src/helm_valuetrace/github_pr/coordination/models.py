"""Trusted coordinator contracts. Native instances are not authentication evidence."""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass
from enum import Enum
from typing import Protocol

REPORT_NAMESPACE = "helm-valuetrace:pr-report:v1"
ERROR_CODES = frozenset(
    {
        "INVALID_COORDINATION",
        "COORDINATION_UNAVAILABLE",
        "COORDINATION_BUSY",
        "COORDINATION_CAPACITY",
        "LEASE_LOST",
        "INVALID_ATTEMPT_TRANSITION",
        "PUBLICATION_UNCERTAIN",
        "COORDINATION_DEADLINE",
        "PUBLICATION_SUPERSEDED",
    }
)


class CoordinationError(Exception):
    def __init__(self, code="COORDINATION_UNAVAILABLE"):
        super().__init__(
            code if type(code) is str and code in ERROR_CODES else "COORDINATION_UNAVAILABLE"
        )


def check(condition, code="INVALID_COORDINATION"):
    if not condition:
        raise CoordinationError(code)


def positive(value):
    check(type(value) is int and 0 < value < 2**63)


@dataclass(frozen=True)
class CoordinationKey:
    repository_id: int
    pull_request: int
    namespace: str = REPORT_NAMESPACE

    def validate(self):
        positive(self.repository_id)
        positive(self.pull_request)
        check(type(self.namespace) is str and re.fullmatch(r"[a-z0-9:-]{1,100}", self.namespace))

    def values(self):
        self.validate()
        return self.repository_id, self.pull_request, self.namespace


@dataclass(frozen=True)
class AttemptBinding:
    key: CoordinationKey
    installation_id: int
    app_id: int
    bot_user_id: int
    base_sha: str
    head_sha: str
    workflow_id: int
    workflow_revision: str
    run_id: int
    run_attempt: int
    artifact_id: int
    artifact_sha256: str
    archive_sha256: str
    report_sha256: str
    publisher_id: str

    def validate(self):
        check(type(self.key) is CoordinationKey)
        self.key.validate()
        for value in (
            self.installation_id,
            self.app_id,
            self.bot_user_id,
            self.workflow_id,
            self.run_id,
            self.run_attempt,
            self.artifact_id,
        ):
            positive(value)
        for value in (self.base_sha, self.head_sha, self.workflow_revision):
            check(type(value) is str and re.fullmatch(r"[0-9a-f]{40}", value))
        for value in (self.artifact_sha256, self.archive_sha256, self.report_sha256):
            check(type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value))
        check(
            type(self.publisher_id) is str
            and re.fullmatch(r"[a-zA-Z0-9:_-]{1,100}", self.publisher_id)
        )

    def canonical(self):
        self.validate()
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))

    @property
    def attempt_id(self):
        return hashlib.sha256(self.canonical().encode()).hexdigest()


class AttemptState(str, Enum):
    PENDING = "PENDING"
    LEASED = "LEASED"
    PREPARED = "PREPARED"
    MUTATION_IN_PROGRESS = "MUTATION_IN_PROGRESS"
    SUCCEEDED = "SUCCEEDED"
    UNCERTAIN = "UNCERTAIN"
    FAILED = "FAILED"
    SUPERSEDED = "SUPERSEDED"


@dataclass(frozen=True)
class AttemptRecord:
    attempt_id: str
    binding: AttemptBinding
    state: AttemptState
    generation: int
    operation: str | None
    comment_id: int | None
    updated_at: float


class OwnershipToken:
    """Opaque capability; only a SHA256 verifier is persisted. Never serialize it."""

    __slots__ = ("__value",)

    def __init__(self, value):
        check(type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value))
        self.__value = value

    def __repr__(self):
        return "<protected lease owner>"

    __str__ = __repr__

    def __reduce_ex__(self, protocol):
        raise TypeError("LEASE_SERIALIZATION_DISABLED")

    def __copy__(self):
        raise TypeError("LEASE_COPY_DISABLED")

    def __deepcopy__(self, memo):
        raise TypeError("LEASE_COPY_DISABLED")

    def _verifier(self):
        return hashlib.sha256(self.__value.encode()).hexdigest()


class Lease:
    __slots__ = ("_owner", "expires_at", "generation", "key")

    def __init__(self, key, generation, expires_at, owner):
        check(type(key) is CoordinationKey and type(owner) is OwnershipToken)
        key.validate()
        positive(generation)
        check(type(expires_at) in (int, float) and math.isfinite(expires_at))
        self.key, self.generation, self.expires_at, self._owner = key, generation, expires_at, owner

    def __repr__(self):
        return f"Lease(key={self.key!r}, generation={self.generation}, owner=<protected>)"

    def __reduce_ex__(self, protocol):
        raise TypeError("LEASE_SERIALIZATION_DISABLED")


@dataclass(frozen=True)
class CoordinationLimits:
    lease_seconds: float = 60.0
    renewal_seconds: float = 15.0
    acquisition_seconds: float = 5.0
    max_waiters: int = 16
    reconciliation_attempts: int = 2
    retention_seconds: float = 7 * 86400.0
    max_attempts: int = 10000
    backend_seconds: float = 1.0
    poll_seconds: float = 0.02

    def validate(self):
        for value, low, high in (
            (self.lease_seconds, 1, 300),
            (self.renewal_seconds, 0.1, self.lease_seconds / 2),
            (self.acquisition_seconds, 0.01, 30),
            (self.backend_seconds, 0.01, 5),
            (self.retention_seconds, 60, 30 * 86400),
            (self.poll_seconds, 0.001, 0.25),
        ):
            check(type(value) in (int, float) and math.isfinite(value) and low <= value <= high)
        for value, high in (
            (self.max_waiters, 64),
            (self.reconciliation_attempts, 5),
            (self.max_attempts, 100000),
        ):
            check(type(value) is int and 1 <= value <= high)


class CoordinationBackend(Protocol):
    """Linearizable storage operations, storage-side time, durable fail-closed CAS.

    The caller and backend access must be isolated from untrusted analysis. A future
    multi-host implementation must authenticate callers and enforce deployment ACLs.
    """

    limits: CoordinationLimits

    def record_attempt(self, binding: AttemptBinding) -> AttemptRecord: ...
    def acquire(self, key: CoordinationKey, timeout: float | None = None) -> Lease: ...
    def inspect(self, lease: Lease) -> bool: ...
    def renew(self, lease: Lease) -> Lease: ...
    def release(self, lease: Lease) -> bool: ...
    def check_fence(self, lease: Lease) -> None: ...
    def recover(self, lease: Lease) -> tuple[AttemptRecord, ...]: ...
    def transition(
        self,
        lease: Lease,
        attempt_id: str,
        state: AttemptState,
        *,
        operation: str | None = None,
        comment_id: int | None = None,
    ) -> AttemptRecord: ...
    def inspect_attempt(self, attempt_id: str) -> AttemptRecord | None: ...
