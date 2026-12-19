"""Independently approved read-only App-token issuance; never accepts publisher tokens."""

import hashlib
import time
from contextlib import suppress

from helm_valuetrace.github_pr.issuer import create_app_authentication
from helm_valuetrace.github_pr.issuer_models import IssuerIdentity, IssuerLimits
from helm_valuetrace.github_pr.rest import mapping, repository, stamp
from helm_valuetrace.github_pr.rest_http import RESTHTTP, next_page
from helm_valuetrace.github_pr.rest_models import RESTLimits, number, require
from helm_valuetrace.github_pr.secrets import Secret

from .errors import check, safe
from .models import (
    READ_PERMISSIONS,
    ArtifactRequest,
    ReadAccessApproval,
    ReadCredentialBinding,
    ReadOnlyArtifactCredentials,
)


def verify_repository_scope(http, budget, request):
    route, page, seen = "/installation/repositories", 1, set()
    for _ in range(http.limits.max_pages):
        document, headers = http.request("GET", route, budget, page=page)
        require(
            type(mapping(document)["repositories"]) is list
            and len(document["repositories"]) <= 100
            and type(document["total_count"]) is int
            and document["total_count"] == 1
        )
        for item in document["repositories"]:
            rid, owner, name = repository(item)
            ctx = request.publication.context
            check(
                rid == ctx.repository_id
                and rid not in seen
                and (owner, name) == (ctx.owner, ctx.repository),
                "INVALID_READ_SCOPE",
            )
            seen.add(rid)
        following = next_page(headers, route, page, 100)
        if following is None:
            check(seen == {request.publication.context.repository_id}, "INVALID_READ_SCOPE")
            return
        page = following
    check(False, "RESOURCE_LIMIT")


class ArtifactReadCredentialIssuer:
    """Reuse the signing/REST primitives, not the publisher's write-token approval.

    A trusted read-access decision precedes artifact verification. No default
    provider, transport, key loader, credential cache or network client exists.
    """

    def __init__(
        self,
        *,
        identity: IssuerIdentity,
        approvals=None,
        signers=None,
        transport=None,
        clock=time.time,
        monotonic=time.monotonic,
        sleep=time.sleep,
        http_limits=RESTLimits(),
    ):
        require(type(identity) is IssuerIdentity)
        identity.validate()
        self.identity, self.approvals, self.signers, self.transport = (
            identity,
            approvals,
            signers,
            transport,
        )
        self.clock, self.monotonic, self.sleep, self.http_limits = (
            clock,
            monotonic,
            sleep,
            http_limits,
        )

    def __repr__(self):
        return "<trusted read-only artifact credential issuer>"

    def _grant(self, request):
        grant = self.approvals.authorize_read(request, self.identity)
        check(type(grant) is ReadAccessApproval, "INVALID_READ_APPROVAL")
        now = self.clock()
        check(
            type(grant.request) is ArtifactRequest
            and grant.request == request
            and type(grant.issuer) is IssuerIdentity
            and grant.issuer == self.identity
            and type(grant.verified_at) is int
            and type(grant.expires_at) is int
            and now - 300 <= grant.verified_at <= now < grant.expires_at <= grant.verified_at + 300,
            "INVALID_READ_APPROVAL",
        )
        grant.request.validate()
        grant.issuer.validate()
        return grant

    @safe
    def issue(self, request: ArtifactRequest) -> ReadOnlyArtifactCredentials:
        check(type(request) is ArtifactRequest, "INVALID_REQUEST")
        request.validate()
        check(request.app.app_id == self.identity.app_id, "INVALID_REQUEST")
        check(
            self.approvals is not None and self.signers is not None and self.transport is not None,
            "READ_AUTHORIZATION_REQUIRED",
        )
        http = RESTHTTP(
            self.transport,
            None,
            self.http_limits,
            clock=self.clock,
            monotonic=self.monotonic,
            sleep=self.sleep,
        )
        budget = http.new_budget()
        grant = self._grant(request)
        signer = None
        with suppress(Exception):
            signer = self.signers.obtain(self.identity)
        check(signer is not None, "SIGNER_UNAVAILABLE")
        http.credentials = create_app_authentication(
            signer, self.identity, int(self.clock()), IssuerLimits()
        )
        app, _ = http.request("GET", "/app", budget, app=True)
        require(
            number(mapping(app)["id"]) == request.app.app_id and app["slug"] == request.app.slug
        )
        route = f"/app/installations/{request.installation_id}"

        def installation():
            data, _ = http.request("GET", route, budget, app=True)
            require(
                number(mapping(data)["id"]) == request.installation_id
                and number(data["app_id"]) == request.app.app_id
                and data["suspended_at"] is None
            )
            permissions = mapping(data["permissions"])
            check(
                all(permissions.get(name) in ("read", "write") for name, _ in READ_PERMISSIONS),
                "INVALID_READ_SCOPE",
            )

        installation()
        check(self._grant(request) == grant, "AUTHORIZATION_CHANGED")
        data, _ = http.request(
            "POST",
            route + "/access_tokens",
            budget,
            app=True,
            body={
                "repository_ids": [request.publication.context.repository_id],
                "permissions": dict(READ_PERMISSIONS),
            },
        )
        token = Secret(mapping(data)["token"])
        permissions = dict(mapping(data["permissions"]))
        if "metadata" in permissions:
            check(permissions.pop("metadata") == "read", "INVALID_READ_SCOPE")
        check(permissions == dict(READ_PERMISSIONS), "INVALID_READ_SCOPE")
        ctx = request.publication.context
        require(type(data["repositories"]) is list and len(data["repositories"]) == 1)
        require(
            repository(data["repositories"][0], expected_id=ctx.repository_id)[1:]
            == (ctx.owner, ctx.repository)
        )
        expiration = stamp(data["expires_at"])
        require(self.clock() + 60 < expiration <= self.clock() + 3660)
        credentials = ReadOnlyArtifactCredentials(
            token,
            ReadCredentialBinding(
                request,
                self.identity,
                READ_PERMISSIONS,
                expiration,
                grant.expires_at,
                hashlib.sha256(token._authorization_value().encode("ascii")).hexdigest(),
            ),
        )
        read_http = RESTHTTP(
            self.transport,
            credentials,
            self.http_limits,
            clock=self.clock,
            monotonic=self.monotonic,
            sleep=self.sleep,
        )
        verify_repository_scope(read_http, budget, request)
        installation()
        check(self._grant(request) == grant, "AUTHORIZATION_CHANGED")
        credentials.validate(self.clock())
        check(self.monotonic() < budget.deadline, "DEADLINE_EXCEEDED")
        return credentials
