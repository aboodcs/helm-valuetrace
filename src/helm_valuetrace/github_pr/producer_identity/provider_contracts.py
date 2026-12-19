"""Independent provider/custody contracts. A typed record alone is not authentication."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from helm_valuetrace.github_pr.artifact_acquisition.models import ArtifactRequest
from helm_valuetrace.github_pr.secrets import Secret

from .crypto import GITHUB_ISSUER, TrustedKeyPolicy, TrustedSigningKey, digest, integer, text_value
from .errors import IdentityVerificationError, check


@dataclass(frozen=True)
class ProviderPrincipal:
    service: str
    role: str = "trusted-verifier"

    def validate(self):
        check(text_value(self.service, 128) and self.role == "trusted-verifier", "INVALID_SCOPE")


@dataclass(frozen=True)
class CustodyPolicy:
    observer_id: str
    approval_authority: str
    policy_version: str
    verifier_service: str
    oidc_keys: TrustedKeyPolicy
    observer_keys: TrustedKeyPolicy
    approval_keys: TrustedKeyPolicy
    app_spki_sha256: tuple[str, ...]

    def validate(self):
        for value in (
            self.observer_id,
            self.approval_authority,
            self.policy_version,
            self.verifier_service,
        ):
            check(text_value(value, 128), "INVALID_POLICY")
        roots = (self.oidc_keys, self.observer_keys, self.approval_keys)
        for root in roots:
            check(type(root) is TrustedKeyPolicy, "INVALID_POLICY")
            root.validate()
        check(self.oidc_keys.issuer == GITHUB_ISSUER, "INVALID_POLICY")
        check(len({root.issuer for root in roots}) == 3, "INVALID_POLICY")
        check(self.approval_authority == self.approval_keys.issuer)
        check(type(self.app_spki_sha256) is tuple and 1 <= len(self.app_spki_sha256) <= 8)
        check(all(digest(value) for value in self.app_spki_sha256))
        # Public pins establish intended role separation; actual custody must be deployed/audited.
        groups = [{pin.spki_sha256 for pin in root.pins} for root in roots]
        groups.append(set(self.app_spki_sha256))
        check(len(groups[-1]) == len(self.app_spki_sha256))
        check(all(not a & b for i, a in enumerate(groups) for b in groups[i + 1 :]))


@dataclass(frozen=True)
class ObserverPolicy:
    custody: CustodyPolicy
    job_id: int
    job_name: str
    head_repository_owner_id: int
    artifact_contract: str = "canonical-local-zip-v1"
    artifact_name: str = "valuetrace-report"
    max_observation_age: int = 60
    max_state_age: int = 30
    max_evidence_seconds: int = 300
    provider_seconds: int = 3
    operation_seconds: int = 15
    minimum_epoch: int = 1

    def validate(self):
        check(type(self.custody) is CustodyPolicy)
        self.custody.validate()
        check(integer(self.job_id) and text_value(self.job_name, 128))
        check(integer(self.head_repository_owner_id))
        check(self.artifact_contract == "canonical-local-zip-v1")
        check(text_value(self.artifact_name, 100))
        check(integer(self.max_observation_age, 1, 120) and integer(self.max_state_age, 1, 60))
        check(integer(self.max_evidence_seconds, 1, 300))
        check(integer(self.provider_seconds, 1, 5) and integer(self.operation_seconds, 1, 30))
        check(self.provider_seconds <= self.operation_seconds and integer(self.minimum_epoch))


@dataclass(frozen=True)
class EvidenceRequest:
    artifact: ArtifactRequest
    observer_id: str
    policy_version: str
    producer_token_sha256: str

    def validate(self):
        check(type(self.artifact) is ArtifactRequest, "INVALID_PROVIDER_EVIDENCE")
        self.artifact.validate()
        check(text_value(self.observer_id, 128) and text_value(self.policy_version, 128))
        check(digest(self.producer_token_sha256))


@dataclass(frozen=True)
class EvidenceBatch:
    statements: tuple[Secret, ...] = field(repr=False)

    def validate(self):
        check(
            type(self.statements) is tuple
            and len(self.statements) == 1
            and type(self.statements[0]) is Secret,
            "INVALID_PROVIDER_EVIDENCE",
        )
        check(
            len(self.statements[0]._authorization_value()) <= 24 * 1024, "INVALID_PROVIDER_EVIDENCE"
        )


@dataclass(frozen=True)
class AuthorizationState:
    observer_id: str
    policy_version: str
    approval_authority: str
    epoch: int
    active_key_ids: tuple[str, ...]
    observed_at: int
    expires_at: int
    enabled: bool = True

    def validate(self):
        check(
            text_value(self.observer_id, 128)
            and text_value(self.policy_version, 128)
            and text_value(self.approval_authority, 128)
        )
        check(integer(self.epoch) and type(self.enabled) is bool)
        check(type(self.active_key_ids) is tuple and 0 <= len(self.active_key_ids) <= 8)
        check(all(text_value(kid, 128) for kid in self.active_key_ids))
        check(len(set(self.active_key_ids)) == len(self.active_key_ids))
        check(integer(self.observed_at) and integer(self.expires_at))
        check(0 < self.expires_at - self.observed_at <= 60)


@dataclass(frozen=True)
class ObservationBinding:
    observer_id: str
    policy_version: str
    approval_authority: str
    observed_at: int
    head_repository_owner_id: int
    artifact_contract: str
    uploaded_content_sha256: str | None
    api_metadata_sha256: str | None
    producer_status: str
    producer_conclusion: str
    authorization_epoch: int
    expires_at: int


@dataclass(frozen=True)
class ProviderAuditEvent:
    observer_id: str
    policy_version: str
    request_id: str
    repository_id: int
    pull_request: int
    timestamp: int
    statement_sha256: str | None
    decision: str
    diagnostic: str | None = None

    def validate(self):
        check(text_value(self.observer_id, 128) and text_value(self.policy_version, 128))
        check(type(self.request_id) is str and len(self.request_id) == 32)
        check(digest(self.request_id + self.request_id))
        check(
            integer(self.repository_id) and integer(self.pull_request) and integer(self.timestamp)
        )
        check(
            self.decision
            in ("evidence_verified", "evidence_denied", "provider_unavailable", "provider_timeout"),
            "INVALID_SCOPE",
        )
        check(self.statement_sha256 is None or digest(self.statement_sha256))
        if self.decision == "evidence_verified":
            check(digest(self.statement_sha256) and self.diagnostic is None, "INVALID_SCOPE")
        else:
            check(
                type(self.diagnostic) is str
                and IdentityVerificationError(self.diagnostic).code == self.diagnostic,
                "INVALID_SCOPE",
            )


class IndependentEvidenceProvider(Protocol):
    def evidence(
        self, request: EvidenceRequest, *, principal: ProviderPrincipal, deadline: float
    ) -> EvidenceBatch:
        """Authenticate the actual service caller; observe independently before signing.

        Principal is trusted configuration, not proof of a peer identity. A deployed
        adapter must enforce authenticated channel/RBAC, cancellation and size bounds.
        Worker/report metadata alone cannot establish completion, job or runner facts.
        """
        ...


class AuthorizationStateProvider(Protocol):
    def current(
        self, observer_id: str, *, principal: ProviderPrincipal, deadline: float
    ) -> AuthorizationState:
        """Authenticated durable policy/revocation state; epochs never decrease.

        Caller has read-only access. Rotation, disablement and policy changes must
        increment epoch atomically. No stale cache or offline fallback on outage.
        """
        ...


class ProviderAuditLog(Protocol):
    def append(
        self, event: ProviderAuditEvent, *, principal: ProviderPrincipal, deadline: float
    ) -> bool:
        """Acknowledge durable append only; no raw tokens, bodies, keys or admin access.

        The deployed service ingress must record denials and outages using fixed
        diagnostics, including when no statement exists. Logging failure never
        authorizes a request. Emergency local spooling needs separate custody review.
        """
        ...


class OIDCTrustRootAcquisition(Protocol):
    def acquire(
        self, policy: TrustedKeyPolicy, *, principal: ProviderPrincipal, deadline: float
    ) -> tuple[TrustedSigningKey, ...]:
        """Fetch public keys using independently configured issuer/pins/HTTPS/cache policy.

        No JWT-driven URL, discovery or algorithm negotiation. The existing
        JWTSignatureVerifier independently checks returned keys and cache lifetimes.
        """
        ...


class ApprovalSignerCustody(Protocol):
    def sign_observed(
        self,
        request: EvidenceRequest,
        statement_sha256: str,
        *,
        principal: ProviderPrincipal,
        deadline: float,
    ) -> Secret:
        """Future authenticated signing boundary; not an implemented approval signer.

        Service independently validates the referenced observation and policy, not
        merely this hash. No key export/raw backend capability, worker caller, App
        key reuse or arbitrary-message signing; custody/RBAC/audit require deployment.
        """
        ...


@dataclass(frozen=True)
class KeyLifecycleRequest:
    observer_id: str
    policy_version: str
    expected_epoch: int
    retiring_key_id: str
    successor_key_id: str | None
    effective_at: int

    def validate(self):
        check(text_value(self.observer_id, 128) and text_value(self.policy_version, 128))
        check(integer(self.expected_epoch) and integer(self.effective_at))
        check(text_value(self.retiring_key_id, 128))
        check(
            self.successor_key_id is None
            or (
                text_value(self.successor_key_id, 128)
                and self.successor_key_id != self.retiring_key_id
            )
        )


class SigningKeyLifecycle(Protocol):
    def transition(self, request: KeyLifecycleRequest, *, deadline: float) -> AuthorizationState:
        """Separate authenticated administrator interface, NEVER a verifier capability.

        Compare-and-swap expected epoch; atomically retire the old key, activate
        only a separately pinned/custodied successor and increment durable epoch.
        Apply authority/policy/activation checks and durable audit before returning.
        No key generation/export, arbitrary signing, worker callers or rollback.
        Transport authenticates the administrator; record fields are not caller auth.
        """
        ...
