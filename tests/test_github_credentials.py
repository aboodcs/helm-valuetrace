"""Adversarial App issuance checks use ONLY synthetic signing and mocked HTTP."""

from __future__ import annotations

import base64
import copy
import json
import pickle
import traceback
from dataclasses import asdict, replace
from unittest.mock import patch

import pytest

from helm_valuetrace.github_pr import (
    RESTHTTP,
    CredentialIssuanceError,
    GitHubAppCredentialIssuer,
    GitHubRESTClient,
    publish_report,
)
from helm_valuetrace.github_pr.artifact import bundle_result
from helm_valuetrace.github_pr.client import GitHubAPIError
from helm_valuetrace.github_pr.issuer_models import (
    PUBLISHER_PERMISSIONS,
    AppJWTClaims,
    IssuerIdentity,
    IssuerLimits,
)
from helm_valuetrace.github_pr.rest_models import HTTPResponse
from tests.credential_fixtures import ISSUED_TOKEN, SIGNING_CANARY, build_issuer
from tests.rest_fixtures import Coordinator, reply, timestamp
from tests.test_github_pr import AFTER, BOT, CANARY, TOKEN
from tests.test_github_pr import fixture as fixture


@pytest.fixture
def issuance(fixture):
    repo, config, result, _ = fixture
    bundle = bundle_result(result, config.context, profile="bubblewrap-v1")
    return repo, bundle, *build_issuer(config.context, bundle.artifact)


def rejected(issuance, code=None):
    _repo, _bundle, issuer, request, api, *_ = issuance
    with pytest.raises(CredentialIssuanceError) as caught:
        issuer.issue(request)
    if code is not None:
        assert caught.value.code == code
    rendered = "".join(traceback.format_exception(caught.type, caught.value, caught.tb))
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    for canary in (ISSUED_TOKEN, SIGNING_CANARY.decode(), CANARY, AFTER, TOKEN):
        assert canary not in rendered + repr(caught.value) + repr(api.calls)
    assert not any("/issues/" in r.url and r.method != "GET" for r in api.calls)
    return caught.value


def minted(api):
    return [r for r in api.calls if r.method == "POST"]


def test_valid_scoped_issuance_actual_git_publisher_create_retry_update(issuance):
    repo, bundle, issuer, request, api, signers, approvals, clock = issuance
    original = repo.fingerprint()
    lease = issuer.issue(request)
    credentials = lease.for_publisher(request, clock.wall())
    assert len(minted(api)) == 1
    assert signers.calls == 1 and approvals.calls == 3
    assert credentials.binding.repository_ids == (request.publication.context.repository_id,)
    assert credentials.binding.permissions == PUBLISHER_PERMISSIONS
    assert credentials.binding.installation_id == request.installation_id
    assert lease.expires_at == int(clock.wall()) + 240
    header, payload = signers.signer.messages[0].decode().split(".")
    assert json.loads(base64.urlsafe_b64decode(header + "=" * (-len(header) % 4))) == {
        "alg": "RS256",
        "typ": "JWT",
    }
    assert json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))) == {
        "iss": str(BOT.app_id),
        "iat": int(clock.wall()) - 60,
        "exp": int(clock.wall()) + 300,
    }
    http = RESTHTTP(
        api, credentials, clock=clock.wall, monotonic=clock.monotonic, sleep=clock.sleep
    )
    disabled = GitHubRESTClient(http=http, policy=request.publication, approvals=approvals)
    call_count = len(api.calls)
    assert (
        publish_report(
            bundle.artifact,
            expected_context=request.publication.context,
            bot=BOT,
            artifact_id=51,
            client=disabled,
            enabled=True,
            now=clock.wall(),
        ).diagnostic
        == "LIVE_PUBLICATION_DISABLED"
    )
    assert len(api.calls) == call_count
    client = GitHubRESTClient(
        http=http,
        policy=replace(request.publication, writes_enabled=True),
        approvals=approvals,
        coordinator=Coordinator(clock),
    )

    def publish():
        return publish_report(
            bundle.artifact,
            expected_context=request.publication.context,
            bot=BOT,
            artifact_id=51,
            client=client,
            enabled=True,
            now=clock.wall(),
        )

    assert publish().status == "created"
    assert publish().status == "unchanged"
    api.comments[1]["body"] = bundle.markdown.split("\n")[0] + "\nold safe report"
    assert publish().status == "updated" and len(api.comments) == 1
    assert repo.fingerprint() == original
    exposed = bundle.artifact + bundle.markdown + repr(lease) + repr(credentials) + repr(api.calls)
    for secret in (
        ISSUED_TOKEN,
        api.expected_app_jwt,
        SIGNING_CANARY.decode(),
        CANARY,
        AFTER,
        TOKEN,
    ):
        assert secret not in exposed


