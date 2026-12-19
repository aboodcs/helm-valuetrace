"""Synthetic signing/issuance contracts, not RSA or authenticated production evidence."""

from __future__ import annotations

import base64
import hashlib
import json
from urllib.parse import urlsplit

from helm_valuetrace.github_pr.artifact import decode_artifact
from helm_valuetrace.github_pr.issuer import GitHubAppCredentialIssuer
from helm_valuetrace.github_pr.issuer_models import (
    AppIdentity,
    CredentialApproval,
    CredentialRequest,
    IssuerIdentity,
)
from helm_valuetrace.github_pr.rest_models import RESTPolicy
from tests.rest_fixtures import ApprovalService, Clock, MockGitHub, reply, timestamp
from tests.test_github_pr import BOT

ISSUED_TOKEN = "opaque-CREDENTIAL_CANARY_954e59"
SIGNING_CANARY = b"SYNTHETIC_SIGNER_CANARY_d97ab7"


class SyntheticSigner:
    """Mocks RS256 service behavior with deterministic hashes; NOT an RSA implementation."""

    algorithm = "RS256"

    def __init__(self, identity, api):
        self.identity, self.api, self.messages = identity, api, []

    def sign(self, message):
        self.messages.append(message)
        signature = hashlib.sha256(SIGNING_CANARY + message).digest()
        self.api.expected_app_jwt = (
            message.decode() + "." + base64.urlsafe_b64encode(signature).rstrip(b"=").decode()
        )
        return signature

    def verify(self, message, signature):
        return signature == hashlib.sha256(SIGNING_CANARY + message).digest()


class SyntheticSigners:
    def __init__(self, signer):
        self.signer, self.calls = signer, 0

    def obtain(self, identity):
        self.calls += 1
        assert identity == self.signer.identity
        return self.signer


class SyntheticCredentialApproval:
    def __init__(self, request, identity, artifact, clock):
        context, report, profile, _exit = decode_artifact(artifact)
        assert context == request.publication.context and profile == "bubblewrap-v1"
        self.analysis = ApprovalService(context, artifact)
        self.receipt = CredentialApproval(
            request,
            identity,
            self.analysis.approval,
            int(clock.wall()),
            int(clock.wall()) + 300,
            json.loads(report)["comparison_complete"],
        )
        self.calls = 0

    def authorize(self, request, issuer):
        self.calls += 1
        return self.receipt

    def verified_analysis(self, context, artifact_id):
        return self.receipt.analysis


class IssuanceHTTP(MockGitHub):
    def __init__(self, context, clock):
        super().__init__(context, clock)
        self.expected_token = ISSUED_TOKEN
        self.issuance_response = {
            "token": ISSUED_TOKEN,
            "expires_at": timestamp(clock.wall() + 3600),
            "permissions": {"actions": "read", "contents": "read", "pull_requests": "write"},
            "repositories": [self.documents[self.root]],
        }

    def send(self, request):
        route = urlsplit(request.url).path
        if request.method == "POST" and route == "/app/installations/41/access_tokens":
            self.calls.append(request)
            assert dict(request.headers)["Authorization"] == "Bearer " + self.expected_app_jwt
            assert json.loads(request.body) == {
                "repository_ids": [self.context.repository_id],
                "permissions": {"actions": "read", "contents": "read", "pull_requests": "write"},
            }
            faults = self.faults.get((request.method, route), [])
            if faults:
                response = faults.pop(0)
                if isinstance(response, Exception):
                    raise response
                return response
            override = self.overrides.get((request.method, route))
            if override is not None:
                return override(request) if callable(override) else override
            return reply(self.issuance_response, 201)
        return super().send(request)


def build_issuer(context, artifact, *, clock=None):
    clock = clock or Clock()
    api = IssuanceHTTP(context, clock)
    identity = IssuerIdentity("approved-issuer", BOT.app_id, "synthetic-key")
    request = CredentialRequest(
        "1" * 32,
        AppIdentity(BOT.app_id, "valuetrace", BOT),
        41,
        RESTPolicy(context, BOT, 51, ".github/workflows/analysis.yml", "c" * 40),
        (context.repository_id,),
    )
    signer = SyntheticSigner(identity, api)
    signers = SyntheticSigners(signer)
    approval = SyntheticCredentialApproval(request, identity, artifact, clock)
    issuer = GitHubAppCredentialIssuer(
        identity=identity,
        signers=signers,
        approvals=approval,
        transport=api,
        clock=clock.wall,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    return issuer, request, api, signers, approval, clock
