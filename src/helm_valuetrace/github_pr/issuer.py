"""Offline-testable GitHub App issuance; no signer, authorization service or HTTP defaults.

Issuing a token is not approval to publish. The existing publisher still requires
authenticated artifact approval, coordination, current context and opt-in writes.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import time
from contextlib import suppress

from .client import API_ERROR_KINDS, GitHubAPIError
from .issuer_models import (
    AppJWTAuthentication,
    AppJWTClaims,
    CredentialApproval,
    CredentialLease,
    CredentialRequest,
    EphemeralHandoff,
    IssuerIdentity,
    IssuerLimits,
)
from .rest import GitHubRESTClient, mapping, repository, stamp, validate_approval
from .rest_http import RESTHTTP, next_page
from .rest_models import CredentialBinding, PublishingCredentials, RESTLimits, number, require
from .secrets import Secret

_ERRORS = frozenset(
    (
        "AUTHORIZATION_REQUIRED",
        "AUTHORIZATION_CHANGED",
        "INVALID_REQUEST",
        "INVALID_APPROVAL",
        "SIGNER_UNAVAILABLE",
        "INVALID_SIGNER",
        "TOKEN_SCOPE_MISMATCH",
        "TOKEN_EXPIRATION_INVALID",
        "CONTEXT_MISMATCH",
        "ISSUANCE_FAILED",
    )
) | frozenset("GITHUB_" + kind.upper() for kind in API_ERROR_KINDS)


class CredentialIssuanceError(Exception):
    def __init__(self, code, retry_after_seconds=None):
        self.code = code if type(code) is str and code in _ERRORS else "ISSUANCE_FAILED"
        self.retry_after_seconds = (
            retry_after_seconds
            if type(retry_after_seconds) is int and 0 <= retry_after_seconds <= 3600
            else None
        )
        super().__init__(self.code)


def _check(condition, code):
    if not condition:
        raise CredentialIssuanceError(code)


def _validated(model, code):
    valid = False
    with suppress(Exception):
        model.validate()
        valid = True
    _check(valid, code)


def _encode(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _json_segment(value):
    return _encode(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii"))


def create_app_authentication(signer, identity, now, limits):
    """Construct claims locally; an injected signer never supplies a JWT/algorithm/claims."""
    _check(signer.identity == identity and signer.algorithm == "RS256", "INVALID_SIGNER")
    claims = AppJWTClaims(
        str(identity.app_id), now - limits.jwt_backdate_seconds, now + limits.jwt_seconds
    )
    claims.validate(identity.app_id, now, limits.safety_margin_seconds)
    message = (
        _json_segment({"alg": "RS256", "typ": "JWT"})
        + "."
        + _json_segment({"iss": claims.iss, "iat": claims.iat, "exp": claims.exp})
    ).encode("ascii")
    signature = signer.sign(message)
    _check(
        type(signature) is bytes
        and 0 < len(signature) <= 16 * 1024
        and signer.verify(message, signature) is True,
        "INVALID_SIGNER",
    )
    jwt = Secret(message.decode("ascii") + "." + _encode(signature))
    return AppJWTAuthentication(jwt, claims, identity.app_id, limits.safety_margin_seconds)


class _ReceiptProvider:
    def __init__(self, receipt):
        self.receipt = receipt

    def verified_analysis(self, context, artifact_id):
        approval = self.receipt.analysis
        require(approval.context == context and approval.artifact_id == artifact_id)
        return approval


class GitHubAppCredentialIssuer:
    """Configured by a trusted host, never instantiated from PR artifacts/environment.

    Providers must enforce their own I/O deadlines. This synchronous SDK checks a
    shared operation budget before/after provider calls, but cannot kill a hung
    signer/approval implementation. There is no untrusted or unsandboxed fallback.
    """

    def __init__(
        self,
        *,
        identity: IssuerIdentity,
        signers=None,
        approvals=None,
        transport=None,
        storage=None,
        limits=IssuerLimits(),
        http_limits=RESTLimits(),
        clock=time.time,
        monotonic=time.monotonic,
        sleep=time.sleep,
    ):
        require(type(identity) is IssuerIdentity and type(limits) is IssuerLimits)
        identity.validate()
        limits.validate()
        require(type(http_limits) is RESTLimits)
        http_limits.validate()
        self.identity, self.signers, self.approvals = identity, signers, approvals
        self.transport, self.storage = (
            transport,
            storage if storage is not None else EphemeralHandoff(),
        )
        require(self.storage.ephemeral is True)
        self.limits, self.http_limits = limits, http_limits
        self.clock, self.monotonic, self.sleep = clock, monotonic, sleep

    def __repr__(self):
        return "<trusted GitHub App credential issuer>"

    def issue(self, request: CredentialRequest) -> CredentialLease:
        """No persistent cache or automatic renewal; each attempt needs a fresh approval.

        Token POST is attempted once. An ambiguous failure never causes a blind
        issuance retry. Only bounded, read-only HTTP retries are permitted.
        """
        code, hint = "ISSUANCE_FAILED", None
        try:
            return self._issue(request)
        except CredentialIssuanceError as error:
            code, hint = error.code, error.retry_after_seconds
        except GitHubAPIError as error:
            code, hint = "GITHUB_" + error.kind.upper(), error.retry_after
        except Exception:
            pass
        # Do not retain exception chains, request/provider repr or response bodies.
        request = None
        raise CredentialIssuanceError(code, hint)

    def _now(self):
        value = self.clock()
        require(type(value) in (int, float) and math.isfinite(value) and 0 < value < 2**53)
        return int(value)

    def _budget(self, budget):
        if self.monotonic() >= budget.deadline:
            raise GitHubAPIError("budget")

    def _approval(self, request, budget):
        self._budget(budget)
        approval = self.approvals.authorize(request, self.identity)
        self._budget(budget)
        now = self._now()
        _check(type(approval) is CredentialApproval, "INVALID_APPROVAL")
        _check(
            type(approval.request) is CredentialRequest and type(approval.issuer) is IssuerIdentity,
            "INVALID_APPROVAL",
        )
        _validated(approval.request, "INVALID_APPROVAL")
        _validated(approval.issuer, "INVALID_APPROVAL")
        _check(
            type(approval.request) is CredentialRequest
            and approval.request == request
            and type(approval.issuer) is IssuerIdentity
            and approval.issuer == self.identity
            and approval.comparison_complete is True
            and type(approval.verified_at) is int
            and type(approval.expires_at) is int
            and now - self.limits.approval_seconds <= approval.verified_at <= now
            and now < approval.expires_at <= approval.verified_at + self.limits.approval_seconds,
            "INVALID_APPROVAL",
        )
        validate_approval(approval.analysis, request.publication)
        return approval

    def _issue(self, request):
        _check(type(request) is CredentialRequest, "INVALID_REQUEST")
        _validated(request, "INVALID_REQUEST")
        _check(request.app.app_id == self.identity.app_id, "INVALID_REQUEST")
        _check(
            self.approvals is not None and self.signers is not None and self.transport is not None,
            "AUTHORIZATION_REQUIRED",
        )
        # Bootstrap authentication never authorizes installation-token requests.
        bootstrap = RESTHTTP(
            self.transport,
            None,
            self.http_limits,
            clock=self.clock,
            monotonic=self.monotonic,
            sleep=self.sleep,
        )
        budget = bootstrap.new_budget()
        receipt = self._approval(request, budget)
        signer = None
        with suppress(Exception):
            signer = self.signers.obtain(self.identity)
        _check(signer is not None, "SIGNER_UNAVAILABLE")
        self._budget(budget)
        authentication = create_app_authentication(signer, self.identity, self._now(), self.limits)
        self._budget(budget)
        bootstrap.credentials = authentication
        app, _ = bootstrap.request("GET", "/app", budget, app=True)
        require(
            number(mapping(app)["id"]) == request.app.app_id and app["slug"] == request.app.slug
        )
        installation, _ = bootstrap.request(
            "GET", f"/app/installations/{request.installation_id}", budget, app=True
        )
        require(
            number(mapping(installation)["id"]) == request.installation_id
            and number(installation["app_id"]) == request.app.app_id
            and installation["suspended_at"] is None
        )
        granted = mapping(installation["permissions"])
        _check(
            all(
                granted.get(name) in (("read", "write") if level == "read" else ("write",))
                for name, level in request.permissions
            ),
            "TOKEN_SCOPE_MISMATCH",
        )
        # Recheck independent approval immediately before minting, not just before returning.
        _check(self._approval(request, budget) == receipt, "AUTHORIZATION_CHANGED")
        response, _ = bootstrap.request(
            "POST",
            f"/app/installations/{request.installation_id}/access_tokens",
            budget,
            app=True,
            body={
                "repository_ids": list(request.repository_ids),
                "permissions": dict(request.permissions),
            },
        )
        token = Secret(mapping(response)["token"])
        expires_at = stamp(response["expires_at"])
        now = self._now()
        _check(
            now + self.limits.safety_margin_seconds
            < expires_at
            <= now + self.limits.token_seconds + self.limits.clock_skew_seconds,
            "TOKEN_EXPIRATION_INVALID",
        )
        permissions = dict(mapping(response["permissions"]))
        # Metadata read is implicit for GitHub Apps; no other escalation is accepted.
        if "metadata" in permissions:
            _check(permissions.pop("metadata") == "read", "TOKEN_SCOPE_MISMATCH")
        _check(permissions == dict(request.permissions), "TOKEN_SCOPE_MISMATCH")
        selected = response["repositories"]
        _check(type(selected) is list and len(selected) == 1, "TOKEN_SCOPE_MISMATCH")
        require(
            repository(selected[0], expected_id=request.publication.context.repository_id)[1:]
            == (request.publication.context.owner, request.publication.context.repository)
        )
        credentials = PublishingCredentials(
            token,
            authentication.jwt,
            CredentialBinding(
                request.installation_id,
                request.app.app_id,
                request.app.slug,
                request.app.bot,
                request.repository_ids,
                request.permissions,
                expires_at,
                hashlib.sha256(token._authorization_value().encode("ascii")).hexdigest(),
                request.publication,
            ),
            authentication.claims.exp,
            self.limits.safety_margin_seconds,
            receipt.expires_at,
        )
        http = RESTHTTP(
            self.transport,
            credentials,
            self.http_limits,
            clock=self.clock,
            monotonic=self.monotonic,
            sleep=self.sleep,
        )
        client = GitHubRESTClient(
            http=http, policy=request.publication, approvals=_ReceiptProvider(receipt)
        )
        # Reuse the publisher's identity, current PR/run and artifact checks.
        # All requests share the issuance budget; none can mutate a PR comment.
        client._budget.set(budget)
        require(client.authenticated_bot() == request.app.bot)
        _check(client.can_write_comments(request.publication.context), "TOKEN_SCOPE_MISMATCH")
        self._token_repository_scope(http, budget, request)
        _check(
            client.current_pull_request(request.publication.context) == request.publication.context,
            "CONTEXT_MISMATCH",
        )
        run = client.verified_run(request.publication.context)
        require(
            run.completed
            and run.latest_attempt
            and run.approved_workflow
            and run.isolation_verified
        )
        artifact = client.verified_artifact(request.publication.artifact_id)
        now = self._now()
        require(
            not artifact.expired
            and now - self.limits.artifact_age_seconds
            <= artifact.created_at
            <= now + self.limits.clock_skew_seconds
        )
        _check(self._approval(request, budget) == receipt, "AUTHORIZATION_CHANGED")
        credentials.validate(now)
        self._budget(budget)
        # Grant lifetime/JWT safety margin shorten the handoff; token expiry does
        # not imply that the original authorization is still valid for an hour.
        usable_until = min(
            expires_at - self.limits.safety_margin_seconds,
            authentication.claims.exp - self.limits.safety_margin_seconds,
            receipt.expires_at,
        )
        lease = self.storage.hold(credentials, request, usable_until)
        self._budget(budget)
        require(
            type(lease) is CredentialLease
            and lease.for_publisher(request, self._now()) is credentials
        )
        return lease

    def _token_repository_scope(self, http, budget, request):
        route, page, seen = "/installation/repositories", 1, set()
        for _ in range(http.limits.max_pages):
            data, headers = http.request("GET", route, budget, page=page)
            require(
                type(mapping(data)["repositories"]) is list
                and len(data["repositories"]) <= 100
                and type(data["total_count"]) is int
                and data["total_count"] == 1
            )
            for item in data["repositories"]:
                rid, owner, name = repository(item)
                _check(
                    rid == request.repository_ids[0]
                    and rid not in seen
                    and (owner, name)
                    == (request.publication.context.owner, request.publication.context.repository),
                    "TOKEN_SCOPE_MISMATCH",
                )
                seen.add(rid)
            following = next_page(headers, route, page, 100)
            if following is None:
                _check(seen == set(request.repository_ids), "TOKEN_SCOPE_MISMATCH")
                return
            page = following
        raise GitHubAPIError("budget")