@pytest.mark.parametrize("name", ["approvals", "signers", "transport"])
def test_missing_independent_services_fail_before_signing_or_http(issuance, name):
    _, _, issuer, _, api, signers, *_ = issuance
    setattr(issuer, name, None)
    rejected(issuance, "AUTHORIZATION_REQUIRED")
    assert not api.calls and signers.calls == 0


@pytest.mark.parametrize("bad", [None, {}, "untrusted approval", True])
def test_artifact_metadata_cannot_approve_credentials(issuance, bad):
    _, _, _, _, api, signers, approval, _ = issuance
    approval.receipt = bad
    rejected(issuance, "INVALID_APPROVAL")
    assert not api.calls and signers.calls == 0


@pytest.mark.parametrize(
    "field,value",
    [
        ("verified_at", 0),
        ("verified_at", True),
        ("expires_at", 0),
        ("expires_at", True),
        ("comparison_complete", False),
        ("comparison_complete", 1),
    ],
)
def test_invalid_approval_lifetime_or_incomplete_analysis(issuance, field, value):
    _, _, _, _, api, _, approval, _ = issuance
    approval.receipt = replace(approval.receipt, **{field: value})
    rejected(issuance, "INVALID_APPROVAL")
    assert not api.calls


@pytest.mark.parametrize("offset", [-301, 1])
def test_stale_or_future_approval(issuance, offset):
    _, _, _, _, api, _, approval, clock = issuance
    approval.receipt = replace(approval.receipt, verified_at=int(clock.wall()) + offset)
    rejected(issuance, "INVALID_APPROVAL")
    assert not api.calls


@pytest.mark.parametrize(
    "field,value",
    [
        ("repository_id", 99),
        ("pull_request", 8),
        ("base_sha", "d" * 40),
        ("head_sha", "e" * 40),
        ("workflow_id", 99),
        ("run_id", 99),
        ("run_attempt", 2),
        ("head_repository_id", 99),
        ("owner", "another-owner"),
        ("repository", "other"),
    ],
)
def test_cross_context_grant_substitution(issuance, field, value):
    _, _, _, _, api, _, approval, _ = issuance
    request = approval.receipt.request
    context = replace(request.publication.context, **{field: value})
    approval.receipt = replace(
        approval.receipt,
        request=replace(request, publication=replace(request.publication, context=context)),
    )
    rejected(issuance, "INVALID_APPROVAL")
    assert not api.calls


@pytest.mark.parametrize(
    "field,value",
    [
        ("artifact_id", 52),
        ("workflow_revision", "b" * 40),
        ("isolation_profile", "offline-fixture-v1"),
        ("network_denied", False),
        ("credential_separation", False),
        ("aggregate_cgroups", False),
        ("seccomp", False),
        ("host_isolation", False),
        ("artifact_retention", False),
        ("ephemeral_storage", False),
        ("read_only_mounts", False),
    ],
)
def test_existing_authenticated_receipt_invariants_are_reused(issuance, field, value):
    _, _, _, _, api, _, approval, _ = issuance
    approval.receipt = replace(
        approval.receipt, analysis=replace(approval.receipt.analysis, **{field: value})
    )
    rejected(issuance)
    assert not api.calls


