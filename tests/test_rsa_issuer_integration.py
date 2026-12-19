"""Actual RSA and native TLS through the existing issuer; simulated trust only."""

from __future__ import annotations

import copy
import json
import pickle
import traceback
from dataclasses import asdict, replace

import pytest

from helm_valuetrace.github_pr import RESTHTTP, GitHubRESTClient, publish_report
from helm_valuetrace.github_pr.client import GitHubAPIError
from helm_valuetrace.github_pr.https_transport import HTTPSTransportError
from helm_valuetrace.github_pr.issuer import CredentialIssuanceError
from helm_valuetrace.github_pr.issuer_models import PUBLISHER_PERMISSIONS
from helm_valuetrace.github_pr.rest_models import HTTPResponse
from tests.credential_fixtures import ISSUED_TOKEN
from tests.rest_fixtures import timestamp
from tests.signing_transport_fixtures import real_issuer_fixture
from tests.test_app_rsa_signing import app_keys as app_keys
from tests.test_github_https_transport import local_certificate as local_certificate
from tests.test_github_pr import BOT
from tests.test_github_pr import fixture as fixture
from tests.test_producer_identity import synthetic_keys as synthetic_keys
from tests.test_trusted_producer_approval import end_to_end as end_to_end


@pytest.fixture
def real_issuance(end_to_end, app_keys, local_certificate):
    trust, grant, producer, data = end_to_end
    artifact = data[2].acquire(data[0], data[1])
    values = real_issuer_fixture(trust, grant, artifact, app_keys[0], local_certificate)
    yield trust, producer, artifact, *values
    values[-1].join()
    values[-2].close()
    data[1].close()


def reject(values):
    _trust, _producer, _artifact, issuer, request, api, *_ = values
    with pytest.raises(CredentialIssuanceError) as caught:
        issuer.issue(request)
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    rendered = "".join(traceback.format_exception(caught.value)) + repr(api.calls)
    assert ISSUED_TOKEN not in rendered and api.expected_app_jwt not in rendered
    assert not any("/issues/" in r.url and r.method != "GET" for r in api.calls)
    return caught.value.code


def test_real_rsa_native_tls_approved_issuer_lease_and_disabled_publisher(real_issuance, caplog):
    trust, producer, artifact, issuer, request, api, _signers, _key, dialer = real_issuance
    lease = issuer.issue(request)
    credentials = lease.for_publisher(request, trust.clock.wall())
    assert credentials.binding.permissions == PUBLISHER_PERMISSIONS
    assert credentials.binding.repository_ids == (request.publication.context.repository_id,)
    assert credentials.binding.installation_id == 41
    assert api.verified_jwts == 5
    assert lease.expires_at == int(trust.clock.wall()) + 120
    assert len([r for r in api.calls if r.method == "POST"]) == 1
    assert all(r.url.startswith("https://api.github.com/") for r in api.calls)
    http = RESTHTTP(issuer.transport, credentials, clock=trust.clock.wall)
    client = GitHubRESTClient(
        http=http,
        policy=request.publication,
        approvals=artifact.approval_provider(producer_provider=producer, clock=trust.clock.wall),
    )
    count = len(api.calls)
    outcome = publish_report(
        artifact.artifact,
        expected_context=request.publication.context,
        bot=BOT,
        artifact_id=51,
        client=client,
        enabled=True,
        now=trust.clock.wall(),
    )
    assert outcome.diagnostic == "LIVE_PUBLICATION_DISABLED" and len(api.calls) == count
    assert not api.comments and not request.publication.writes_enabled
    exposed = repr((lease, credentials, api.calls, dialer.requests)) + caplog.text
    assert ISSUED_TOKEN not in exposed and api.expected_app_jwt not in exposed
    for handle in (lease, credentials):
        for operation in (json.dumps, pickle.dumps, asdict, copy.deepcopy):
            with pytest.raises(TypeError):
                operation(handle)
    lease.close()
    with pytest.raises(GitHubAPIError):
        lease.for_publisher(request, trust.clock.wall())


