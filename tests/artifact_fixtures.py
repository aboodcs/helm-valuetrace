"""Synthetic artifact/signing/provenance responses. No sockets or real attestation."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from dataclasses import replace
from urllib.parse import urlsplit

from helm_valuetrace.github_pr.artifact_acquisition import (
    ArtifactAcquirer,
    ArtifactReadCredentialIssuer,
    ArtifactRequest,
    DownloadPolicy,
    ProducerApproval,
    ReadAccessApproval,
    canonical_artifact,
)
from helm_valuetrace.github_pr.artifact_acquisition.models import READ_PERMISSIONS
from helm_valuetrace.github_pr.issuer_models import AppIdentity, IssuerIdentity
from helm_valuetrace.github_pr.rest_models import RESTPolicy
from tests.credential_fixtures import SyntheticSigner, SyntheticSigners
from tests.rest_fixtures import ApprovalService, Clock, MockGitHub, reply, timestamp
from tests.test_github_pr import BOT

READ_TOKEN = "READ_ONLY_TOKEN_CANARY_d4071f"
SIGNED_URL = "https://artifact-storage.fixture.test/archive.zip?sig=SIGNED_URL_CANARY_62a405"


def zip_payload(members, *, compression=zipfile.ZIP_DEFLATED):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=compression) as archive:
        for name, value in members:
            archive.writestr(
                zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0)), value, compress_type=compression
            )
    return output.getvalue()


class ReadGrantProvider:
    def __init__(self, request, identity, clock):
        self.grant = ReadAccessApproval(
            request, identity, int(clock.wall()), int(clock.wall()) + 300
        )

    def authorize_read(self, request, identity):
        return self.grant


class ProducerProvider:
    def __init__(self, request, artifact, archive, clock):
        analysis = ApprovalService(request.publication.context, artifact).approval
        self.receipt = ProducerApproval(
            request,
            replace(analysis, archive_sha256=hashlib.sha256(archive).hexdigest()),
            int(clock.wall()),
            int(clock.wall()) + 300,
            "synthetic-authenticated-receipt",
        )

    def approve_producer(self, request):
        return self.receipt


class ArtifactHTTP(MockGitHub):
    def __init__(self, context, clock, archive):
        super().__init__(context, clock)
        self.expected_token = READ_TOKEN
        self.token_response = {
            "token": READ_TOKEN,
            "expires_at": timestamp(clock.wall() + 3600),
            "permissions": dict(READ_PERMISSIONS),
            "repositories": [self.documents[self.root]],
        }
        artifact = self.documents[self.root + "/actions/artifacts/51"]
        artifact.update(
            size_in_bytes=len(archive), digest="sha256:" + hashlib.sha256(archive).hexdigest()
        )

    def send(self, request):
        route = urlsplit(request.url).path
        if request.method == "POST" and route == "/app/installations/41/access_tokens":
            self.calls.append(request)
            assert dict(request.headers)["Authorization"] == "Bearer " + self.expected_app_jwt
            assert json.loads(request.body) == {
                "repository_ids": [self.context.repository_id],
                "permissions": dict(READ_PERMISSIONS),
            }
            result = self.overrides.get(("POST", route))
            return (
                result(request) if callable(result) else result or reply(self.token_response, 201)
            )
        return super().send(request)


class FakeStream:
    def __init__(self, body=b"", *, status=200, headers=(), error=None, chunk_size=None):
        self.status, self.headers = status, headers
        self.body, self.position, self.closed, self.reads = body, 0, False, 0
        self.error, self.chunk_size = error, chunk_size

    def read(self, maximum, timeout):
        self.reads += 1
        assert maximum <= 64 * 1024 and 0 < timeout <= 30
        if self.error is not None:
            raise self.error
        size = self.chunk_size if self.chunk_size is not None else maximum
        block = self.body[self.position : self.position + size]
        self.position += len(block)
        return block

    def close(self):
        self.closed = True


class FakeStreamingHTTP:
    def __init__(self, archive):
        self.calls, self.streams = [], []
        self.responses = [
            FakeStream(status=302, headers=(("Location", SIGNED_URL),)),
            FakeStream(archive, headers=(("Content-Length", str(len(archive))),)),
        ]

    def open(self, request):
        self.calls.append(request)
        assert request.url.startswith("https://") and not request.follow_redirects
        if request.url.startswith("https://api.github.com/"):
            assert request.url.startswith("https://api.github.com/repos/")
            assert dict(request.headers)["Authorization"] == "Bearer " + READ_TOKEN
        else:
            assert "Authorization" not in dict(request.headers)
            assert "Cookie" not in dict(request.headers)
        stream = self.responses.pop(0)
        if isinstance(stream, Exception):
            raise stream
        self.streams.append(stream)
        return stream


def build_acquisition(context, artifact, markdown, *, clock=None):
    clock = clock or Clock()
    canonical = canonical_artifact(artifact)
    archive = zip_payload([("analysis.json", canonical), ("report.md", markdown)])
    request = ArtifactRequest(
        "1" * 32,
        AppIdentity(BOT.app_id, "valuetrace", BOT),
        41,
        RESTPolicy(context, BOT, 51, ".github/workflows/analysis.yml", "c" * 40),
    )
    api = ArtifactHTTP(context, clock, archive)
    identity = IssuerIdentity("approved-issuer", BOT.app_id, "synthetic-key")
    signer = SyntheticSigners(SyntheticSigner(identity, api))
    grants = ReadGrantProvider(request, identity, clock)
    read_issuer = ArtifactReadCredentialIssuer(
        identity=identity,
        approvals=grants,
        signers=signer,
        transport=api,
        clock=clock.wall,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    credentials = read_issuer.issue(request)
    producers = ProducerProvider(request, canonical, archive, clock)
    stream = FakeStreamingHTTP(archive)
    acquirer = ArtifactAcquirer(
        metadata_transport=api,
        streaming_transport=stream,
        producers=producers,
        download_policy=DownloadPolicy(("https://artifact-storage.fixture.test",)),
        clock=clock.wall,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    return (
        request,
        credentials,
        acquirer,
        api,
        stream,
        producers,
        clock,
        read_issuer,
        grants,
        canonical,
        archive,
    )


def replace_archive(fixture, archive, *, report=None):
    """Re-attest malicious bytes in mocks to exercise validation beyond digest checks."""
    request, _, _, api, stream, producers, *_ = fixture
    digest = hashlib.sha256(archive).hexdigest()
    fields = {"archive_sha256": digest}
    if report is not None:
        fields["report_sha256"] = hashlib.sha256(
            report if type(report) is bytes else report.encode()
        ).hexdigest()
    producers.receipt = replace(
        producers.receipt, analysis=replace(producers.receipt.analysis, **fields)
    )
    api.documents[api.root + f"/actions/artifacts/{request.publication.artifact_id}"].update(
        size_in_bytes=len(archive), digest="sha256:" + digest
    )
    stream.responses = [
        FakeStream(status=302, headers=(("Location", SIGNED_URL),)),
        FakeStream(archive, headers=(("Content-Length", str(len(archive))),)),
    ]
