"""Explicit pilot read scope; no publisher/Actions approval, defaults or real transport."""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from functools import wraps

from .app_github_contract import AppDeliveryCredentials, AppDeliveryReader
from .client import API_ERROR_KINDS, GitHubAPIError
from .issuer import create_app_authentication
from .issuer_models import IssuerIdentity, IssuerLimits
from .producer_identity.crypto import integer
from .producer_identity.errors import ProtectedHandle
from .rest import stamp
from .rest_http import RESTHTTP
from .rest_models import RESTLimits
from .secrets import Secret

READ_PERMISSIONS = (("contents", "read"), ("pull_requests", "read"))
_CODES = frozenset(
    (
        "PILOT_DISABLED",
        "INVALID_PILOT_SCOPE",
        "INVALID_PERMISSION",
        "INVALID_IDENTITY",
        "INVALID_CREDENTIAL",
        "PILOT_UNAVAILABLE",
        "PILOT_DEADLINE",
        "INVALID_CAPTURE",
        "INVALID_SIGNATURE",
        "CAPTURE_MISSING",
        "CAPTURE_EXISTS",
        "CAPTURE_UNAVAILABLE",
        "CAPTURE_CONFLICT",
        "CAPTURE_CAPACITY",
        "CLOCK_ROLLBACK",
        "INVALID_DELIVERY_METADATA",
    )
) | frozenset("GITHUB_" + k.upper() for k in API_ERROR_KINDS)


class PilotError(Exception):
    def __init__(self, code="PILOT_UNAVAILABLE"):
        self.code = code if type(code) is str and code in _CODES else "PILOT_UNAVAILABLE"
        super().__init__(self.code)


def check(condition, code="INVALID_PILOT_SCOPE"):
    if not condition:
        raise PilotError(code)


def safe(function):
    @wraps(function)
    def call(*args, **kwargs):
        code = "PILOT_UNAVAILABLE"
        try:
            return function(*args, **kwargs)
        except PilotError as error:
            code = error.code
        except GitHubAPIError as error:
            code = "GITHUB_" + error.kind.upper()
        except Exception:
            pass
        args = kwargs = None
        raise PilotError(code)

    return call


@dataclass(frozen=True)
class PilotScope:
    app_id: int
    app_slug: str
    installation_id: int
    repository_id: int
    owner_id: int

    def validate(self):
        check(
            all(
                integer(n)
                for n in (self.app_id, self.installation_id, self.repository_id, self.owner_id)
            )
        )
        check(
            type(self.app_slug) is str and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,99}", self.app_slug)
        )


def _permissions(value):
    expected = dict(READ_PERMISSIONS)
    check(type(value) is dict, "INVALID_PERMISSION")
    check(set(value) in (set(expected), set(expected) | {"metadata"}), "INVALID_PERMISSION")
    check(all(value.get(k) == v for k, v in expected.items()), "INVALID_PERMISSION")
    check("metadata" not in value or value["metadata"] == "read", "INVALID_PERMISSION")


class PilotInstallationCredentials(ProtectedHandle):
    def __init__(self, token, scope, expires_at):
        check(
            type(token) is Secret and type(scope) is PilotScope and integer(expires_at),
            "INVALID_CREDENTIAL",
        )
        scope.validate()
        self.scope, self.expires_at, self.__token = scope, expires_at, token

    def validate(self, now):
        check(type(now) in (int, float) and math.isfinite(now), "INVALID_CREDENTIAL")
        check(
            type(self.__token) is Secret and now + 60 < self.expires_at <= now + 3660,
            "INVALID_CREDENTIAL",
        )

    def authorization_token(self, app=False):
        check(app is False and type(self.__token) is Secret, "INVALID_CREDENTIAL")
        return self.__token._authorization_value()

    def close(self):
        self.__token = None  # drops reference, not guaranteed memory erasure/revocation


