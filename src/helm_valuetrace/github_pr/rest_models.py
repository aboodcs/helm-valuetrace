"""Trusted REST controls and independently verified credentials/analysis receipts.

These objects must be supplied by the trusted publisher, never deserialized from
an analysis artifact. No issuer, attestation verifier or network transport is
implicitly installed by this SDK.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Protocol

from .client import GitHubAPIError
from .models import BotIdentity, PRContext
from .secrets import Secret


def require(condition):
    if not condition:
        raise GitHubAPIError("invalid_response")


def number(value):
    require(type(value) is int and 0 < value < 2**63)
    return value


def sha(value):
    require(type(value) is str and re.fullmatch(r"[0-9a-f]{40}", value) is not None)
    return value


@dataclass(frozen=True)
class RESTLimits:
    response_bytes: int = 512 * 1024
    request_seconds: float = 5.0
    operation_seconds: float = 30.0
    max_requests: int = 100
    get_retries: int = 2
    max_retry_sleep: float = 2.0
    max_pages: int = 10

    def validate(self):
        for value, low, high in (
            (self.response_bytes, 2048, 2 * 1024**2),
            (self.max_requests, 1, 1000),
            (self.get_retries, 0, 3),
            (self.max_pages, 1, 100),
        ):
            require(type(value) is int and low <= value <= high)
        for value, low, high in (
            (self.request_seconds, 0.01, 30),
            (self.operation_seconds, 0.01, 120),
            (self.max_retry_sleep, 0, 5),
        ):
            require(type(value) in (int, float) and low <= value <= high)


class _ProtectedWireMessage:
    """Wire access is privileged. Generic dataclass/JSON/pickle export is disabled."""

    __slots__ = ()

    def __repr__(self):
        return "<protected HTTP wire message>"

    def __setattr__(self, name, value):
        raise AttributeError("WIRE_MESSAGE_IMMUTABLE")

    def __reduce_ex__(self, protocol):
        raise TypeError("WIRE_SERIALIZATION_DISABLED")

    def __copy__(self):
        raise TypeError("WIRE_COPY_DISABLED")

    def __deepcopy__(self, memo):
        raise TypeError("WIRE_COPY_DISABLED")


class HTTPRequest(_ProtectedWireMessage):
    __slots__ = (
        "body",
        "follow_redirects",
        "headers",
        "max_response_bytes",
        "method",
        "timeout",
        "url",
    )

    def __init__(
        self, method, url, headers, body, timeout, max_response_bytes, follow_redirects=False
    ):
        for name, value in (
            ("method", method),
            ("url", url),
            ("headers", headers),
            ("body", body),
            ("timeout", timeout),
            ("max_response_bytes", max_response_bytes),
            ("follow_redirects", follow_redirects),
        ):
            object.__setattr__(self, name, value)


class HTTPResponse(_ProtectedWireMessage):
    __slots__ = ("body", "headers", "status")

    def __init__(self, status, headers=(), body=b""):
        for name, value in (("status", status), ("headers", headers), ("body", body)):
            object.__setattr__(self, name, value)


class HTTPTransport(Protocol):
    def send(self, request: HTTPRequest) -> HTTPResponse:
        """Enforce TLS, timeout and byte bounds BEFORE buffering; never follow redirects.

        There is deliberately no built-in implementation or default network client.
        """
        ...


@dataclass(frozen=True)
class CredentialBinding:
    installation_id: int
    app_id: int
    app_slug: str
    bot: BotIdentity
    repository_ids: tuple[int, ...]
    permissions: tuple[tuple[str, str], ...]
    expires_at: int
    token_sha256: str = field(repr=False)
    publication: RESTPolicy | None = field(default=None, repr=False)


@dataclass(frozen=True)
class PublishingCredentials:
    installation_token: Secret | str = field(repr=False)
    app_jwt: Secret | str = field(repr=False)
    binding: CredentialBinding = field(repr=False)
    app_jwt_expires_at: int | None = field(default=None, repr=False)
    safety_margin_seconds: int = field(default=0, repr=False)
    approval_expires_at: int | None = field(default=None, repr=False)

    def __post_init__(self):
        for name in ("installation_token", "app_jwt"):
            value = getattr(self, name)
            if type(value) is str:
                object.__setattr__(self, name, Secret(value))

    def authorization_token(self, app=False):
        token = self.app_jwt if app else self.installation_token
        require(type(token) is Secret)
        return token._authorization_value()

    def validate(self, now):
        for token in (self.installation_token, self.app_jwt):
            require(type(token) is Secret)
        require(type(self.safety_margin_seconds) is int and 0 <= self.safety_margin_seconds <= 300)
        if self.app_jwt_expires_at is not None:
            require(number(self.app_jwt_expires_at) > now + self.safety_margin_seconds)
        if self.approval_expires_at is not None:
            require(number(self.approval_expires_at) > now)
        binding = self.binding
        require(type(binding) is CredentialBinding and type(binding.bot) is BotIdentity)
        binding.bot.validate()
        number(binding.installation_id)
        require(number(binding.app_id) == binding.bot.app_id)
        require(
            type(binding.app_slug) is str
            and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,99}", binding.app_slug) is not None
        )
        require(type(binding.repository_ids) is tuple and 0 < len(binding.repository_ids) <= 100)
        require(len({number(n) for n in binding.repository_ids}) == len(binding.repository_ids))
        require(type(binding.permissions) is tuple and len(binding.permissions) <= 32)
        require(
            all(
                type(p) is tuple and len(p) == 2 and all(type(s) is str for s in p)
                for p in binding.permissions
            )
        )
        require(len(dict(binding.permissions)) == len(binding.permissions))
        require(number(binding.expires_at) > now + self.safety_margin_seconds)
        if binding.publication is not None:
            require(type(binding.publication) is RESTPolicy)
            binding.publication.validate()
            require(
                binding.publication.writes_enabled is False
                and binding.publication.bot == binding.bot
                and binding.repository_ids == (binding.publication.context.repository_id,)
            )
        require(
            type(binding.token_sha256) is str
            and binding.token_sha256
            == hashlib.sha256(self.authorization_token().encode("ascii")).hexdigest()
        )


@dataclass(frozen=True)
class AnalysisApproval:
    context: PRContext
    artifact_id: int
    artifact_name: str
    archive_sha256: str
    report_sha256: str
    job_id: int
    job_name: str
    trigger_sha: str
    workflow_revision: str
    isolation_profile: str
    # Independently verified deployment controls, not report claims/API labels.
    network_denied: bool
    credential_separation: bool
    read_only_mounts: bool
    ephemeral_storage: bool
    aggregate_cgroups: bool
    seccomp: bool
    host_isolation: bool
    artifact_retention: bool


class ApprovalProvider(Protocol):
    def verified_analysis(self, context: PRContext, artifact_id: int) -> AnalysisApproval | None:
        """Authenticated provenance/runner evidence from outside the untrusted job.

        No default provider exists: REST metadata cannot establish these guarantees.
        """
        ...


@dataclass(frozen=True)
class LeaseEvidence:
    repository_id: int
    pull_request: int
    scope: str
    expires_at: int


class PublicationCoordinator(Protocol):
    def acquire(self, context: PRContext, timeout: float):
        """Return a context manager yielding independently verified distributed lease evidence."""
        ...

    def still_owned(self, evidence: LeaseEvidence) -> bool: ...


@dataclass(frozen=True)
class RESTPolicy:
    context: PRContext
    bot: BotIdentity
    artifact_id: int
    workflow_path: str
    workflow_revision: str
    writes_enabled: bool = False

    def validate(self):
        require(type(self.context) is PRContext and type(self.bot) is BotIdentity)
        self.context.validate()
        self.bot.validate()
        number(self.artifact_id)
        sha(self.workflow_revision)
        require(
            type(self.workflow_path) is str
            and re.fullmatch(r"\.github/workflows/[A-Za-z0-9_-]+\.ya?ml", self.workflow_path)
            is not None
        )
        require(type(self.writes_enabled) is bool)
