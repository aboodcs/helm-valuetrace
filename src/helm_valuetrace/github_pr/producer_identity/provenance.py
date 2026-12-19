"""Independent signed evidence profile, not GitHub's artifact-attestation format.

An approved external observer must establish the job/artifact/runner/completion
bindings BEFORE signing. Possession of the producer OIDC token or report JSON
alone cannot implement that observer. No observer/signer/service is supplied here.
"""

from __future__ import annotations

from dataclasses import dataclass
from weakref import WeakKeyDictionary

from helm_valuetrace.github_pr.models import PRContext
from helm_valuetrace.github_pr.rest import validate_approval
from helm_valuetrace.github_pr.rest_models import AnalysisApproval

from .crypto import JWTSignatureVerifier, digest, integer, now_seconds, text_value
from .errors import ProtectedHandle, check, sanitized
from .models import ISOLATION_CONTROLS, ProvenancePolicy
from .oidc import GitHubOIDCVerifier, lifetime, replay_active, replay_consume, reservation
from .provider_contracts import ObservationBinding
from .providers import OBSERVER_FIELDS, ObserverContract


class VerifiedArtifactEvidence(ProtectedHandle):
    """A signature authenticates an observer's statement, not the observer's truthfulness."""


@dataclass(frozen=True, repr=False)
class _Evidence:
    identity: object
    analysis: AnalysisApproval
    attestation_id: str
    key_id: str
    iat: int
    exp: int
    reservation_expires: int
    replay_namespace: str
    jti_sha256: str
    observation: ObservationBinding | None = None


