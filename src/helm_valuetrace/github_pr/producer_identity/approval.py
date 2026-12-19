"""Trusted approval foundation; no network service, credentials or publishing switch.

The host supplies independently verified identity, provenance and current context.
Existing acquisition/issuer/REST approval checks are reused, not bypassed.
"""

from __future__ import annotations

import contextlib
from typing import Protocol

from helm_valuetrace.github_pr.artifact_acquisition.models import (
    ArtifactRequest,
    ProducerApproval,
    VerifiedArtifact,
)
from helm_valuetrace.github_pr.issuer_models import (
    CredentialApproval,
    CredentialRequest,
    IssuerIdentity,
)
from helm_valuetrace.github_pr.models import PRContext

from .crypto import now_seconds
from .errors import ProtectedHandle, check, sanitized
from .models import CredentialScopePolicy
from .oidc import GitHubOIDCVerifier, VerifiedProducerIdentity, replay_active, replay_consume
from .provenance import SignedProvenanceVerifier, VerifiedArtifactEvidence


class TrustedApprovalVerification(Protocol):
    def verify(
        self, identity: VerifiedProducerIdentity, evidence: VerifiedArtifactEvidence
    ) -> ApprovedProducer:
        """Only verified capabilities and independent context may establish a bounded grant."""
        ...


class ApprovedProducer(ProtectedHandle):
    """Narrow, process-local grant. Serialization never preserves its authority."""


class TrustedApprovalVerifier:
    @sanitized
    def __init__(
        self,
        *,
        identities: GitHubOIDCVerifier,
        provenance: SignedProvenanceVerifier,
        contexts=None,
        replay=None,
        clock,
    ):
        check(
            type(identities) is GitHubOIDCVerifier and type(provenance) is SignedProvenanceVerifier
        )
        check(provenance.identities is identities)
        self.identities, self.provenance, self.contexts = identities, provenance, contexts
        self.replay, self.clock = replay, clock
        self.__grant = None
        self.__state = None

    def __repr__(self):
        return "<trusted bounded producer-approval verifier>"

    def _context(self):
        expected = self.provenance.policy.request.publication.context
        current = None
        with contextlib.suppress(Exception):
            current = self.contexts.current_context(expected)
        check(type(current) is PRContext, "STALE_CONTEXT")
        current.validate()
        check(current == expected, "STALE_CONTEXT")

    @sanitized
    def verify(self, identity, evidence) -> ApprovedProducer:
        producer = self.identities.revalidate(identity)
        verified = self.provenance.revalidate(evidence, identity)
        self._context()
        now = now_seconds(self.clock)
        check(self.__grant is None, "REPLAY")
        expires = min(
            producer.exp,
            verified.exp,
            producer.iat + self.identities.policy.freshness.max_age_seconds,
            verified.iat + self.provenance.policy.freshness.max_age_seconds,
            now + self.provenance.policy.freshness.approval_seconds,
        )
        check(expires > now, "TOKEN_LIFETIME")
        namespace = "approval:" + self.provenance.policy.keys.issuer
        # Keep consumed attestation IDs through the full original evidence lifetime.
        replay_consume(
            self.replay, namespace, verified.attestation_id, verified.reservation_expires, now
        )
        receipt = ProducerApproval(
            self.provenance.policy.request, verified.analysis, now, expires, verified.attestation_id
        )
        receipt.validate(receipt.request, now)
        grant = ApprovedProducer()
        self.__grant, self.__state = grant, (identity, evidence, receipt, namespace)
        return grant

    @sanitized
    def producer_provider(self, grant):
        check(type(grant) is ApprovedProducer and grant is self.__grant, "APPROVAL_REQUIRED")
        return _ProducerProvider(self, grant)

    @sanitized
    def _receipt(self, grant, request):
        check(grant is self.__grant and self.__state is not None, "APPROVAL_REQUIRED")
        identity, evidence, receipt, namespace = self.__state
        check(type(request) is ArtifactRequest and request == receipt.request, "INVALID_SCOPE")
        request.validate()
        self.identities.revalidate(identity)
        verified = self.provenance.revalidate(evidence, identity)
        self._context()
        now = now_seconds(self.clock)
        receipt.validate(request, now)
        replay_active(
            self.replay, namespace, receipt.attestation_id, verified.reservation_expires, now
        )
        return receipt

    @sanitized
    def credential_provider(
        self, grant, *, artifact: VerifiedArtifact, scope: CredentialScopePolicy
    ):
        check(
            type(scope) is CredentialScopePolicy and type(artifact) is VerifiedArtifact,
            "INVALID_SCOPE",
        )
        receipt = self._receipt(grant, artifact.request)
        scope.validate(receipt.request)
        check(artifact.producer == receipt, "PROVENANCE_MISMATCH")
        provider = artifact.approval_provider(
            producer_provider=self.producer_provider(grant), clock=self.clock
        )
        provider.verified_analysis(
            scope.request.publication.context, scope.request.publication.artifact_id
        )
        return _CredentialProvider(self, grant, artifact, provider, scope)


class _ProducerProvider(ProtectedHandle):
    def __init__(self, verifier, grant):
        self.__verifier, self.__grant = verifier, grant

    @sanitized
    def approve_producer(self, request):
        return self.__verifier._receipt(self.__grant, request)


class _CredentialProvider(ProtectedHandle):
    def __init__(self, verifier, grant, artifact, provider, scope):
        self.__verifier, self.__grant = verifier, grant
        self.__artifact, self.__provider, self.__scope = artifact, provider, scope

    @sanitized
    def authorize(self, request: CredentialRequest, issuer: IssuerIdentity):
        check(
            type(request) is CredentialRequest and type(issuer) is IssuerIdentity, "INVALID_SCOPE"
        )
        request.validate()
        issuer.validate()
        check(request == self.__scope.request and issuer == self.__scope.issuer, "INVALID_SCOPE")
        receipt = self.__verifier._receipt(self.__grant, self.__artifact.request)
        analysis = self.__provider.verified_analysis(
            request.publication.context, request.publication.artifact_id
        )
        check(analysis == receipt.analysis, "PROVENANCE_MISMATCH")
        return CredentialApproval(
            request, issuer, analysis, receipt.verified_at, receipt.expires_at, True
        )
