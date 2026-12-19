"""Trusted read-only acquisition, independent producer proof and bounded verification."""

import hashlib
import math
import tempfile
import time
from contextvars import ContextVar
from pathlib import Path

from helm_valuetrace.github_pr.rest import GitHubRESTClient, mapping, stamp
from helm_valuetrace.github_pr.rest_http import RESTHTTP, RequestBudget
from helm_valuetrace.github_pr.rest_models import RESTLimits, number, require

from .archive import validate_archive
from .auth import verify_repository_scope
from .download import download_archive
from .errors import check, safe
from .models import (
    ArtifactLimits,
    ArtifactMetadata,
    ArtifactRequest,
    DownloadPolicy,
    ProducerApproval,
    ReadOnlyArtifactCredentials,
    VerifiedArtifact,
)
from .report import validate_payload


class _ReadMetadata:
    """Reuse existing read verification methods without constructing a writable client.

    There are no comment methods and all HTTP requests are GET-only, installation
    authenticated. Producer evidence remains independent from API metadata.
    """

    def __init__(self, http, request, producer, budget):
        self.http, self.policy, self.producer = http, request.publication, producer
        self.budget = budget
        self._state = ContextVar("artifact_read_state", default=None)

    def _context(self, context):
        require(context == self.policy.context)

    def _root(self):
        return f"/repos/{self.policy.context.owner}/{self.policy.context.repository}"

    def _request(self, method, route, **kwargs):
        require(method == "GET" and not kwargs.get("app", False))
        return self.http.request(method, route, self.budget, **kwargs)

    def _approved(self):
        return self.producer.analysis

    def verify(self):
        ctx = self.policy.context
        check(GitHubRESTClient.current_pull_request(self, ctx) == ctx, "STALE_CONTEXT")
        run = GitHubRESTClient.verified_run(self, ctx)
        require(run.completed and run.latest_attempt and run.isolation_verified)


