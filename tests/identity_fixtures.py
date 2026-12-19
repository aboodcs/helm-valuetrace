"""SIMULATED TRUST ONLY: disposable real RSA keys, fictional GitHub identity/observer.

The independent observer's claims are supplied by this trusted fixture, never
inferred from report metadata. This proves verifier behavior, not GitHub auth,
runner isolation, observer integrity, real App signing or real transport.
"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import asdict

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from helm_valuetrace.github_pr.artifact_acquisition.models import ArtifactRequest
from helm_valuetrace.github_pr.issuer_models import AppIdentity
from helm_valuetrace.github_pr.models import PRContext
from helm_valuetrace.github_pr.producer_identity import (
    GITHUB_ISSUER,
    GitHubOIDCVerifier,
    JWTSignatureVerifier,
    KeyPin,
    PinnedKeyProvider,
    ProvenancePolicy,
    SignedProvenanceVerifier,
    SQLiteReplayStore,
    TrustedApprovalVerifier,
    TrustedKeyPolicy,
    TrustedSigningKey,
    WorkflowIdentityPolicy,
)
from helm_valuetrace.github_pr.producer_identity.models import ISOLATION_CONTROLS
from helm_valuetrace.github_pr.rest_models import RESTPolicy
from helm_valuetrace.github_pr.secrets import Secret
from tests.rest_fixtures import Clock
from tests.test_github_pr import BOT

OBSERVER_ISSUER = "urn:valuetrace:simulated-independent-observer"
AUDIENCE = "valuetrace-producer-verifier"
ATTESTATION_AUDIENCE = "valuetrace-approval-verifier"
JTI_CANARY = "OIDC_JTI_CANARY_876cfd"
ATTESTATION_CANARY = "ATTESTATION_JTI_CANARY_d9e762"


def generate_keys():
    return tuple(rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(3))


def spki(private):
    return private.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )


def key_configuration(private, issuer, kid, now):
    der = spki(private)
    pin = KeyPin(kid, hashlib.sha256(der).hexdigest(), now - 60, now + 3600)
    key = TrustedSigningKey(issuer, kid, der, now, now + 300)
    return TrustedKeyPolicy(issuer, (pin,)), PinnedKeyProvider((key,)), key


def segment(value):
    raw = value if type(value) is bytes else json.dumps(value, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def signed_token(private, claims, *, kid="github-synthetic", typ="JWT", header=None):
    message = segment(header or {"alg": "RS256", "kid": kid, "typ": typ}) + "." + segment(claims)
    signature = private.sign(message.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    return Secret(message + "." + segment(signature))


class SyntheticCurrentContext:
    def __init__(self, context):
        self.context, self.calls = context, 0

    def current_context(self, expected):
        self.calls += 1
        return self.context


class SyntheticTrust:
    def __init__(self, private_dir, keys, *, request=None, clock=None):
        self.clock, self.keys = clock or Clock(), keys
        now = int(self.clock.wall())
        context = PRContext(1, "approved-owner", "app", 7, "a" * 40, "b" * 40, 1, 22, 33, 1)
        self.request = request or ArtifactRequest(
            "1" * 32,
            AppIdentity(BOT.app_id, "valuetrace", BOT),
            41,
            RESTPolicy(context, BOT, 51, ".github/workflows/analysis.yml", "c" * 40),
        )
        context = self.request.publication.context
        private_dir.mkdir(mode=0o700)
        self.store = SQLiteReplayStore(private_dir / "replay.sqlite3")
        self.identity_policy = WorkflowIdentityPolicy(
            context,
            101,
            AUDIENCE,
            f"repo:{context.owner}/{context.repository}:pull_request",
            f"{context.owner}/{context.repository}/.github/workflows/analysis.yml@refs/heads/main",
            self.request.publication.workflow_revision,
        )
        self.oidc_key_policy, self.oidc_keys, self.oidc_key = key_configuration(
            keys[0], GITHUB_ISSUER, "github-synthetic", now
        )
        self.observer_key_policy, self.observer_keys, self.observer_key = key_configuration(
            keys[1], OBSERVER_ISSUER, "observer-synthetic", now
        )
        self.oidc_signatures = JWTSignatureVerifier(
            policy=self.oidc_key_policy, keys=self.oidc_keys, clock=self.clock.wall
        )
        self.identities = GitHubOIDCVerifier(
            policy=self.identity_policy,
            signatures=self.oidc_signatures,
            replay=self.store,
            clock=self.clock.wall,
        )
        self.provenance_policy = ProvenancePolicy(
            self.request,
            self.identity_policy,
            self.observer_key_policy,
            ATTESTATION_AUDIENCE,
            "simulated-isolated-runner-17",
            "self-hosted",
        )
        self.observer_signatures = JWTSignatureVerifier(
            policy=self.observer_key_policy, keys=self.observer_keys, clock=self.clock.wall
        )
        self.provenance = SignedProvenanceVerifier(
            policy=self.provenance_policy,
            identities=self.identities,
            signatures=self.observer_signatures,
            replay=self.store,
            clock=self.clock.wall,
        )
        self.contexts = SyntheticCurrentContext(context)
        self.approvals = TrustedApprovalVerifier(
            identities=self.identities,
            provenance=self.provenance,
            contexts=self.contexts,
            replay=self.store,
            clock=self.clock.wall,
        )
        self.claims = {
            "iss": GITHUB_ISSUER,
            "aud": AUDIENCE,
            "sub": self.identity_policy.subject,
            "iat": now,
            "nbf": now,
            "exp": now + 300,
            "jti": JTI_CANARY,
            "repository": f"{context.owner}/{context.repository}",
            "repository_id": str(context.repository_id),
            "repository_owner_id": "101",
            "run_id": str(context.run_id),
            "run_attempt": str(context.run_attempt),
            "workflow_ref": self.identity_policy.workflow_ref,
            "workflow_sha": self.identity_policy.workflow_sha,
            "event_name": "pull_request",
            "sha": context.head_sha,
            "runner_environment": "self-hosted",
        }
        self.token = signed_token(keys[0], self.claims)
        self.evidence_claims = {
            "iss": OBSERVER_ISSUER,
            "aud": ATTESTATION_AUDIENCE,
            "iat": now,
            "nbf": now,
            "exp": now + 300,
            "jti": ATTESTATION_CANARY,
            "schema_version": 1,
            "producer_token_sha256": hashlib.sha256(
                self.token._authorization_value().encode()
            ).hexdigest(),
            "context": asdict(context),
            "repository_owner_id": 101,
            "workflow_ref": self.identity_policy.workflow_ref,
            "workflow_sha": self.identity_policy.workflow_sha,
            "job_workflow_ref": None,
            "job_workflow_sha": None,
            "job_id": 61,
            "job_name": "isolated-analysis",
            "trigger_sha": context.head_sha,
            "artifact_id": 51,
            "artifact_name": "valuetrace-report",
            "archive_sha256": "d" * 64,
            "report_sha256": "e" * 64,
            "report_complete": True,
            "runner_id": self.provenance_policy.runner_id,
            "runner_environment": "self-hosted",
            "isolation_profile": "bubblewrap-v1",
            "isolation_controls": dict.fromkeys(ISOLATION_CONTROLS, True),
        }

    def attestation(self, claims=None, private=None):
        return signed_token(
            private or self.keys[1],
            claims or self.evidence_claims,
            kid="observer-synthetic",
            typ="valuetrace-provenance+jwt",
        )

    def verify(self):
        identity = self.identities.verify(self.token)
        evidence = self.provenance.verify(self.attestation(), identity)
        grant = self.approvals.verify(identity, evidence)
        return identity, evidence, grant, self.approvals.producer_provider(grant)