class PilotReadIssuer(ProtectedHandle):
    """Trusted host enrollment is read authorization, never report approval.

    Signer I/O is cooperative and must enforce its own deadline. REST uses one
    absolute budget. Token POST is never retried, including ambiguous failures.
    No key loader, client, environment credential lookup or live enablement default.
    """

    @safe
    def __init__(
        self,
        *,
        scope,
        identity,
        signers=None,
        transport=None,
        enabled=False,
        clock=time.time,
        monotonic=time.monotonic,
    ):
        check(type(scope) is PilotScope and type(identity) is IssuerIdentity)
        scope.validate()
        identity.validate()
        check(identity.app_id == scope.app_id and type(enabled) is bool)
        self.scope, self.__identity = scope, identity
        self.__signers, self.__transport, self.__enabled = signers, transport, enabled
        self.__clock, self.__monotonic = clock, monotonic

    def _http(self):
        check(self.__enabled, "PILOT_DISABLED")
        check(self.__signers is not None and self.__transport is not None)
        deadline = self.__monotonic() + 8
        signer = self.__signers.obtain(self.__identity)
        auth = create_app_authentication(
            signer, self.__identity, int(self.__clock()), IssuerLimits()
        )
        check(self.__monotonic() < deadline, "PILOT_DEADLINE")
        credentials = AppDeliveryCredentials(
            app_id=self.scope.app_id, jwt=auth.jwt, expires_at=auth.claims.exp
        )
        http = RESTHTTP(
            self.__transport,
            credentials,
            RESTLimits(
                operation_seconds=8,
                request_seconds=3,
                max_requests=8,
                get_retries=0,
                max_pages=2,
            ),
            clock=self.__clock,
            monotonic=self.__monotonic,
        )
        budget = http.new_budget()
        budget.deadline = deadline
        return http, budget

    def _installation(self, http, budget):
        scope = self.scope
        data, _headers = http.request(
            "GET", f"/app/installations/{scope.installation_id}", budget, app=True
        )
        check(
            type(data) is dict
            and data.get("id") == scope.installation_id
            and data.get("app_id") == scope.app_id
            and data.get("suspended_at", False) is None
            and data.get("repository_selection") == "selected"
            and type(data.get("account")) is dict
            and data["account"].get("id") == scope.owner_id,
            "INVALID_IDENTITY",
        )
        check(
            all(integer(data[k]) for k in ("id", "app_id")) and integer(data["account"]["id"]),
            "INVALID_IDENTITY",
        )
        _permissions(data.get("permissions"))

    @safe
    def issue(self):
        http, budget = self._http()
        scope = self.scope
        app, _headers = http.request("GET", "/app", budget, app=True)
        check(
            type(app) is dict
            and integer(app.get("id"))
            and app["id"] == scope.app_id
            and app.get("slug") == scope.app_slug,
            "INVALID_IDENTITY",
        )
        self._installation(http, budget)
        data, _headers = http.request(
            "POST",
            f"/app/installations/{scope.installation_id}/access_tokens",
            budget,
            app=True,
            body={"repository_ids": [scope.repository_id], "permissions": dict(READ_PERMISSIONS)},
        )
        check(type(data) is dict, "INVALID_CREDENTIAL")
        _permissions(data.get("permissions"))
        repositories = data.get("repositories")
        check(type(repositories) is list and len(repositories) == 1, "INVALID_IDENTITY")
        self._repository(repositories[0])
        # Only bounded header-safe opacity is assumed, never a prefix/fixed length.
        token = data.get("token")
        check(type(token) is str and 0 < len(token) <= 16384, "INVALID_CREDENTIAL")
        credentials = PilotInstallationCredentials(Secret(token), scope, stamp(data["expires_at"]))
        credentials.validate(self.__clock())
        try:
            read = RESTHTTP(
                self.__transport,
                credentials,
                http.limits,
                clock=self.__clock,
                monotonic=self.__monotonic,
            )
            listing, _headers = read.request("GET", "/installation/repositories", budget, page=1)
            check(
                type(listing) is dict
                and type(listing.get("total_count")) is int
                and listing["total_count"] == 1
                and type(listing.get("repositories")) is list
                and len(listing["repositories"]) == 1,
                "INVALID_IDENTITY",
            )
            check("link" not in _headers, "INVALID_IDENTITY")  # one selected repo, no hidden pages
            self._repository(listing["repositories"][0])
            self._installation(http, budget)
            credentials.validate(self.__clock())
            check(self.__monotonic() < budget.deadline, "PILOT_DEADLINE")
            return credentials
        except Exception:
            credentials.close()
            raise

    def _repository(self, data):
        check(
            type(data) is dict
            and integer(data.get("id"))
            and data["id"] == self.scope.repository_id
            and type(data.get("owner")) is dict
            and integer(data["owner"].get("id"))
            and data["owner"]["id"] == self.scope.owner_id
            and data.get("private") is False,
            "INVALID_IDENTITY",
        )

    @safe
    def delivery_reader(self):
        """Separate App-only capability; never exchange an installation token."""
        http, _budget = self._http()
        return AppDeliveryReader(http)