class ArtifactAcquirer:
    def __init__(
        self,
        *,
        metadata_transport=None,
        streaming_transport=None,
        producers=None,
        limits=ArtifactLimits(),
        download_policy=DownloadPolicy(),
        clock=time.time,
        monotonic=time.monotonic,
        sleep=time.sleep,
    ):
        require(type(limits) is ArtifactLimits and type(download_policy) is DownloadPolicy)
        limits.validate()
        download_policy.validate()
        self.metadata_transport, self.streaming_transport = metadata_transport, streaming_transport
        self.producers = producers
        self.limits, self.download_policy = limits, download_policy
        self.clock, self.monotonic, self.sleep = clock, monotonic, sleep

    def __repr__(self):
        return "<trusted bounded artifact acquirer>"

    def _producer(self, request):
        check(self.producers is not None, "UNVERIFIED_PRODUCER")
        receipt = self.producers.approve_producer(request)
        check(type(receipt) is ProducerApproval, "UNVERIFIED_PRODUCER")
        receipt.validate(request, self.clock())
        return receipt

    def _metadata(self, client, request, producer):
        ctx = request.publication.context
        data, _ = client._request(
            "GET", client._root() + f"/actions/artifacts/{request.publication.artifact_id}"
        )
        check(
            number(mapping(data)["id"]) == request.publication.artifact_id
            and data["name"] == producer.analysis.artifact_name,
            "METADATA_MISMATCH",
        )
        check(data["expired"] is False, "ARTIFACT_EXPIRED")
        require(type(data["size_in_bytes"]) is int and data["size_in_bytes"] > 0)
        check(data["size_in_bytes"] <= self.limits.max_metadata_bytes, "RESOURCE_LIMIT")
        run = mapping(data["workflow_run"])
        check(
            number(run["id"]) == ctx.run_id
            and number(run["repository_id"]) == ctx.repository_id
            and number(run["head_repository_id"]) == ctx.head_repository_id
            and run["head_sha"] == producer.analysis.trigger_sha,
            "METADATA_MISMATCH",
        )
        digest = data.get("digest")
        check(
            digest is None or digest == "sha256:" + producer.analysis.archive_sha256,
            "ARCHIVE_INTEGRITY_FAILED",
        )
        created, expires = stamp(data["created_at"]), stamp(data["expires_at"])
        now = self.clock()
        check(expires > now and expires > created, "ARTIFACT_EXPIRED")
        check(
            now - self.limits.max_age_seconds <= created <= now + self.limits.clock_skew_seconds,
            "ARTIFACT_EXPIRED",
        )
        # Attempt and producing job are attested independently and corroborated
        # by the exact-attempt jobs endpoint; NOT inferred from artifact fields.
        return ArtifactMetadata(
            request.publication.artifact_id,
            data["name"],
            ctx.repository_id,
            ctx.run_id,
            ctx.run_attempt,
            producer.analysis.job_id,
            data["size_in_bytes"],
            created,
            expires,
            digest,
        )

    @safe
    def acquire(
        self, request: ArtifactRequest, credentials: ReadOnlyArtifactCredentials
    ) -> VerifiedArtifact:
        check(type(request) is ArtifactRequest, "INVALID_REQUEST")
        request.validate()
        check(type(credentials) is ReadOnlyArtifactCredentials, "INVALID_READ_SCOPE")
        credentials.validate(self.clock())
        check(credentials.binding.request == request, "INVALID_READ_SCOPE")
        check(
            self.metadata_transport is not None and self.streaming_transport is not None,
            "READ_AUTHORIZATION_REQUIRED",
        )
        budget = RequestBudget(self.monotonic() + self.limits.operation_seconds)
        producer = self._producer(request)
        http = RESTHTTP(
            self.metadata_transport,
            credentials,
            RESTLimits(
                operation_seconds=self.limits.operation_seconds,
                request_seconds=self.limits.request_seconds,
            ),
            clock=self.clock,
            monotonic=self.monotonic,
            sleep=self.sleep,
        )
        client = _ReadMetadata(http, request, producer, budget)

        def tick():
            credentials.validate(self.clock())
            require(type(self.monotonic()) in (int, float) and math.isfinite(self.monotonic()))
            check(self.monotonic() < budget.deadline, "DEADLINE_EXCEEDED")
            check(self.clock() < producer.expires_at, "UNVERIFIED_PRODUCER")

        tick()
        verify_repository_scope(http, budget, request)
        client.verify()
        metadata = self._metadata(client, request, producer)
        # The SDK creates paths, never the archive. TemporaryDirectory is private
        # and TemporaryFile mode is 0600. All success/failure paths unlink it.
        with (
            tempfile.TemporaryDirectory(prefix="valuetrace-acquisition-") as private,
            tempfile.TemporaryFile(dir=Path(private)) as archive,
        ):
            size, archive_digest, private_markers = download_archive(
                request=request,
                credentials=credentials,
                transport=self.streaming_transport,
                policy=self.download_policy,
                limits=self.limits,
                budget=budget,
                clock=self.clock,
                monotonic=self.monotonic,
                output=archive,
            )
            check(archive_digest == producer.analysis.archive_sha256, "ARCHIVE_INTEGRITY_FAILED")
            archive.flush()
            members, expanded = validate_archive(archive, size, request, self.limits, tick)
            check(
                hashlib.sha256(members[request.report_member]).hexdigest()
                == producer.analysis.report_sha256,
                "REPORT_INTEGRITY_FAILED",
            )
            artifact, markdown = validate_payload(
                members,
                request,
                self.limits,
                forbidden=(credentials.authorization_token(), *private_markers),
            )
        tick()
        check(self._producer(request) == producer, "AUTHORIZATION_CHANGED")
        client.verify()  # Force pushes and reruns are checked again after download.
        check(self._metadata(client, request, producer) == metadata, "METADATA_MISMATCH")
        tick()
        return VerifiedArtifact(
            request,
            producer,
            metadata,
            archive_digest,
            producer.analysis.report_sha256,
            size,
            expanded,
            artifact,
            markdown,
        )