@pytest.mark.parametrize(
    "field,value",
    [
        ("installation_id", 0),
        ("installation_id", True),
        ("repository_ids", (99,)),
        ("repository_ids", (1, 99)),
        ("repository_ids", [1]),
        ("repository_ids", (True,)),
        ("request_id", "artifact says approved"),
        ("permissions", (("contents", "write"),)),
        ("permissions", (("issues", "write"),)),
        ("permissions", ()),
    ],
)
def test_invalid_requests_and_permission_escalation(issuance, field, value):
    data = list(issuance)
    data[3] = replace(data[3], **{field: value})
    rejected(tuple(data))
    assert not data[4].calls


@pytest.mark.parametrize("field,value", [("app_id", True), ("app_id", 0), ("slug", "../app")])
def test_app_identity_strict_validation(issuance, field, value):
    data = list(issuance)
    data[3] = replace(data[3], app=replace(data[3].app, **{field: value}))
    rejected(tuple(data))
    assert not data[4].calls


@pytest.mark.parametrize("algorithm", ["none", "HS256", "RS512", "rs256", None])
def test_wrong_signing_algorithm_is_rejected_without_http(issuance, algorithm):
    _, _, _, _, api, signers, *_ = issuance
    signers.signer.algorithm = algorithm
    rejected(issuance, "INVALID_SIGNER")
    assert not api.calls


def test_wrong_signer_identity_and_unavailable_signer(issuance):
    _, _, _, _, api, signers, *_ = issuance
    with patch.object(signers, "obtain", return_value=signers.signer):
        signers.signer.identity = IssuerIdentity("other-service", BOT.app_id, "other-key")
        rejected(issuance, "INVALID_SIGNER")
    with patch.object(signers, "obtain", side_effect=RuntimeError(SIGNING_CANARY.decode())):
        rejected(issuance, "SIGNER_UNAVAILABLE")
    assert not api.calls


@pytest.mark.parametrize("signature", [None, b"", b"x" * 16385, "wrong-type"])
def test_malformed_signing_output(issuance, signature):
    _, _, _, _, api, signers, *_ = issuance
    with patch.object(signers.signer, "sign", return_value=signature):
        rejected(issuance, "INVALID_SIGNER")
    assert not api.calls


def test_signature_verification_is_required(issuance):
    _, _, _, _, api, signers, *_ = issuance
    with patch.object(signers.signer, "verify", return_value=False):
        rejected(issuance, "INVALID_SIGNER")
    assert not api.calls


@pytest.mark.parametrize(
    "claims",
    [
        AppJWTClaims("456", 1_799_999_940, 1_799_999_999),
        AppJWTClaims("999", 1_799_999_940, 1_800_000_300),
        AppJWTClaims("456", 1_800_000_001, 1_800_000_300),
        AppJWTClaims("456", 1_799_999_939, 1_800_000_300),
        AppJWTClaims("456", 1_799_999_940, 1_800_000_541),
        AppJWTClaims("456", True, 1_800_000_300),
    ],
)
def test_expired_or_invalid_jwt_claims(claims):
    with pytest.raises(GitHubAPIError):
        claims.validate(456, 1_800_000_000, 60)


@pytest.mark.parametrize(
    "route,field,value",
    [
        ("/app", "id", 999),
        ("/app", "slug", "other-app"),
        ("/app/installations/41", "id", 99),
        ("/app/installations/41", "app_id", 999),
        ("/app/installations/41", "suspended_at", "2027-01-01T00:00:00Z"),
        ("/users/valuetrace%5Bbot%5D", "id", 999),
    ],
)
def test_changed_app_installation_or_bot(issuance, route, field, value):
    _, _, _, _, api, *_ = issuance
    api.documents[route][field] = value
    rejected(issuance)
    if route != "/users/valuetrace%5Bbot%5D":
        assert not minted(api)


