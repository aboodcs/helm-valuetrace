"""Native trust contracts; none are decoded as authority from an artifact."""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlsplit

from helm_valuetrace.github_pr.issuer_models import AppIdentity, IssuerIdentity
from helm_valuetrace.github_pr.models import PRContext
from helm_valuetrace.github_pr.rest import safe, validate_approval
from helm_valuetrace.github_pr.rest_models import AnalysisApproval, RESTPolicy, number, require
from helm_valuetrace.github_pr.secrets import Secret

READ_PERMISSIONS = (("actions", "read"), ("contents", "read"), ("pull_requests", "read"))


@dataclass(frozen=True)
class ArtifactRequest:
    request_id: str
    app: AppIdentity
    installation_id: int
    publication: RESTPolicy
    report_member: str = "analysis.json"
    markdown_member: str | None = "report.md"
    schema_version: int = 1

    def validate(self):
        require(type(self.request_id) is str and re.fullmatch(r"[0-9a-f]{32}", self.request_id))
        require(type(self.app) is AppIdentity and type(self.publication) is RESTPolicy)
        self.app.validate()
        self.publication.validate()
        number(self.installation_id)
        require(self.publication.bot == self.app.bot and self.publication.writes_enabled is False)
        require(type(self.schema_version) is int and self.schema_version == 1)
        for name in (self.report_member, self.markdown_member):
            if name is not None:
                require(
                    type(name) is str
                    and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name)
                    and ".." not in name
                )
        require(
            type(self.report_member) is str
            and self.report_member.endswith(".json")
            and (self.markdown_member is None or self.markdown_member.endswith(".md"))
        )


@dataclass(frozen=True)
class ReadAccessApproval:
    request: ArtifactRequest
    issuer: IssuerIdentity
    verified_at: int
    expires_at: int


class ReadAccessProvider(Protocol):
    def authorize_read(
        self, request: ArtifactRequest, issuer: IssuerIdentity
    ) -> ReadAccessApproval:
        """Authenticate the approved workflow/resource context BEFORE payload acquisition."""
        ...


@dataclass(frozen=True)
class ProducerApproval:
    request: ArtifactRequest
    analysis: AnalysisApproval
    verified_at: int
    expires_at: int
    # Authenticated producer receipt must bind the exact job/attempt to this archive.
    # Job-list membership by itself cannot prove artifact production.
    attestation_id: str

    def validate(self, request, now):
        require(type(self.request) is ArtifactRequest and self.request == request)
        self.request.validate()
        validate_approval(self.analysis, request.publication)
        require(
            type(self.verified_at) is int
            and type(self.expires_at) is int
            and now - 300 <= self.verified_at <= now < self.expires_at <= self.verified_at + 300
            and type(self.attestation_id) is str
            and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", self.attestation_id)
        )


class ProducerApprovalProvider(Protocol):
    def approve_producer(self, request: ArtifactRequest) -> ProducerApproval:
        """Independent authenticated job/attempt/workflow/commit/digest/runner evidence.

        No default attestation mechanism exists. Artifact contents or metadata
        cannot implement this contract or establish the missing bindings.
        """
        ...


@dataclass(frozen=True)
class ArtifactLimits:
    max_archive_bytes: int = 2 * 1024**2
    max_metadata_bytes: int = 2 * 1024**2
    max_entries: int = 2
    max_central_directory_bytes: int = 16 * 1024
    max_uncompressed_bytes: int = 768 * 1024
    max_entry_bytes: int = 512 * 1024
    max_report_bytes: int = 512 * 1024
    max_markdown_bytes: int = 24 * 1024
    max_ratio: int = 100
    max_json_depth: int = 32
    max_age_seconds: int = 3600
    clock_skew_seconds: int = 60
    operation_seconds: float = 30.0
    request_seconds: float = 5.0
    chunk_bytes: int = 64 * 1024
    max_redirects: int = 1
    max_header_bytes: int = 16 * 1024

    def validate(self):
        for value, low, high in (
            (self.max_archive_bytes, 1024, 2 * 1024**2),
            (self.max_metadata_bytes, 1, 2 * 1024**2),
            (self.max_entries, 1, 8),
            (self.max_central_directory_bytes, 128, 64 * 1024),
            (self.max_uncompressed_bytes, 1024, 2 * 1024**2),
            (self.max_entry_bytes, 1024, 1024**2),
            (self.max_report_bytes, 2048, 512 * 1024),
            (self.max_markdown_bytes, 2048, 64 * 1024),
            (self.max_ratio, 1, 200),
            (self.max_json_depth, 4, 64),
            (self.max_age_seconds, 1, 3600),
            (self.clock_skew_seconds, 0, 60),
            (self.chunk_bytes, 1024, 64 * 1024),
            (self.max_redirects, 0, 3),
            (self.max_header_bytes, 1024, 16 * 1024),
        ):
            require(type(value) is int and low <= value <= high)
        for value, high in ((self.operation_seconds, 120), (self.request_seconds, 30)):
            require(type(value) in (int, float) and math.isfinite(value) and 0 < value <= high)


