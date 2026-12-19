"""Read-only App contract readiness; synthetic fixtures are not GitHub evidence.

Uses the existing bounded REST machinery. No token issuance, HTTP webhook server,
redelivery writes, receipt admission, source fetch or publication is implemented.
Trusted provider adapters must bind numeric identities and enforce the supplied
absolute monotonic deadline at transport level, including cancellation latency.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Protocol

from .app_ingress import AppPRObservation, RequestedPR, _timestamp
from .producer_identity.errors import ProtectedHandle
from .rest_http import RESTHTTP, RequestBudget, next_page
from .rest_models import number, require
from .secrets import Secret


class Cancellation(Protocol):
    def cancelled(self) -> bool: ...


@dataclass(frozen=True)
class InstallationContext:
    app_id: int
    installation_id: int
    owner_id: int
    suspended: bool
    # Selected repository access must be verified independently, not inferred
    # from a signed event or the installation's repository_selection label.
    repository_selection: str
    permissions: tuple[tuple[str, str], ...]
    observed_at: int

    def validate(self):
        for value in (self.app_id, self.installation_id, self.owner_id, self.observed_at):
            number(value)
        require(type(self.suspended) is bool)
        require(self.repository_selection in ("all", "selected"))
        require(
            self.permissions
            == (("contents", "read"), ("metadata", "read"), ("pull_requests", "read"))
        )


@dataclass(frozen=True)
class RepositoryIdentity:
    repository_id: int
    owner_id: int
    private: bool
    selected: bool
    object_format: str
    observed_at: int

    def validate(self):
        for value in (self.repository_id, self.owner_id, self.observed_at):
            number(value)
        require(type(self.private) is bool and type(self.selected) is bool)
        require(self.object_format == "sha1")


class AppContextReader(Protocol):
    def installation(
        self, *, app_id: int, installation_id: int, deadline: float, cancellation: Cancellation
    ) -> InstallationContext: ...

    def repository(
        self,
        *,
        installation_id: int,
        repository_id: int,
        deadline: float,
        cancellation: Cancellation,
    ) -> RepositoryIdentity: ...

    def current_pr(
        self,
        *,
        app_id: int,
        installation_id: int,
        repository_id: int,
        requested: RequestedPR,
        deadline: float,
        cancellation: Cancellation,
    ) -> AppPRObservation: ...


class AppDeliveryCredentials(ProtectedHandle):
    """Host-supplied administrative App JWT; never an installation/publisher token.

    Construction does not authenticate a JWT. The trusted issuer must verify App
    identity and lifetime. This is a non-serializable HTTP capability, not evidence
    that any webhook or repository is authorized. No issuer is installed here.
    """

    def __init__(self, *, app_id, jwt, expires_at):
        self.app_id, self.expires_at = number(app_id), number(expires_at)
        require(type(jwt) is Secret)
        self.__jwt = jwt

    def validate(self, now):
        require(type(now) in (int, float) and math.isfinite(now))
        require(0 < self.expires_at - now <= 600)

    def authorization_token(self, app=False):
        require(app is True)
        return self.__jwt._authorization_value()


@dataclass(frozen=True)
class DeliveryAttempt:
    app_id: int  # bound by configured credential, never an event-selected issuer
    attempt_id: int
    guid: str
    installation_id: int | None
    repository_id: int | None
    delivered_at: int
    status_code: int | None
    redelivery: bool
    event: str
    action: str | None

    def validate(self):
        for value in (self.app_id, self.attempt_id, self.delivered_at):
            number(value)
        for value in (self.installation_id, self.repository_id):
            if value is not None:
                number(value)
        require(
            type(self.guid) is str
            and re.fullmatch(
                r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", self.guid
            )
            is not None
        )
        require(
            self.status_code is None
            or (type(self.status_code) is int and 100 <= self.status_code <= 599)
        )
        require(type(self.redelivery) is bool)
        for value in (self.event, self.action):
            require(
                value is None
                or (type(value) is str and re.fullmatch(r"[a-z_]{1,64}", value) is not None)
            )
        require(self.event is not None)


@dataclass(frozen=True)
class DeliveryPage:
    attempts: tuple[DeliveryAttempt, ...]
    next_page: int | None


class AppDeliveryReader(ProtectedHandle):
    """Only GET listing/metadata, using RESTHTTP and its existing transport.

    No raw request/response payload projection. Detail endpoint payloads are
    bounded by RESTHTTP and discarded. Pagination never follows arbitrary URLs.
    Cancellation is checked around requests; in-flight cancellation is bounded by
    the transport's absolute request timeout, not an interruptible Python thread.
    """

    def __init__(self, http):
        require(type(http) is RESTHTTP and type(http.credentials) is AppDeliveryCredentials)
        require(http.limits.operation_seconds <= 8 and http.limits.request_seconds <= 3)
        self.__http = http

    def _budget(self, deadline, cancellation):
        now = self.__http.monotonic()
        require(type(deadline) in (int, float) and math.isfinite(deadline) and deadline > now)
        require(cancellation.cancelled() is False)
        return RequestBudget(min(deadline, now + self.__http.limits.operation_seconds))

    def _attempt(self, value):
        require(type(value) is dict)
        result = DeliveryAttempt(
            self.__http.credentials.app_id,
            value["id"],
            value["guid"],
            value["installation_id"],
            value["repository_id"],
            _timestamp(value["delivered_at"]),
            value["status_code"],
            value["redelivery"],
            value["event"],
            value.get("action"),
        )
        result.validate()
        return result

    def list_page(self, *, page=1, deadline, cancellation):
        route = "/app/hook/deliveries"
        budget = self._budget(deadline, cancellation)
        values, headers = self.__http.request("GET", route, budget, app=True, page=page)
        require(cancellation.cancelled() is False)
        require(type(values) is list and len(values) <= 100)
        attempts = tuple(self._attempt(value) for value in values)
        require(len({attempt.attempt_id for attempt in attempts}) == len(attempts))
        return DeliveryPage(attempts, next_page(headers, route, page, 100))

    def delivery(self, *, attempt_id, deadline, cancellation):
        route = f"/app/hook/deliveries/{number(attempt_id)}"
        budget = self._budget(deadline, cancellation)
        value, _headers = self.__http.request("GET", route, budget, app=True)
        require(cancellation.cancelled() is False)
        attempt = self._attempt(value)
        require(attempt.attempt_id == attempt_id)
        return attempt


def failed_delivery_candidates(attempts, *, app_id, installation_id, repository_id):
    """Bounded, deterministic read-only plan; no redelivery or analysis authority.

    A GUID identifies an event; attempt IDs identify individual sends. Repeated
    listings yield the same plan. Latest successful attempts suppress older
    failures. A future reconciler must check durable identity and authorization
    again before scheduling a separately authorized redelivery operation.
    """
    for value in (app_id, installation_id, repository_id):
        number(value)
    require(type(attempts) is tuple and len(attempts) <= 1000)
    latest = {}
    ids = set()
    for attempt in attempts:
        require(type(attempt) is DeliveryAttempt)
        attempt.validate()
        require(attempt.app_id == app_id and attempt.attempt_id not in ids)
        ids.add(attempt.attempt_id)
        if (attempt.installation_id, attempt.repository_id) != (installation_id, repository_id):
            continue
        if attempt.event != "pull_request" or attempt.action not in (
            "opened",
            "reopened",
            "synchronize",
        ):
            continue
        old = latest.get(attempt.guid)
        if old is None or (attempt.delivered_at, attempt.attempt_id) > (
            old.delivered_at,
            old.attempt_id,
        ):
            latest[attempt.guid] = attempt
    return tuple(
        sorted(
            (
                a
                for a in latest.values()
                if a.status_code is not None and not 200 <= a.status_code < 300
            ),
            key=lambda a: (a.delivered_at, a.attempt_id),
        )
    )
