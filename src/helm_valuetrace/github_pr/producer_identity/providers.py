"""Versioned independent observer verification, bounded calls and audited approval.

No network, secret manager, KMS, root retrieval or durable service is installed.
External providers are trusted host capabilities; no artifact can select them.
"""

from __future__ import annotations

import hashlib
import math
import time
from contextvars import ContextVar

from .crypto import digest, integer, now_seconds
from .errors import ProtectedHandle, check, sanitized
from .provider_contracts import (
    AuthorizationState,
    EvidenceBatch,
    EvidenceRequest,
    ObservationBinding,
    ObserverPolicy,
    ProviderAuditEvent,
    ProviderPrincipal,
)

OBSERVER_FIELDS = frozenset(
    (
        "observer_id",
        "approval_policy_version",
        "approval_authority",
        "observed_at",
        "head_repository_owner_id",
        "artifact_contract",
        "uploaded_content_sha256",
        "api_metadata_sha256",
        "producer_status",
        "producer_conclusion",
    )
)

_OPERATION_DEADLINE = ContextVar("observer_operation_deadline", default=None)


def monotonic_seconds(clock):
    value = clock()
    check(type(value) in (int, float) and math.isfinite(value), "PROVIDER_TIMEOUT")
    return value


def provider_deadline(monotonic, seconds):
    deadline = monotonic_seconds(monotonic) + seconds
    operation = _OPERATION_DEADLINE.get()
    return min(deadline, operation) if operation is not None else deadline


@sanitized
def bounded_call(operation, *, principal, monotonic, deadline, **kwargs):
    check(monotonic_seconds(monotonic) < deadline, "PROVIDER_TIMEOUT")
    code, result = None, None
    try:
        result = operation(principal=principal, deadline=deadline, **kwargs)
    except TimeoutError:
        code = "PROVIDER_TIMEOUT"
    except Exception:
        code = "PROVIDER_UNAVAILABLE"
    check(code is None, code or "PROVIDER_UNAVAILABLE")
    check(monotonic_seconds(monotonic) < deadline, "PROVIDER_TIMEOUT")
    return result


class ObserverContract(ProtectedHandle):
    @sanitized
    def __init__(
        self,
        *,
        policy: ObserverPolicy,
        states=None,
        principal=None,
        clock,
        monotonic=time.monotonic,
    ):
        check(type(policy) is ObserverPolicy)
        policy.validate()
        check(type(principal) is ProviderPrincipal, "INVALID_SCOPE")
        principal.validate()
        check(principal.service == policy.custody.verifier_service, "INVALID_SCOPE")
        self.policy, self.__states, self.__principal = policy, states, principal
        self.__clock, self.__monotonic = clock, monotonic
        self.__epoch_floor = policy.minimum_epoch

    def compatible(self, provenance, identities):
        check(provenance.keys == self.policy.custody.observer_keys)
        check(identities.signatures.policy == self.policy.custody.oidc_keys)
        context = provenance.request.publication.context
        if context.head_repository_id == context.repository_id:
            check(self.policy.head_repository_owner_id == provenance.identity.repository_owner_id)

    def _state(self, kid, epoch=None):
        check(self.__states is not None, "PROVIDER_UNAVAILABLE")
        state = bounded_call(
            self.__states.current,
            observer_id=self.policy.custody.observer_id,
            principal=self.__principal,
            monotonic=self.__monotonic,
            deadline=provider_deadline(self.__monotonic, self.policy.provider_seconds),
        )
        check(type(state) is AuthorizationState, "INVALID_PROVIDER_EVIDENCE")
        valid = False
        try:
            state.validate()
            valid = True
        except Exception:
            pass
        check(valid, "INVALID_PROVIDER_EVIDENCE")
        now = now_seconds(self.__clock)
        check(
            now - self.policy.max_state_age <= state.observed_at <= now < state.expires_at,
            "PROVIDER_UNAVAILABLE",
        )
        check(
            state.observer_id == self.policy.custody.observer_id
            and state.policy_version == self.policy.custody.policy_version
            and state.approval_authority == self.policy.custody.approval_authority
            and state.enabled is True
            and state.epoch >= self.__epoch_floor
            and (epoch is None or state.epoch == epoch)
            and kid in state.active_key_ids,
            "POLICY_REVOKED",
        )
        check(
            set(state.active_key_ids)
            <= {pin.kid for pin in self.policy.custody.observer_keys.pins},
            "INVALID_PROVIDER_EVIDENCE",
        )
        self.__epoch_floor = state.epoch
        return state

    @sanitized
    def bind(self, claims, kid):
        """Called only after JWT signature verification; returned data grants no authority."""
        policy, now = self.policy, now_seconds(self.__clock)
        check(
            type(claims["schema_version"]) is int and claims["schema_version"] == 2,
            "INVALID_PROVIDER_EVIDENCE",
        )
        check(
            claims["observer_id"] == policy.custody.observer_id
            and type(claims["observer_id"]) is str
            and claims["approval_policy_version"] == policy.custody.policy_version
            and type(claims["approval_policy_version"]) is str
            and claims["approval_authority"] == policy.custody.approval_authority
            and type(claims["approval_authority"]) is str
            and claims["artifact_contract"] == policy.artifact_contract
            and type(claims["artifact_contract"]) is str
            and type(claims["artifact_name"]) is str
            and claims["artifact_name"] == policy.artifact_name,
            "PROVENANCE_MISMATCH",
        )
        check(
            integer(claims["observed_at"])
            and now - policy.max_observation_age <= claims["observed_at"] <= claims["iat"]
            and claims["observed_at"] <= now
            and 0 < claims["exp"] - claims["iat"] <= policy.max_evidence_seconds,
            "TOKEN_LIFETIME",
        )
        check(
            integer(claims["head_repository_owner_id"])
            and claims["head_repository_owner_id"] == policy.head_repository_owner_id
            and integer(claims["job_id"])
            and claims["job_id"] == policy.job_id
            and type(claims["job_name"]) is str
            and claims["job_name"] == policy.job_name,
            "PROVENANCE_MISMATCH",
        )
        for name in ("uploaded_content_sha256", "api_metadata_sha256"):
            check(claims[name] is None or digest(claims[name]), "INVALID_PROVIDER_EVIDENCE")
        check(
            type(claims["producer_status"]) is str
            and claims["producer_status"] == "completed"
            and type(claims["producer_conclusion"]) is str
            and claims["producer_conclusion"] in ("success", "failure"),
            "UNVERIFIED_PROVENANCE",
        )
        # Current acquisition explicitly requires metadata/download digest equality.
        # Do not invent a translation for unverified GitHub wrapping semantics.
        check(
            claims["api_metadata_sha256"] is None
            or claims["api_metadata_sha256"] == claims["archive_sha256"],
            "PROVENANCE_MISMATCH",
        )
        state = self._state(kid)
        expires = min(
            claims["exp"], claims["observed_at"] + policy.max_observation_age, state.expires_at
        )
        check(expires > now, "TOKEN_LIFETIME")
        return ObservationBinding(
            claims["observer_id"],
            claims["approval_policy_version"],
            claims["approval_authority"],
            claims["observed_at"],
            claims["head_repository_owner_id"],
            claims["artifact_contract"],
            claims["uploaded_content_sha256"],
            claims["api_metadata_sha256"],
            claims["producer_status"],
            claims["producer_conclusion"],
            state.epoch,
            expires,
        )

    @sanitized
    def revalidate(self, binding, kid):
        check(type(binding) is ObservationBinding, "UNVERIFIED_PROVENANCE")
        check(
            binding.observer_id == self.policy.custody.observer_id
            and binding.policy_version == self.policy.custody.policy_version,
            "POLICY_REVOKED",
        )
        check(
            binding.approval_authority == self.policy.custody.approval_authority,
            "POLICY_REVOKED",
        )
        check(now_seconds(self.__clock) < binding.expires_at, "TOKEN_LIFETIME")
        self._state(kid, binding.authorization_epoch)
        return binding