@dataclass(frozen=True)
class DownloadPolicy:
    storage_origins: tuple[str, ...] = ()

    def validate(self):
        require(type(self.storage_origins) is tuple and len(self.storage_origins) <= 8)
        require(len(set(self.storage_origins)) == len(self.storage_origins))
        for origin in self.storage_origins:
            require(type(origin) is str and len(origin) <= 255)
            parsed = urlsplit(origin)
            require(
                parsed.scheme == "https"
                and not parsed.path
                and not parsed.query
                and not parsed.fragment
                and parsed.netloc != "api.github.com"
                and re.fullmatch(r"(?:[a-z0-9][a-z0-9-]*\.)+[a-z]{2,63}", parsed.netloc)
            )


@dataclass(frozen=True)
class StreamRequest:
    url: str = field(repr=False)
    headers: tuple[tuple[str, str], ...] = field(repr=False)
    timeout: float
    deadline: float
    max_header_bytes: int
    max_chunk_bytes: int
    follow_redirects: bool = False


class DownloadStream(Protocol):
    status: int
    headers: tuple[tuple[str, str], ...]

    def read(self, maximum: int, timeout: float) -> bytes: ...
    def close(self) -> None: ...


class StreamingTransport(Protocol):
    def open(self, request: StreamRequest) -> DownloadStream:
        """Enforce TLS, public-address/origin policy, header/read bounds and deadlines.

        No implicit redirects, credentials, cookies, proxy auth, retries or logs
        containing headers/signed URLs. No concrete network implementation exists.
        """
        ...


@dataclass(frozen=True)
class ReadCredentialBinding:
    request: ArtifactRequest
    issuer: IssuerIdentity
    permissions: tuple[tuple[str, str], ...]
    expires_at: int
    approval_expires_at: int
    token_sha256: str = field(repr=False)


class ReadOnlyArtifactCredentials:
    """Dedicated token-only capability; no App JWT, write permission or persistent store."""

    __slots__ = ("__binding", "__token")

    def __init__(self, token, binding: ReadCredentialBinding):
        self.__token = Secret(token) if type(token) is str else token
        self.__binding = binding

    @property
    def binding(self):
        return self.__binding

    def __repr__(self):
        return "<protected read-only artifact credentials>"

    def __reduce_ex__(self, protocol):
        raise TypeError("CREDENTIAL_SERIALIZATION_DISABLED")

    def validate(self, now):
        binding = self.binding
        require(type(binding) is ReadCredentialBinding and type(self.__token) is Secret)
        require(type(binding.request) is ArtifactRequest and type(binding.issuer) is IssuerIdentity)
        binding.request.validate()
        binding.issuer.validate()
        require(
            binding.issuer.app_id == binding.request.app.app_id
            and binding.permissions == READ_PERMISSIONS
            and number(binding.expires_at) > now + 60
            and number(binding.approval_expires_at) > now
            and binding.token_sha256
            == hashlib.sha256(self.authorization_token().encode("ascii")).hexdigest()
        )

    def authorization_token(self, app=False):
        require(app is False and type(self.__token) is Secret)
        return self.__token._authorization_value()

    def close(self):
        self.__token = None


@dataclass(frozen=True)
class ArtifactMetadata:
    artifact_id: int
    name: str
    repository_id: int
    run_id: int
    run_attempt: int
    job_id: int
    size_in_bytes: int
    created_at: int
    expires_at: int
    digest: str | None


@dataclass(frozen=True)
class VerifiedArtifact:
    request: ArtifactRequest
    producer: ProducerApproval
    metadata: ArtifactMetadata
    archive_sha256: str
    report_sha256: str
    archive_bytes: int
    uncompressed_bytes: int
    artifact: str = field(repr=False)
    markdown: str = field(repr=False)

    def approval_provider(self, *, producer_provider, clock):
        return VerifiedArtifactApproval(self, producer_provider, clock)


class VerifiedArtifactApproval:
    """Payload verification supplements producer evidence; never authorizes writes alone."""

    def __init__(self, verified, producer_provider, clock):
        self.__verified, self.__provider, self.__clock = verified, producer_provider, clock

    @safe
    def verified_analysis(self, context, artifact_id):
        result = self.__verified
        require(type(result) is VerifiedArtifact and self.__provider is not None)
        require(type(context) is PRContext)
        context.validate()
        require(
            context == result.request.publication.context
            and number(artifact_id) == result.metadata.artifact_id
        )
        now = self.__clock()
        receipt = self.__provider.approve_producer(result.request)
        require(type(receipt) is ProducerApproval and receipt == result.producer)
        receipt.validate(result.request, now)
        require(result.metadata.expires_at > now)
        ctx = result.request.publication.context
        require(
            (
                result.metadata.repository_id,
                result.metadata.run_id,
                result.metadata.run_attempt,
                result.metadata.job_id,
                result.metadata.name,
            )
            == (
                ctx.repository_id,
                ctx.run_id,
                ctx.run_attempt,
                receipt.analysis.job_id,
                receipt.analysis.artifact_name,
            )
        )
        require(
            type(result.artifact) is str
            and len(result.artifact) <= 512 * 1024
            and hashlib.sha256(result.artifact.encode("utf-8")).hexdigest()
            == result.report_sha256
            == receipt.analysis.report_sha256
            and result.archive_sha256 == receipt.analysis.archive_sha256
            and result.metadata.artifact_id == result.request.publication.artifact_id
        )
        return receipt.analysis
