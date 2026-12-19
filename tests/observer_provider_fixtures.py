"""External provider fakes only; real synthetic RSA, no deployment/custody claims."""

from __future__ import annotations

import hashlib

from helm_valuetrace.github_pr.artifact_acquisition import ArtifactAcquirer, DownloadPolicy
from helm_valuetrace.github_pr.artifact_acquisition.models import (
    READ_PERMISSIONS,
    ArtifactRequest,
    ReadCredentialBinding,
    ReadOnlyArtifactCredentials,
)
from helm_valuetrace.github_pr.issuer_models import AppIdentity, IssuerIdentity
from helm_valuetrace.github_pr.producer_identity import (
    AuthorizationState,
    CustodyPolicy,
    EvidenceBatch,
    ObserverContract,
    ObserverPolicy,
    ProviderPrincipal,
    SignedProvenanceVerifier,
    TrustedApprovalVerifier,
    TrustedObserverApproval,
)
from helm_valuetrace.github_pr.rest_models import RESTPolicy
from tests.artifact_fixtures import READ_TOKEN, ArtifactHTTP, FakeStreamingHTTP
from tests.identity_fixtures import SyntheticTrust, key_configuration, signed_token, spki
from tests.rest_fixtures import Clock
from tests.test_github_pr import BOT

APPROVAL_AUTHORITY = "urn:valuetrace:simulated-approval-custody"


class SyntheticStates:
    def __init__(self, snapshot):
        self.snapshot, self.calls, self.error, self.before = snapshot, [], None, None

    def current(self, observer_id, *, principal, deadline):
        self.calls.append((observer_id, principal, deadline))
        assert principal.service == "simulated-verifier" and principal.role == "trusted-verifier"
        if self.before:
            self.before()
        if self.error:
            raise self.error
        return self.snapshot


class SyntheticEvidenceProvider:
    def __init__(self, trust):
        self.trust, self.calls, self.error, self.before, self.response = trust, [], None, None, None
        self.private, self.kid = trust.keys[1], "observer-synthetic"

    def evidence(self, request, *, principal, deadline):
        self.calls.append((request, principal, deadline))
        assert principal.service == "simulated-verifier" and principal.role == "trusted-verifier"
        assert request.artifact == self.trust.request
        if self.before:
            self.before()
        if self.error:
            raise self.error
        return self.response if self.response is not None else EvidenceBatch((self.statement(),))

    def statement(self):
        return signed_token(
            self.private, self.trust.evidence_claims, kid=self.kid, typ="valuetrace-provenance+jwt"
        )


class SyntheticAudit:
    def __init__(self):
        self.events, self.result, self.error, self.before = [], True, None, None

    def append(self, event, *, principal, deadline):
        assert principal.service == "simulated-verifier" and principal.role == "trusted-verifier"
        event.validate()
        if self.before:
            self.before()
        if self.error:
            raise self.error
        self.events.append(event)
        return self.result


class ObserverFoundation(SyntheticTrust):
    def __init__(self, directory, keys, *, request=None, clock=None):
        super().__init__(directory, keys, request=request, clock=clock)
        now = int(self.clock.wall())
        approval_keys, _provider, _key = key_configuration(
            keys[3], APPROVAL_AUTHORITY, "approval-synthetic", now
        )
        self.custody = CustodyPolicy(
            "simulated-observer",
            APPROVAL_AUTHORITY,
            "policy-v2",
            "simulated-verifier",
            self.oidc_key_policy,
            self.observer_key_policy,
            approval_keys,
            (hashlib.sha256(spki(keys[2])).hexdigest(),),
        )
        self.observer_policy = ObserverPolicy(self.custody, 61, "isolated-analysis", 101)
        self.principal = ProviderPrincipal("simulated-verifier")
        self.states = SyntheticStates(
            AuthorizationState(
                self.custody.observer_id,
                self.custody.policy_version,
                APPROVAL_AUTHORITY,
                1,
                ("observer-synthetic",),
                now,
                now + 60,
            )
        )
        self.contract = ObserverContract(
            policy=self.observer_policy,
            states=self.states,
            principal=self.principal,
            clock=self.clock.wall,
            monotonic=self.clock.monotonic,
        )
        self.provenance = SignedProvenanceVerifier(
            policy=self.provenance_policy,
            identities=self.identities,
            signatures=self.observer_signatures,
            replay=self.store,
            clock=self.clock.wall,
            observer_contract=self.contract,
        )
        self.approvals = TrustedApprovalVerifier(
            identities=self.identities,
            provenance=self.provenance,
            contexts=self.contexts,
            replay=self.store,
            clock=self.clock.wall,
        )
        self.evidence_claims.update(
            schema_version=2,
            observer_id=self.custody.observer_id,
            approval_policy_version=self.custody.policy_version,
            approval_authority=APPROVAL_AUTHORITY,
            observed_at=now,
            head_repository_owner_id=101,
            artifact_contract="canonical-local-zip-v1",
            uploaded_content_sha256=None,
            api_metadata_sha256=None,
            producer_status="completed",
            producer_conclusion="success",
        )
        self.evidence_provider, self.audit = SyntheticEvidenceProvider(self), SyntheticAudit()
        self.service = TrustedObserverApproval(
            approvals=self.approvals,
            evidence_provider=self.evidence_provider,
            audit=self.audit,
            principal=self.principal,
            clock=self.clock.wall,
            monotonic=self.clock.monotonic,
        )

    def approve(self):
        identity = self.identities.verify(self.token)
        grant = self.service.approve(identity)
        return identity, grant, self.approvals.producer_provider(grant)


def acquisition(context, transfer, clock=None):
    """External read-only credential fixture; no mocked signing or mint invocation."""
    clock = clock or Clock()
    request = ArtifactRequest(
        "1" * 32,
        AppIdentity(BOT.app_id, "valuetrace", BOT),
        41,
        RESTPolicy(context, BOT, 51, ".github/workflows/analysis.yml", "c" * 40),
    )
    binding = ReadCredentialBinding(
        request,
        IssuerIdentity("simulated-downloader", BOT.app_id, "external-read-fixture"),
        READ_PERMISSIONS,
        int(clock.wall()) + 3600,
        int(clock.wall()) + 300,
        hashlib.sha256(READ_TOKEN.encode()).hexdigest(),
    )
    credentials = ReadOnlyArtifactCredentials(READ_TOKEN, binding)
    api, stream = (
        ArtifactHTTP(context, clock, transfer.archive),
        FakeStreamingHTTP(transfer.archive),
    )
    acquirer = ArtifactAcquirer(
        metadata_transport=api,
        streaming_transport=stream,
        producers=None,
        download_policy=DownloadPolicy(("https://artifact-storage.fixture.test",)),
        clock=clock.wall,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    return request, credentials, acquirer, api, stream, clock


def replace_download(data, archive):
    from tests.artifact_fixtures import SIGNED_URL, FakeStream

    request, _credentials, _acquirer, api, stream, _clock = data
    api.documents[api.root + f"/actions/artifacts/{request.publication.artifact_id}"].update(
        size_in_bytes=len(archive),
        digest="sha256:" + hashlib.sha256(archive).hexdigest(),
    )
    stream.responses = [
        FakeStream(status=302, headers=(("Location", SIGNED_URL),)),
        FakeStream(archive, headers=(("Content-Length", str(len(archive))),)),
    ]