@pytest.mark.parametrize(
    "name,level", [("contents", "none"), ("actions", None), ("pull_requests", "read")]
)
def test_installation_lost_permissions_before_issuance(issuance, name, level):
    _, _, _, _, api, *_ = issuance
    api.documents["/app/installations/41"]["permissions"][name] = level
    rejected(issuance, "TOKEN_SCOPE_MISMATCH")
    assert not minted(api)


@pytest.mark.parametrize(
    "name,level",
    [
        ("contents", "write"),
        ("actions", "write"),
        ("issues", "write"),
        ("metadata", "write"),
        ("pull_requests", "read"),
    ],
)
def test_token_scope_escalation_or_missing_permissions(issuance, name, level):
    _, _, _, _, api, *_ = issuance
    api.issuance_response["permissions"][name] = level
    rejected(issuance, "TOKEN_SCOPE_MISMATCH")
    assert len(minted(api)) == 1


@pytest.mark.parametrize("offset", [-1, 0, 60, 3661])
def test_expired_near_expiry_or_unexpected_long_token(issuance, offset):
    _, _, _, _, api, _, _, clock = issuance
    api.issuance_response["expires_at"] = timestamp(clock.wall() + offset)
    rejected(issuance, "TOKEN_EXPIRATION_INVALID")


@pytest.mark.parametrize(
    "field,value",
    [
        ("token", ""),
        ("token", "TOKEN\r\ninjection"),
        ("token", True),
        ("expires_at", "tomorrow"),
        ("permissions", []),
        ("repositories", []),
        ("repositories", [{}]),
        ("repositories", None),
    ],
)
def test_malformed_token_response_is_safe(issuance, field, value):
    _, _, _, _, api, *_ = issuance
    api.issuance_response[field] = value
    rejected(issuance)


def test_repository_mismatch_even_when_name_is_identical(issuance):
    _, _, _, _, api, *_ = issuance
    api.issuance_response["repositories"][0] = {
        **api.issuance_response["repositories"][0],
        "id": 99,
    }
    rejected(issuance)


def test_actual_token_scope_is_verified_independently_from_mint_response(issuance):
    _, _, _, _, api, *_ = issuance
    api.documents["/installation/repositories"]["total_count"] = 2
    rejected(issuance)


def test_metadata_read_and_arbitrary_token_length_prefix(issuance):
    _, _, issuer, request, api, _, _, clock = issuance
    api.expected_token = "unusual-prefix-" + "x" * 8192
    api.issuance_response["token"] = api.expected_token
    api.issuance_response["permissions"]["metadata"] = "read"
    lease = issuer.issue(request)
    assert lease.for_publisher(request, clock.wall()).binding.permissions == PUBLISHER_PERMISSIONS
    assert api.expected_token not in repr(lease) + repr(api.calls)


@pytest.mark.parametrize(
    "status,kind",
    [
        (401, "UNAUTHORIZED"),
        (403, "PERMISSION"),
        (404, "NOT_FOUND"),
        (409, "CONFLICT"),
        (422, "VALIDATION"),
        (429, "RATE_LIMIT"),
        (500, "TEMPORARY"),
    ],
)
def test_mint_failures_have_single_attempt_and_safe_error(issuance, status, kind):
    _, _, _, _, api, *_ = issuance
    api.faults[("POST", "/app/installations/41/access_tokens")] = [
        reply({"message": ISSUED_TOKEN + TOKEN}, status)
    ]
    rejected(issuance, "GITHUB_" + kind)
    assert len(minted(api)) == 1


def test_ambiguous_mint_timeout_is_not_retried(issuance):
    _, _, _, _, api, *_ = issuance
    api.faults[("POST", "/app/installations/41/access_tokens")] = [TimeoutError(ISSUED_TOKEN)]
    rejected(issuance, "GITHUB_TIMEOUT")
    assert len(minted(api)) == 1


def test_get_retry_is_bounded_and_retry_after_survives_safely(issuance):
    _, _, issuer, request, api, _, _, clock = issuance
    api.faults[("GET", "/app")] = [reply({"message": TOKEN}, 503)]
    assert issuer.issue(request)
    assert clock.elapsed == 0.1
    assert len([r for r in api.calls if r.url == "https://api.github.com/app"]) == 3
    api.faults[("POST", "/app/installations/41/access_tokens")] = [
        reply({"message": TOKEN}, 429, (("Retry-After", "120"),))
    ]
    assert rejected(issuance, "GITHUB_RATE_LIMIT").retry_after_seconds == 120


