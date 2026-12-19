"""SYNTHETIC HTTP fixtures only; no authentic GitHub event/API assertions."""

import copy
import json
import pickle
from dataclasses import replace

import pytest

from helm_valuetrace.github_pr.app_github_contract import (
    AppDeliveryCredentials,
    AppDeliveryReader,
    DeliveryAttempt,
    InstallationContext,
    RepositoryIdentity,
    failed_delivery_candidates,
)
from helm_valuetrace.github_pr.client import GitHubAPIError
from helm_valuetrace.github_pr.producer_identity.errors import IdentityVerificationError
from helm_valuetrace.github_pr.rest_http import RESTHTTP
from helm_valuetrace.github_pr.rest_models import HTTPResponse, RESTLimits
from helm_valuetrace.github_pr.secrets import Secret

GUID = "11111111-2222-4333-8444-555555555555"
JWT = "SYNTHETIC_NOT_A_SIGNED_GITHUB_APP_JWT"
BODY = {
    "id": 10,
    "guid": GUID,
    "installation_id": 3,
    "repository_id": 1,
    "delivered_at": "2026-10-13T12:00:00Z",
    "status_code": 503,
    "redelivery": False,
    "event": "pull_request",
    "action": "synchronize",
}


class Cancellation:
    value = False

    def cancelled(self):
        return self.value


class SyntheticHTTP:
    """Already bounded synthetic HTTPResponse; never connects to a socket."""

    def __init__(self, body, headers=(), status=200):
        self.body, self.headers, self.status = body, headers, status
        self.requests = []

    def send(self, request):
        self.requests.append(request)
        return HTTPResponse(self.status, self.headers, json.dumps(self.body).encode())


@pytest.fixture
def rig():
    transport = SyntheticHTTP([BODY])
    credentials = AppDeliveryCredentials(app_id=4, jwt=Secret(JWT), expires_at=1100)
    http = RESTHTTP(
        transport,
        credentials,
        RESTLimits(
            request_seconds=2,
            operation_seconds=8,
            get_retries=0,
            max_requests=2,
            max_pages=2,
        ),
        clock=lambda: 1000,
        monotonic=lambda: 100,
    )
    return transport, http, AppDeliveryReader(http), Cancellation()


def test_read_only_listing_uses_app_jwt_and_bounded_fixed_origin(rig):
    transport, _http, reader, cancellation = rig
    page = reader.list_page(deadline=101, cancellation=cancellation)
    assert page.attempts[0].app_id == 4 and page.attempts[0].guid == GUID
    request = transport.requests[0]
    assert request.method == "GET" and request.body is None and request.timeout == 1
    assert request.url == "https://api.github.com/app/hook/deliveries?per_page=100&page=1"
    assert dict(request.headers)["Authorization"] == "Bearer " + JWT
    assert JWT not in repr(request) and JWT not in repr(reader)


def test_delivery_detail_discards_untrusted_payload_urls_and_secrets(rig):
    transport, _http, reader, cancellation = rig
    transport.body = dict(BODY, request={"payload": {"token": JWT}}, url="https://evil.example")
    result = reader.delivery(attempt_id=10, deadline=101, cancellation=cancellation)
    assert result == DeliveryAttempt(
        4, 10, GUID, 3, 1, 1791892800, 503, False, "pull_request", "synchronize"
    )
    assert JWT not in repr(result) and "evil" not in repr(result)
    assert transport.requests[0].url == "https://api.github.com/app/hook/deliveries/10"


@pytest.mark.parametrize("value", ["10/attempts", -1, True, "https://evil.example"])
def test_untrusted_attempt_identity_cannot_select_route(rig, value):
    transport, _http, reader, cancellation = rig
    with pytest.raises(GitHubAPIError):
        reader.delivery(attempt_id=value, deadline=101, cancellation=cancellation)
    assert transport.requests == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("guid", "../other"),
        ("id", True),
        ("repository_id", "1"),
        ("installation_id", -1),
        ("status_code", 200.0),
        ("redelivery", 1),
        ("event", "secret\n"),
        ("action", "../synchronize"),
        ("delivered_at", "not-a-time"),
    ],
)
def test_untrusted_delivery_metadata_is_rejected(rig, field, value):
    transport, _http, reader, cancellation = rig
    transport.body = [dict(BODY, **{field: value})]
    with pytest.raises((GitHubAPIError, IdentityVerificationError)):
        reader.list_page(deadline=101, cancellation=cancellation)


def test_detail_identity_must_match_request(rig):
    transport, _http, reader, cancellation = rig
    transport.body = dict(BODY, id=11)
    with pytest.raises(GitHubAPIError):
        reader.delivery(attempt_id=10, deadline=101, cancellation=cancellation)