class SignedProvenanceVerifier:
    @sanitized
    def __init__(
        self,
        *,
        policy: ProvenancePolicy,
        identities: GitHubOIDCVerifier,
        signatures: JWTSignatureVerifier,
        replay,
        clock,
        observer_contract: ObserverContract | None = None,
    ):
        check(type(policy) is ProvenancePolicy and type(identities) is GitHubOIDCVerifier)
        policy.validate()
        check(identities.policy == policy.identity)
        check(type(signatures) is JWTSignatureVerifier and signatures.policy == policy.keys)
        # Independent signer custody: neither issuer nor keys can be the OIDC producer's.
        check(
            not (
                {p.spki_sha256 for p in policy.keys.pins}
                & {p.spki_sha256 for p in identities.signatures.policy.pins}
            )
        )
        self.policy, self.identities, self.signatures = policy, identities, signatures
        self.replay, self.clock = replay, clock
        check(observer_contract is None or type(observer_contract) is ObserverContract)
        if observer_contract is not None:
            observer_contract.compatible(policy, identities)
        self.observer_contract = observer_contract
        self.__verified = WeakKeyDictionary()

    def __repr__(self):
        return "<independent signed artifact-provenance verifier>"

    @sanitized
    def verify(self, attestation, identity) -> VerifiedArtifactEvidence:
        producer = self.identities.revalidate(identity)
        claims, kid, _token_digest = self.signatures.verify(
            attestation, typ="valuetrace-provenance+jwt"
        )
        policy, now = self.policy, now_seconds(self.clock)
        lifetime(
            claims,
            issuer=policy.keys.issuer,
            audience=policy.audience,
            freshness=policy.freshness,
            now=now,
        )
        # This custom evidence profile is closed: no report/JSON authority extension.
        expected_fields = {
            "iss",
            "aud",
            "exp",
            "nbf",
            "iat",
            "jti",
            "schema_version",
            "producer_token_sha256",
            "context",
            "repository_owner_id",
            "workflow_ref",
            "workflow_sha",
            "job_workflow_ref",
            "job_workflow_sha",
            "job_id",
            "job_name",
            "trigger_sha",
            "artifact_id",
            "artifact_name",
            "archive_sha256",
            "report_sha256",
            "report_complete",
            "runner_id",
            "runner_environment",
            "isolation_profile",
            "isolation_controls",
        }
        if self.observer_contract is not None:
            expected_fields |= OBSERVER_FIELDS
        check(set(claims) == expected_fields, "UNVERIFIED_PROVENANCE")
        check(
            type(claims["schema_version"]) is int
            and claims["schema_version"] == (2 if self.observer_contract is not None else 1),
            "UNVERIFIED_PROVENANCE",
        )
        check(
            digest(claims["producer_token_sha256"])
            and claims["producer_token_sha256"] == producer.token_sha256,
            "PROVENANCE_MISMATCH",
        )
        context_data = claims["context"]
        check(
            type(context_data) is dict and set(context_data) == set(PRContext.__dataclass_fields__),
            "PROVENANCE_MISMATCH",
        )
        context = PRContext(**context_data)
        context.validate()
        check(context == policy.request.publication.context, "PROVENANCE_MISMATCH")
        for key, expected in (
            ("repository_owner_id", policy.identity.repository_owner_id),
            ("artifact_id", policy.request.publication.artifact_id),
        ):
            check(integer(claims[key]) and claims[key] == expected, "PROVENANCE_MISMATCH")
        for key, expected in (
            ("workflow_ref", policy.identity.workflow_ref),
            ("workflow_sha", policy.identity.workflow_sha),
            ("job_workflow_ref", policy.identity.job_workflow_ref),
            ("job_workflow_sha", policy.identity.job_workflow_sha),
            ("runner_id", policy.runner_id),
            ("runner_environment", policy.runner_environment),
            ("isolation_profile", policy.isolation_profile),
            ("trigger_sha", producer.trigger_sha),
        ):
            check(
                type(claims[key]) is type(expected) and claims[key] == expected,
                "PROVENANCE_MISMATCH",
            )
        check(
            producer.runner_environment is None
            or producer.runner_environment == policy.runner_environment,
            "PROVENANCE_MISMATCH",
        )
        check(claims["report_complete"] is True, "UNVERIFIED_PROVENANCE")
        controls = claims["isolation_controls"]
        check(
            type(controls) is dict
            and set(controls) == set(ISOLATION_CONTROLS)
            and all(value is True for value in controls.values()),
            "UNVERIFIED_PROVENANCE",
        )
        check(
            integer(claims["job_id"]) and text_value(claims["job_name"], 128), "PROVENANCE_MISMATCH"
        )
        check(
            digest(claims["archive_sha256"]) and digest(claims["report_sha256"]),
            "PROVENANCE_MISMATCH",
        )
        analysis = AnalysisApproval(
            context,
            claims["artifact_id"],
            claims["artifact_name"],
            claims["archive_sha256"],
            claims["report_sha256"],
            claims["job_id"],
            claims["job_name"],
            claims["trigger_sha"],
            claims["workflow_sha"],
            claims["isolation_profile"],
            **controls,
        )
        validate_approval(analysis, policy.request.publication)
        observation = None
        if self.observer_contract is not None:
            observation = self.observer_contract.bind(claims, kid)
        namespace, identifier = reservation("provenance:" + policy.keys.issuer, claims["jti"])
        expires = claims["exp"] + policy.freshness.clock_skew_seconds
        replay_consume(self.replay, namespace, identifier, expires, now)
        evidence = VerifiedArtifactEvidence()
        self.__verified[evidence] = _Evidence(
            identity,
            analysis,
            identifier,
            kid,
            claims["iat"],
            min(claims["exp"], observation.expires_at)
            if observation is not None
            else claims["exp"],
            expires,
            namespace,
            identifier,
            observation,
        )
        return evidence

    @sanitized
    def revalidate(self, evidence, identity):
        check(
            type(evidence) is VerifiedArtifactEvidence and evidence in self.__verified,
            "UNVERIFIED_PROVENANCE",
        )
        details = self.__verified[evidence]
        check(details.identity is identity, "PROVENANCE_MISMATCH")
        self.identities.revalidate(identity)
        now = now_seconds(self.clock)
        check(
            details.iat <= now < details.exp
            and now - details.iat <= self.policy.freshness.max_age_seconds,
            "TOKEN_LIFETIME",
        )
        self.signatures.trusted_key(details.key_id)
        if self.observer_contract is not None:
            self.observer_contract.revalidate(details.observation, details.key_id)
        replay_active(
            self.replay,
            details.replay_namespace,
            details.jti_sha256,
            details.reservation_expires,
            now,
        )
        return details
