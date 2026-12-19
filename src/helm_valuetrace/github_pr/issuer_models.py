"""Contracts supplied by independently trusted issuer services, never artifacts."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Protocol

from .models import BotIdentity
from .rest_models import AnalysisApproval, PublishingCredentials, RESTPolicy, number, require

PUBLISHER_PERMISSIONS = (("actions", "read"), ("contents", "read"), ("pull_requests", "write"))


@dataclass(frozen=True)
class AppIdentity:
    app_id: int
    slug: str
    bot: BotIdentity

    def validate(self):
        number(self.app_id)
        require(type(self.bot) is BotIdentity)
        self.bot.validate()
        require(self.bot.app_id == self.app_id)
        require(type(self.slug) is str and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,99}", self.slug))


@dataclass(frozen=True)
class IssuerIdentity:
    service: str
    app_id: int
    signing_key_id: str

    def validate(self):
        number(self.app_id)
        for value in (self.service, self.signing_key_id):
            require(type(value) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value))


@dataclass(frozen=True)
class CredentialRequest:
    request_id: str
    app: AppIdentity
    installation_id: int
    publication: RESTPolicy
    repository_ids: tuple[int, ...]
    permissions: tuple[tuple[str, str], ...] = PUBLISHER_PERMISSIONS

    def validate(self):
        require(type(self.request_id) is str and re.fullmatch(r"[0-9a-f]{32}", self.request_id))
        require(type(self.app) is AppIdentity and type(self.publication) is RESTPolicy)
        self.app.validate()
        self.publication.validate()
        number(self.installation_id)
        require(type(self.repository_ids) is tuple)
        for rid in self.repository_ids:
            number(rid)
        require(
            type(self.permissions) is tuple
            and all(
                type(pair) is tuple and len(pair) == 2 and all(type(s) is str for s in pair)
                for pair in self.permissions
            )
        )
        require(
            self.publication.writes_enabled is False
            and self.publication.bot == self.app.bot
            and type(self.repository_ids) is tuple
            and self.repository_ids == (self.publication.context.repository_id,)
            and type(self.permissions) is tuple
            and self.permissions == PUBLISHER_PERMISSIONS
        )


@dataclass(frozen=True)
class CredentialApproval:
    """Authenticated grant from outside PR code; no JSON decoder accepts this model.

    The provider must establish completed safe report verification and current run
    association independently. A caller-created instance is not authorization.
    """

    request: CredentialRequest
    issuer: IssuerIdentity
    analysis: AnalysisApproval
    verified_at: int
    expires_at: int
    comparison_complete: bool


class CredentialApprovalProvider(Protocol):
    def authorize(self, request: CredentialRequest, issuer: IssuerIdentity) -> CredentialApproval:
        """Use authenticated artifact/run evidence; never approve self-declared report fields."""
        ...


class SigningCapability(Protocol):
    identity: IssuerIdentity
    algorithm: str

    def sign(self, message: bytes) -> bytes: ...

    def verify(self, message: bytes, signature: bytes) -> bool:
        """Production provider must perform actual RS256 verification with the pinned App key."""
        ...


class SignerProvider(Protocol):
    def obtain(self, identity: IssuerIdentity) -> SigningCapability:
        """Return a trusted capability, not private key bytes or a PR-supplied key path."""
        ...


@dataclass(frozen=True)
class IssuerLimits:
    jwt_seconds: int = 300
    jwt_backdate_seconds: int = 60
    safety_margin_seconds: int = 60
    approval_seconds: int = 300
    token_seconds: int = 3600
    clock_skew_seconds: int = 60
    artifact_age_seconds: int = 3600

    def validate(self):
        for value, low, high in (
            (self.jwt_seconds, 61, 540),
            (self.jwt_backdate_seconds, 0, 60),
            (self.safety_margin_seconds, 1, 300),
            (self.approval_seconds, 1, 300),
            (self.token_seconds, 61, 3600),
            (self.clock_skew_seconds, 0, 60),
            (self.artifact_age_seconds, 1, 3600),
        ):
            require(type(value) is int and low <= value <= high)
        require(
            self.jwt_seconds + self.jwt_backdate_seconds <= 600
            and self.safety_margin_seconds < self.jwt_seconds
            and self.safety_margin_seconds < self.token_seconds
        )


class CredentialLease:
    """Ephemeral handoff. Only independently trusted publisher code receives this handle."""

    __slots__ = ("__credentials", "__expires_at", "__request")

    def __init__(self, credentials: PublishingCredentials, request: CredentialRequest, expires_at):
        self.__credentials, self.__request, self.__expires_at = credentials, request, expires_at

    @property
    def expires_at(self):
        return self.__expires_at

    def __repr__(self):
        return "<protected publisher credential lease>"

    def __reduce_ex__(self, protocol):
        raise TypeError("CREDENTIAL_SERIALIZATION_DISABLED")

    def for_publisher(self, request: CredentialRequest, now):
        require(type(request) is CredentialRequest)
        request.validate()
        require(
            self.__credentials is not None and request == self.__request and now < self.expires_at
        )
        self.__credentials.validate(now)
        return self.__credentials

    def close(self):
        self.__credentials = None


class CredentialStorage(Protocol):
    ephemeral: bool

    def hold(
        self, credentials: PublishingCredentials, request: CredentialRequest, expires_at: int
    ) -> CredentialLease: ...


class EphemeralHandoff:
    """No store, cache, files, environment variables or renewal side effects."""

    ephemeral = True

    def hold(self, credentials, request, expires_at):
        return CredentialLease(credentials, request, expires_at)


@dataclass(frozen=True)
class AppJWTClaims:
    iss: str
    iat: int
    exp: int

    def validate(self, app_id, now, margin):
        require(
            type(self.iss) is str
            and self.iss == str(number(app_id))
            and type(self.iat) is int
            and type(self.exp) is int
            and now - 60 <= self.iat <= now
            and 0 < self.exp - self.iat <= 600
            and now + margin < self.exp <= now + 540
        )


@dataclass(frozen=True)
class AppJWTAuthentication:
    jwt: object = field(repr=False)
    claims: AppJWTClaims
    app_id: int
    margin: int

    def validate(self, now):
        # Backdating is checked at construction. Later requests may outlive that
        # window, but must remain inside the JWT expiry and safety margin.
        require(type(self.claims) is AppJWTClaims and self.claims.iss == str(self.app_id))
        require(now + self.margin < self.claims.exp and now >= self.claims.iat)

    def authorization_token(self, app=False):
        from .secrets import Secret

        require(app is True and type(self.jwt) is Secret)
        return self.jwt._authorization_value()