@pytest.mark.parametrize(
    "response",
    [
        HTTPResponse(201, (), b"[]"),
        HTTPResponse(201, (), b'{"token":'),
        HTTPResponse(201, (), b'{"token":"x","token":"y"}'),
        HTTPResponse(201, (), b"x" * (512 * 1024 + 1)),
    ],
)
def test_invalid_http_json_and_oversized_response(issuance, response):
    _, _, _, _, api, *_ = issuance
    api.overrides[("POST", "/app/installations/41/access_tokens")] = response
    rejected(issuance, "GITHUB_INVALID_RESPONSE")


def test_approval_changed_immediately_before_minting_is_rejected(issuance):
    _, _, _, _, api, _, approval, _ = issuance
    original = approval.authorize

    def revoke(request, issuer):
        value = original(request, issuer)
        return value if approval.calls == 1 else replace(value, comparison_complete=False)

    with patch.object(approval, "authorize", side_effect=revoke):
        rejected(issuance, "INVALID_APPROVAL")
    assert not minted(api)


def test_approval_changed_after_issuance_discards_credential(issuance):
    _, _, _, _, api, _, approval, _ = issuance
    original = approval.authorize

    def change(request, issuer):
        value = original(request, issuer)
        return value if approval.calls < 3 else replace(value, expires_at=value.expires_at - 1)

    with patch.object(approval, "authorize", side_effect=change):
        rejected(issuance, "AUTHORIZATION_CHANGED")
    assert len(minted(api)) == 1


def test_force_push_and_stale_run_fail_before_handoff(issuance):
    _, _, _, request, api, *_ = issuance
    pull = api.documents[api.root + "/pulls/7"]
    pull["head"]["sha"] = "d" * 40
    rejected(issuance, "CONTEXT_MISMATCH")
    pull["head"]["sha"] = request.publication.context.head_sha
    api.documents[api.root + "/actions/runs/33"]["run_attempt"] = 2
    rejected(issuance)


@pytest.mark.parametrize(
    "field,value", [("expired", True), ("id", 99), ("digest", "sha256:" + "b" * 64)]
)
def test_artifact_metadata_cannot_override_trusted_approval(issuance, field, value):
    _, _, _, _, api, *_ = issuance
    api.documents[api.root + "/actions/artifacts/51"][field] = value
    rejected(issuance)


def test_fork_approval_never_expands_token_scope(issuance):
    _, bundle, _, request, _, _, _, _ = issuance
    context = replace(request.publication.context, head_repository_id=99)
    artifact = json.loads(bundle.artifact)
    artifact["context"]["head_repository_id"] = 99
    issuer, request, api, *_ = build_issuer(context, json.dumps(artifact))
    assert issuer.issue(request)
    assert json.loads(minted(api)[0].body)["repository_ids"] == [context.repository_id]


def test_credential_cannot_be_rebound_to_another_pr_installation_or_request(issuance):
    _, _, issuer, request, api, _, _, clock = issuance
    lease = issuer.issue(request)
    for changed in (
        replace(request, installation_id=99),
        replace(request, request_id="2" * 32),
        replace(
            request,
            publication=replace(
                request.publication, context=replace(request.publication.context, pull_request=8)
            ),
        ),
    ):
        with pytest.raises(GitHubAPIError):
            lease.for_publisher(changed, clock.wall())
    credentials = lease.for_publisher(request, clock.wall())
    with pytest.raises(GitHubAPIError):
        GitHubRESTClient(
            http=RESTHTTP(api, credentials, clock=clock.wall),
            policy=replace(
                request.publication, context=replace(request.publication.context, pull_request=8)
            ),
        )