@pytest.mark.parametrize(
    "link",
    [
        '<https://evil.example/app/hook/deliveries?per_page=100&page=2>; rel="next"',
        '<https://api.github.com/app/hook/deliveries/10/attempts?per_page=100&page=2>; rel="next"',
    ],
)
def test_pagination_cannot_select_another_origin_or_route(rig, link):
    transport, _http, reader, cancellation = rig
    transport.headers = (("Link", link),)
    with pytest.raises(GitHubAPIError):
        reader.list_page(deadline=101, cancellation=cancellation)


def test_bounded_pagination_is_returned_as_integer_only(rig):
    transport, _http, reader, cancellation = rig
    transport.headers = (
        ("Link", '<https://api.github.com/app/hook/deliveries?per_page=100&page=2>; rel="next"'),
    )
    assert reader.list_page(deadline=101, cancellation=cancellation).next_page == 2


@pytest.mark.parametrize("reason", ["cancelled", "deadline", "credential_expired"])
def test_no_http_call_after_cancellation_deadline_or_credential_expiry(rig, reason):
    transport, http, reader, cancellation = rig
    if reason == "cancelled":
        cancellation.value = True
    if reason == "credential_expired":
        http.clock = lambda: 1100
    with pytest.raises(GitHubAPIError):
        reader.list_page(deadline=100 if reason == "deadline" else 101, cancellation=cancellation)
    assert transport.requests == []


def test_cancellation_after_transport_returns_rejects_response(rig):
    transport, _http, reader, cancellation = rig
    real = transport.send

    def send(request):
        cancellation.value = True
        return real(request)

    transport.send = send
    with pytest.raises(GitHubAPIError):
        reader.list_page(deadline=101, cancellation=cancellation)


def test_cooperative_transport_overrun_is_rejected_not_claimed_cancelled(rig):
    transport, http, reader, cancellation = rig
    real = transport.send

    def send(request):
        response = real(request)
        http.monotonic = lambda: 102
        return response

    transport.send = send
    with pytest.raises(GitHubAPIError) as error:
        reader.list_page(deadline=101, cancellation=cancellation)
    assert error.value.kind == "budget"


@pytest.mark.parametrize("operation", [copy.copy, copy.deepcopy, pickle.dumps])
def test_administrative_jwt_capability_cannot_be_serialized(rig, operation):
    _transport, http, _reader, _cancellation = rig
    with pytest.raises(TypeError):
        operation(http.credentials)
    assert JWT not in repr(http.credentials)
    with pytest.raises(GitHubAPIError):
        http.credentials.authorization_token(app=False)


def test_reconciliation_is_idempotent_and_attempts_do_not_replace_guid():
    first = DeliveryAttempt(4, 10, GUID, 3, 1, 1000, 503, False, "pull_request", "opened")
    resend = replace(first, attempt_id=11, delivered_at=1001, redelivery=True)
    args = {"app_id": 4, "installation_id": 3, "repository_id": 1}
    assert failed_delivery_candidates((first, resend), **args) == (resend,)
    assert failed_delivery_candidates((resend, first), **args) == (resend,)
    assert failed_delivery_candidates((first, replace(resend, status_code=202)), **args) == ()


def test_other_tenants_and_unsupported_events_never_become_reconciliation_candidates():
    attempt = DeliveryAttempt(4, 10, GUID, 3, 1, 1000, 503, False, "pull_request", "opened")
    args = {"app_id": 4, "installation_id": 3, "repository_id": 1}
    assert failed_delivery_candidates((replace(attempt, installation_id=8),), **args) == ()
    assert failed_delivery_candidates((replace(attempt, event="push"),), **args) == ()
    with pytest.raises(GitHubAPIError):
        failed_delivery_candidates((replace(attempt, app_id=9),), **args)


def test_duplicate_attempts_and_unbounded_reconciliation_are_rejected():
    attempt = DeliveryAttempt(4, 10, GUID, 3, 1, 1000, 503, False, "pull_request", "opened")
    for attempts in ((attempt, attempt), (attempt,) * 1001):
        with pytest.raises(GitHubAPIError):
            failed_delivery_candidates(attempts, app_id=4, installation_id=3, repository_id=1)


def test_context_contract_requires_read_only_permissions_and_supported_object_format():
    context = InstallationContext(
        4,
        3,
        2,
        False,
        "selected",
        (("contents", "read"), ("metadata", "read"), ("pull_requests", "read")),
        1000,
    )
    context.validate()
    RepositoryIdentity(1, 2, False, True, "sha1", 1000).validate()
    with pytest.raises(GitHubAPIError):
        replace(context, permissions=(("contents", "write"),)).validate()
    with pytest.raises(GitHubAPIError):
        RepositoryIdentity(1, 2, False, True, "sha256", 1000).validate()