@pytest.mark.parametrize(
    "kind",
    [
        "app_id",
        "app_slug",
        "installation_id",
        "installation_app",
        "suspended",
        "escalated_token_permissions",
        "missing_permissions",
        "extra_repository",
        "wrong_repository",
        "expired_token",
        "overlong_token",
        "invalid_token",
        "changed_head",
        "changed_attempt",
        "changed_digest",
        "retired_key",
        "signing_failure",
        "missing_approval",
        "stale_approval",
    ],
)
def test_real_signing_integration_rejects_escalation_and_substitution(real_issuance, kind):
    trust, _producer, _artifact, issuer, request, api, signers, key, _dialer = real_issuance
    app = api.documents["/app"]
    installation = api.documents["/app/installations/41"]
    token = api.issuance_response
    if kind == "app_id":
        app["id"] += 1
    elif kind == "app_slug":
        app["slug"] = "evil-app"
    elif kind == "installation_id":
        installation["id"] = 42
    elif kind == "installation_app":
        installation["app_id"] += 1
    elif kind == "suspended":
        installation["suspended_at"] = timestamp(trust.clock.wall())
    elif kind == "escalated_token_permissions":
        token["permissions"]["administration"] = "write"
    elif kind == "missing_permissions":
        token["permissions"].pop("actions")
    elif kind == "extra_repository":
        token["repositories"].append(dict(token["repositories"][0], id=99))
    elif kind == "wrong_repository":
        token["repositories"] = [dict(token["repositories"][0], id=99)]
    elif kind == "expired_token":
        token["expires_at"] = timestamp(trust.clock.wall() - 1)
    elif kind == "overlong_token":
        token["expires_at"] = timestamp(trust.clock.wall() + 3661)
    elif kind == "invalid_token":
        token["token"] = "secret\ninvalid"
    elif kind == "changed_head":
        api.documents[api.root + f"/pulls/{request.publication.context.pull_request}"]["head"][
            "sha"
        ] = "f" * 40
    elif kind == "changed_attempt":
        api.documents[api.root + f"/actions/runs/{request.publication.context.run_id}"][
            "run_attempt"
        ] = 2
    elif kind == "changed_digest":
        api.documents[api.root + "/actions/artifacts/51"]["digest"] = "sha256:" + "f" * 64
    elif kind == "retired_key":
        signers.retire(issuer.identity)
    elif kind == "signing_failure":
        key.close()
    elif kind == "missing_approval":
        issuer.approvals = None
    elif kind == "stale_approval":
        trust.clock.sleep(121)
    reject(real_issuance)


def test_broader_installation_grant_still_requests_and_returns_minimal_token(real_issuance):
    trust, _producer, _artifact, issuer, request, api, *_ = real_issuance
    api.documents["/app/installations/41"]["permissions"]["contents"] = "write"
    lease = issuer.issue(request)
    assert (
        lease.for_publisher(request, trust.clock.wall()).binding.permissions
        == PUBLISHER_PERMISSIONS
    )
    exchanges = [r for r in api.calls if r.method == "POST"]
    assert len(exchanges) == 1
    assert json.loads(exchanges[0].body)["permissions"] == dict(PUBLISHER_PERMISSIONS)
    lease.close()


def test_wrong_app_request_cannot_access_signer_or_https(real_issuance):
    _trust, _producer, _artifact, issuer, request, api, *_ = real_issuance
    request = replace(request, app=replace(request.app, app_id=999))
    with pytest.raises(CredentialIssuanceError):
        issuer.issue(request)
    assert not api.calls


def test_wrong_installation_request_cannot_access_signer_or_https(real_issuance):
    _trust, _producer, _artifact, issuer, request, api, *_ = real_issuance
    with pytest.raises(CredentialIssuanceError):
        issuer.issue(replace(request, installation_id=42))
    assert not api.calls


def test_https_policy_failure_is_not_retried_or_reclassified_as_temporary(real_issuance):
    trust, _producer, _artifact, issuer, request, _api, *_ = real_issuance
    lease = issuer.issue(request)
    calls = []

    class RejectedTLS:
        def send(self, wire):
            calls.append(wire)
            raise HTTPSTransportError("TLS_VERIFICATION_FAILED")

    http = RESTHTTP(
        RejectedTLS(),
        lease.for_publisher(request, trust.clock.wall()),
        clock=trust.clock.wall,
        monotonic=trust.clock.monotonic,
        sleep=trust.clock.sleep,
    )
    with pytest.raises(GitHubAPIError) as caught:
        http.request("GET", "/app", http.new_budget())
    assert caught.value.kind == "invalid_response" and len(calls) == 1
    lease.close()


def test_late_transport_response_cannot_pass_overall_rest_budget(real_issuance):
    trust, _producer, _artifact, issuer, request, _api, *_ = real_issuance
    lease = issuer.issue(request)

    class LateResponse:
        def send(self, _wire):
            trust.clock.sleep(31)
            return HTTPResponse(200, body=b"{}")

    http = RESTHTTP(
        LateResponse(),
        lease.for_publisher(request, trust.clock.wall()),
        clock=trust.clock.wall,
        monotonic=trust.clock.monotonic,
        sleep=trust.clock.sleep,
    )
    with pytest.raises(GitHubAPIError) as caught:
        http.request("GET", "/app", http.new_budget())
    assert caught.value.kind == "budget"
    lease.close()