def test_expiry_near_expiry_and_close_do_not_implicitly_renew(issuance):
    _, _, issuer, request, api, _, _, clock = issuance
    lease = issuer.issue(request)
    credentials = lease.for_publisher(request, clock.wall())
    clock.elapsed = 240
    for operation in (
        lambda: lease.for_publisher(request, clock.wall()),
        lambda: credentials.validate(clock.wall()),
    ):
        with pytest.raises(GitHubAPIError):
            operation()
    assert len(minted(api)) == 1
    lease.close()
    with pytest.raises(GitHubAPIError):
        lease.for_publisher(request, clock.now)


def test_grant_expiry_also_invalidates_already_handed_off_credentials(issuance):
    _, _, issuer, request, _, _, approval, clock = issuance
    approval.receipt = replace(approval.receipt, expires_at=int(clock.wall()) + 90)
    lease = issuer.issue(request)
    credentials = lease.for_publisher(request, clock.wall())
    clock.elapsed = 90
    with pytest.raises(GitHubAPIError):
        credentials.validate(clock.wall())


def test_tokens_never_appear_in_repr_serialization_exceptions_or_logs(issuance, caplog, capsys):
    _, _, issuer, request, api, _, _, clock = issuance
    lease = issuer.issue(request)
    credentials = lease.for_publisher(request, clock.wall())
    for operation in (
        lambda: asdict(credentials),
        lambda: pickle.dumps(credentials),
        lambda: copy.deepcopy(credentials),
        lambda: json.dumps(credentials),
        lambda: pickle.dumps(lease),
    ):
        with pytest.raises(TypeError) as caught:
            operation()
        assert ISSUED_TOKEN not in str(caught.value)
    captured = capsys.readouterr()
    exposed = (
        repr(credentials)
        + repr(lease)
        + repr(api.calls)
        + caplog.text
        + captured.out
        + captured.err
    )
    for secret in (ISSUED_TOKEN, api.expected_app_jwt, SIGNING_CANARY.decode()):
        assert secret not in exposed


def test_trusted_provider_exceptions_and_deadlines_are_safe(issuance):
    _, _, _issuer, _, api, signers, approval, clock = issuance
    with patch.object(approval, "authorize", side_effect=RuntimeError(ISSUED_TOKEN)):
        rejected(issuance, "ISSUANCE_FAILED")
    original = signers.obtain

    def slow(identity):
        clock.elapsed = 31
        return original(identity)

    with patch.object(signers, "obtain", side_effect=slow):
        rejected(issuance, "GITHUB_BUDGET")
    assert not api.calls


@pytest.mark.parametrize(
    "field,value",
    [
        ("jwt_seconds", 600),
        ("jwt_seconds", True),
        ("jwt_backdate_seconds", 61),
        ("safety_margin_seconds", 300),
        ("token_seconds", 7200),
        ("approval_seconds", 600),
    ],
)
def test_invalid_issuer_limits(field, value):
    with pytest.raises(GitHubAPIError):
        replace(IssuerLimits(), **{field: value}).validate()


def test_analysis_cannot_acquire_credentials_from_environment(issuance, monkeypatch):
    _, _, _, request, api, *_ = issuance
    monkeypatch.setenv("GITHUB_TOKEN", ISSUED_TOKEN)
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", SIGNING_CANARY.decode())
    issuer = GitHubAppCredentialIssuer(identity=IssuerIdentity("issuer", BOT.app_id, "key"))
    with pytest.raises(CredentialIssuanceError, match="AUTHORIZATION_REQUIRED"):
        issuer.issue(request)
    assert not api.calls


def test_storage_injection_requires_ephemeral_boundary(issuance):
    _, _, issuer, _, _, *_ = issuance

    class Persistent:
        ephemeral = False

    with pytest.raises(GitHubAPIError):
        GitHubAppCredentialIssuer(identity=issuer.identity, storage=Persistent())