class TrustedObserverApproval(ProtectedHandle):
    @sanitized
    def __init__(
        self,
        *,
        approvals,
        evidence_provider=None,
        audit=None,
        principal,
        clock,
        monotonic=time.monotonic,
    ):
        from .approval import TrustedApprovalVerifier

        check(type(approvals) is TrustedApprovalVerifier)
        contract = approvals.provenance.observer_contract
        check(type(contract) is ObserverContract, "INVALID_POLICY")
        check(type(principal) is ProviderPrincipal, "INVALID_SCOPE")
        principal.validate()
        check(principal.service == contract.policy.custody.verifier_service, "INVALID_SCOPE")
        self.__approvals, self.__evidence, self.__audit = approvals, evidence_provider, audit
        self.__principal, self.__clock, self.__monotonic = principal, clock, monotonic
        self.__policy = contract.policy

    @sanitized
    def approve(self, identity):
        check(self.__evidence is not None and self.__audit is not None, "PROVIDER_UNAVAILABLE")
        deadline = provider_deadline(self.__monotonic, self.__policy.operation_seconds)
        token = _OPERATION_DEADLINE.set(deadline)
        try:
            return self._approve(identity, deadline)
        finally:
            _OPERATION_DEADLINE.reset(token)

    def _approve(self, identity, deadline):
        producer = self.__approvals.identities.revalidate(identity)
        query = EvidenceRequest(
            self.__approvals.provenance.policy.request,
            self.__policy.custody.observer_id,
            self.__policy.custody.policy_version,
            producer.token_sha256,
        )
        query.validate()
        batch = bounded_call(
            self.__evidence.evidence,
            request=query,
            principal=self.__principal,
            monotonic=self.__monotonic,
            deadline=min(
                deadline, monotonic_seconds(self.__monotonic) + self.__policy.provider_seconds
            ),
        )
        check(type(batch) is EvidenceBatch, "INVALID_PROVIDER_EVIDENCE")
        batch.validate()  # exactly one statement; no first/last-wins ambiguity
        verified = self.__approvals.provenance.verify(batch.statements[0], identity)
        self.__approvals.provenance.revalidate(verified, identity)
        context = query.artifact.publication.context
        event = ProviderAuditEvent(
            query.observer_id,
            query.policy_version,
            query.artifact.request_id,
            context.repository_id,
            context.pull_request,
            now_seconds(self.__clock),
            hashlib.sha256(batch.statements[0]._authorization_value().encode("ascii")).hexdigest(),
            "evidence_verified",
        )
        event.validate()
        acknowledged = bounded_call(
            self.__audit.append,
            event=event,
            principal=self.__principal,
            monotonic=self.__monotonic,
            deadline=min(
                deadline, monotonic_seconds(self.__monotonic) + self.__policy.provider_seconds
            ),
        )
        check(type(acknowledged) is bool and acknowledged is True, "AUDIT_UNAVAILABLE")
        check(monotonic_seconds(self.__monotonic) < deadline, "PROVIDER_TIMEOUT")
        # Existing approval independently rechecks context, state, identity and replay.
        grant = self.__approvals.verify(identity, verified)
        check(monotonic_seconds(self.__monotonic) < deadline, "PROVIDER_TIMEOUT")
        return grant