@pytest.mark.parametrize("field,value", [("request_id", "2" * 32), ("installation_id", 99)])
def test_approval_cannot_substitute_request_or_installation(issuance, field, value):
    _, _, _, _, api, _, approval, _ = issuance
    approval.receipt = replace(
        approval.receipt, request=replace(approval.receipt.request, **{field: value})
    )
    rejected(issuance, "INVALID_APPROVAL")
    assert not api.calls


def test_approval_requires_pinned_issuer_identity(issuance):
    _, _, _, _, api, _, approval, _ = issuance
    approval.receipt = replace(
        approval.receipt, issuer=IssuerIdentity("other-service", BOT.app_id, "other-key")
    )
    rejected(issuance, "INVALID_APPROVAL")
    assert not api.calls


def test_permission_loss_after_mint_discards_token(issuance):
    _, _, _, _, api, *_ = issuance

    def revoke_after_mint(_request):
        api.documents["/app/installations/41"]["permissions"]["pull_requests"] = "read"
        return reply(api.issuance_response, 201)

    api.overrides[("POST", "/app/installations/41/access_tokens")] = revoke_after_mint
    rejected(issuance, "TOKEN_SCOPE_MISMATCH")
    assert len(minted(api)) == 1


def test_signing_exception_has_no_secret_bearing_chain(issuance):
    _, _, _, _, api, signers, *_ = issuance
    with patch.object(signers.signer, "sign", side_effect=RuntimeError(SIGNING_CANARY.decode())):
        rejected(issuance, "ISSUANCE_FAILED")
    assert not api.calls


def test_explicit_renewal_requires_new_approval_and_retains_scope(issuance):
    _, _, issuer, request, api, _, approval, clock = issuance
    lease = issuer.issue(request)
    old = lease.for_publisher(request, clock.wall())
    clock.elapsed = 301
    with pytest.raises(GitHubAPIError):
        old.validate(clock.wall())
    rejected(issuance, "INVALID_APPROVAL")
    assert len(minted(api)) == 1
    renewed_request = replace(request, request_id="2" * 32)
    approval.receipt = replace(
        approval.receipt,
        request=renewed_request,
        verified_at=int(clock.wall()),
        expires_at=int(clock.wall()) + 300,
    )
    renewed = issuer.issue(renewed_request).for_publisher(renewed_request, clock.wall())
    assert len(minted(api)) == 2
    assert renewed.binding.repository_ids == old.binding.repository_ids
    assert renewed.binding.permissions == old.binding.permissions


def test_ephemeral_storage_injection_receives_only_protected_credentials(issuance):
    from helm_valuetrace.github_pr.issuer_models import EphemeralHandoff

    _, _, issuer, request, _, _, _, clock = issuance
    storage = EphemeralHandoff()
    with patch.object(storage, "hold", wraps=storage.hold) as hold:
        issuer.storage = storage
        lease = issuer.issue(request)
        assert hold.call_count == 1
        assert ISSUED_TOKEN not in repr(hold.call_args)
        assert lease.for_publisher(request, clock.wall()) is hold.call_args.args[0]


def test_slow_storage_cannot_return_success_after_deadline(issuance):
    _, _, issuer, _, _, _, _, clock = issuance
    original = issuer.storage.hold

    def slow(*args):
        lease = original(*args)
        clock.elapsed = 31
        return lease

    with patch.object(issuer.storage, "hold", side_effect=slow):
        rejected(issuance, "GITHUB_BUDGET")


def test_actual_incomplete_analysis_never_issues_a_token(issuance):
    from helm_valuetrace.git_analysis.report import failure
    from helm_valuetrace.snapshot_analysis import AnalysisOutcome

    _, _, _, request, _, _, _, _ = issuance
    incomplete = bundle_result(
        failure(AnalysisOutcome.RESOURCE_LIMIT, "INPUT_BYTES_LIMIT"),
        request.publication.context,
        profile="bubblewrap-v1",
    )
    issuer, request, api, signers, *_ = build_issuer(
        request.publication.context, incomplete.artifact
    )
    with pytest.raises(CredentialIssuanceError, match="INVALID_APPROVAL"):
        issuer.issue(request)
    assert not api.calls and signers.calls == 0
