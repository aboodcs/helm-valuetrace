"""Synthetic signed bodies and trusted-provider fakes; no real GitHub evidence."""

from __future__ import annotations

import hashlib
import hmac
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, asdict, replace
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from helm_valuetrace.github_pr.app_ingress import (
    READ_PERMISSIONS,
    AppAnalysisRequest,
    AppIngressPolicy,
    AppPRObservation,
    GitHubAppIngress,
    RequestedPR,
)
from helm_valuetrace.github_pr.producer_identity.errors import IdentityVerificationError
from helm_valuetrace.github_pr.producer_identity.provider_contracts import ProviderPrincipal
from helm_valuetrace.github_pr.producer_identity.replay import SQLiteReplayStore
from helm_valuetrace.github_pr.publisher import publish_report
from helm_valuetrace.github_pr.secrets import Secret

SECRET = "SYNTHETIC_WEBHOOK_SECRET_28cab35bf9919b7d"
CANARY = "UNTRUSTED_PAYLOAD_SECRET_17ab97dc"
DELIVERY = "11111111-2222-4333-8444-555555555555"
OTHER_DELIVERY = "11111111-2222-4333-8444-666666666666"
NOW = 1_800_000_000


def payload(*, fork=False, private=False):
    base_repo = {"id": 1, "owner": {"id": 2}, "private": private}
    head_repo = {"id": 8 if fork else 1, "owner": {"id": 9 if fork else 2}, "private": private}
    return {
        "action": "synchronize",
        "number": 7,
        "installation": {"id": 3},
        "repository": base_repo,
        "pull_request": {
            "id": 77,
            "number": 7,
            "state": "open",
            "title": CANARY,
            "updated_at": datetime.fromtimestamp(NOW, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "base": {"sha": "a" * 40, "repo": base_repo},
            "head": {"sha": "b" * 40, "repo": head_repo, "ref": "untrusted-branch"},
            "html_url": "https://attacker.invalid/" + CANARY,
        },
    }


def raw(document):
    return json.dumps(document).encode("utf-8")


def signature(body, secret=SECRET):
    return "sha256=" + hmac.new(secret.encode("ascii"), body, hashlib.sha256).hexdigest()


def requested(document):
    pr = document["pull_request"]
    return RequestedPR(
        pr["number"],
        pr["id"],
        pr["base"]["sha"],
        pr["head"]["sha"],
        pr["head"]["repo"]["id"],
        pr["head"]["repo"]["owner"]["id"],
        document["repository"]["private"],
        pr["head"]["repo"]["private"],
        int(datetime.fromisoformat(pr["updated_at"].replace("Z", "+00:00")).timestamp()),
    )


class Provider:
    """External authenticated-service boundary fake, never a worker assertion."""

    def __init__(self, document):
        self.calls = []
        self.observation = AppPRObservation(
            4, 3, 1, 2, requested(document), NOW, True, False, True, READ_PERMISSIONS
        )
        self.error = None

    def current(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.observation


@pytest.fixture
def ingress(tmp_path):
    state = tmp_path / "private-state"
    state.mkdir(mode=0o700)
    store = SQLiteReplayStore(state / "replay.sqlite3")
    document = payload()
    provider = Provider(document)
    policy = AppIngressPolicy(4, 3, 1, 2, "app-analysis-v1")
    options = {
        "policy": policy,
        "secret": Secret(SECRET),
        "contexts": provider,
        "replay": store,
        "principal": ProviderPrincipal("app-ingress"),
        "clock": lambda: NOW,
        "monotonic": lambda: 0.0,
    }
    return GitHubAppIngress(**options), document, provider, options


def receive(ingress, document, **kwargs):
    body = raw(document)
    return ingress.receive(
        body,
        **{"signature": signature(body), "event": "pull_request", "delivery_id": DELIVERY} | kwargs,
    )


def rejected(call, code=None):
    with pytest.raises(IdentityVerificationError) as failure:
        call()
    if code:
        assert failure.value.code == code
    assert failure.value.__context__ is None and failure.value.__cause__ is None
    assert CANARY not in str(failure.value) + repr(failure.value)
    assert SECRET not in str(failure.value) + repr(failure.value)
    return failure.value.code


@pytest.mark.parametrize("action", ["opened", "synchronize", "reopened"])
def test_valid_exact_raw_hmac_and_read_only_request(ingress, action):
    service, document, provider, _options = ingress
    document["action"] = action
    body = raw(document) + b"\n  "
    with patch("hmac.compare_digest", wraps=hmac.compare_digest) as comparison:
        result = service.receive(
            body, signature=signature(body), event="pull_request", delivery_id=DELIVERY
        )
    comparison.assert_called_once()
    assert type(result) is AppAnalysisRequest
    result.validate()
    assert result.context == requested(document)
    assert result.body_sha256 == hashlib.sha256(body).hexdigest()
    assert result.requires_api_revalidation is True and result.expires_at == NOW + 60
    assert result.analysis_policy_version == "app-analysis-v1"
    assert len(provider.calls) == 1 and provider.calls[0]["deadline"] == 3.0
    assert provider.calls[0]["principal"] == ProviderPrincipal("app-ingress")
    with pytest.raises(FrozenInstanceError):
        result.expires_at = NOW + 999


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "",
        "sha1=" + "a" * 40,
        "sha256=" + "a" * 64,
        "sha256=" + "A" * 64,
        "sha256=" + CANARY,
        b"signature",
    ],
)
def test_bad_signature_never_reaches_provider(ingress, bad):
    service, document, provider, _ = ingress
    rejected(lambda: receive(service, document, signature=bad), "INVALID_SIGNATURE")
    assert not provider.calls


@pytest.mark.parametrize("secret", [None, "not-an-opaque-secret", Secret("short")])
def test_missing_or_weak_configuration_is_rejected(ingress, secret):
    options = ingress[3] | {"secret": secret}
    rejected(lambda: GitHubAppIngress(**options), "INVALID_POLICY")


def test_modified_raw_body_and_wrong_secret_fail_before_api(ingress):
    service, document, provider, _ = ingress
    body = raw(document)
    rejected(
        lambda: service.receive(
            body + b" ", signature=signature(body), event="pull_request", delivery_id=DELIVERY
        ),
        "INVALID_SIGNATURE",
    )
    rejected(
        lambda: receive(service, document, signature=signature(body, SECRET + "WRONG")),
        "INVALID_SIGNATURE",
    )
    assert not provider.calls


@pytest.mark.parametrize("body", [b"", b"a" * (256 * 1024 + 1), bytearray(b"{}"), "{}"])
def test_body_bounds_apply_before_hmac_or_provider(ingress, body):
    service, _document, provider, _ = ingress
    rejected(
        lambda: service.receive(body, signature="bad", event="pull_request", delivery_id=DELIVERY),
        "INVALID_CLAIMS",
    )
    assert not provider.calls


@pytest.mark.parametrize("event", ["push", "issues", "ping", "pull_request_target", None])
def test_unsupported_header_events_do_not_select_a_provider(ingress, event):
    service, document, provider, _ = ingress
    rejected(lambda: receive(service, document, event=event), "INVALID_CLAIMS")
    assert not provider.calls


@pytest.mark.parametrize("action", ["closed", "edited", "labeled", "unknown", None])
def test_unsupported_actions_are_rejected(ingress, action):
    service, document, provider, _ = ingress
    document["action"] = action
    rejected(lambda: receive(service, document), "INVALID_CLAIMS")
    assert not provider.calls


@pytest.mark.parametrize(
    "path,value",
    [
        (("installation", "id"), 99),
        (("repository", "id"), 99),
        (("repository", "owner", "id"), 99),
        (("number",), 8),
        (("pull_request", "number"), True),
        (("pull_request", "id"), True),
        (("pull_request", "base", "sha"), "bad"),
        (("pull_request", "head", "sha"), "BAD"),
        (("pull_request", "head", "repo"), None),
        (("repository", "private"), 1),
        (("pull_request", "state"), "closed"),
    ],
)
def test_invalid_and_conflicting_event_identity(ingress, path, value):
    service, document, provider, _ = ingress
    parent = document
    for key in path[:-1]:
        parent = parent[key]
    parent[path[-1]] = value
    rejected(lambda: receive(service, document))
    assert not provider.calls


@pytest.mark.parametrize(
    "body",
    [
        b'{"action":"opened","action":"synchronize"}',
        b"\xff" + CANARY.encode(),
        b"[]",
        b'{"n":NaN}',
        b"[" * 1100 + b"]" * 1100,
    ],
)
def test_ambiguous_or_unsupported_json_is_sanitized(ingress, body):
    service, _, provider, _ = ingress
    rejected(
        lambda: service.receive(
            body, signature=signature(body), event="pull_request", delivery_id=DELIVERY
        )
    )
    assert not provider.calls


@pytest.mark.parametrize(
    "field,value",
    [
        ("app_id", 99),
        ("installation_id", 99),
        ("repository_id", 99),
        ("owner_id", 99),
        ("repository_selected", False),
        ("repository_selected", 1),
        ("installation_suspended", True),
        ("pull_request_open", False),
        ("permissions", (("contents", "write"), ("pull_requests", "read"))),
        ("permissions", (("contents", "read"), ("pull_requests", "read"), ("actions", "read"))),
    ],
)
def test_authenticated_observation_must_match_enrollment(ingress, field, value):
    service, document, provider, _ = ingress
    provider.observation = replace(provider.observation, **{field: value})
    rejected(lambda: receive(service, document), "INVALID_SCOPE")


@pytest.mark.parametrize(
    "field,value",
    [
        ("pull_request", 8),
        ("pull_request_id", 78),
        ("base_sha", "c" * 40),
        ("head_sha", "d" * 40),
        ("head_repository_id", 9),
        ("head_owner_id", 9),
        ("repository_private", True),
        ("updated_at", NOW - 1),
    ],
)
def test_forged_pr_force_push_and_stale_base_denied(ingress, field, value):
    service, document, provider, _ = ingress
    provider.observation = replace(
        provider.observation, context=replace(provider.observation.context, **{field: value})
    )
    rejected(lambda: receive(service, document), "STALE_CONTEXT")


@pytest.mark.parametrize("field,value", [("observed_at", NOW - 31), ("observed_at", NOW + 1)])
def test_stale_or_future_api_observations_denied(ingress, field, value):
    service, document, provider, _ = ingress
    provider.observation = replace(provider.observation, **{field: value})
    rejected(lambda: receive(service, document), "STALE_CONTEXT")


@pytest.mark.parametrize("when", [NOW - 901, NOW + 1])
def test_stale_or_future_event_denied_before_api(ingress, when):
    service, document, provider, _ = ingress
    document["pull_request"]["updated_at"] = datetime.fromtimestamp(when, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    rejected(lambda: receive(service, document), "STALE_CONTEXT")
    assert not provider.calls


@pytest.mark.parametrize("fork,private", [(True, False), (False, True), (True, True)])
def test_fork_and_private_source_require_explicit_opt_in_and_current_api(ingress, fork, private):
    _, _, provider, options = ingress
    document = payload(fork=fork, private=private)
    provider.observation = Provider(document).observation
    restricted = GitHubAppIngress(**options)
    rejected(lambda: receive(restricted, document), "INVALID_SCOPE")
    assert not provider.calls
    allowed = GitHubAppIngress(
        **(
            options
            | {"policy": replace(options["policy"], allow_forks=fork, allow_private=private)}
        )
    )
    result = receive(allowed, document)
    assert result.context == requested(document)
    assert len(provider.calls) == 1


def test_delivery_and_body_replay_survive_restart_and_header_substitution(ingress, tmp_path):
    service, document, _, options = ingress
    receive(service, document)
    rejected(lambda: receive(service, document), "REPLAY")
    # Delivery headers are not in the HMAC: same signed bytes with a new UUID deny.
    restarted = GitHubAppIngress(
        **(options | {"replay": SQLiteReplayStore(tmp_path / "private-state" / "replay.sqlite3")})
    )
    rejected(lambda: receive(restarted, document, delivery_id=OTHER_DELIVERY), "REPLAY")
    document["pull_request"]["title"] = "different signed content"
    rejected(lambda: receive(restarted, document), "REPLAY")


def test_concurrent_duplicate_has_only_one_handoff(ingress):
    service, document, _, _ = ingress

    def attempt(_):
        try:
            return receive(service, document)
        except IdentityVerificationError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=4) as threads:
        outcomes = list(threads.map(attempt, range(4)))
    assert sum(type(r) is AppAnalysisRequest for r in outcomes) == 1
    assert outcomes.count("REPLAY") == 3


@pytest.mark.parametrize(
    "error,code",
    [
        (RuntimeError(CANARY + SECRET), "PROVIDER_UNAVAILABLE"),
        (TimeoutError(CANARY), "PROVIDER_TIMEOUT"),
    ],
)
def test_outage_and_timeout_are_sanitized_and_do_not_fallback(ingress, error, code, caplog, capsys):
    service, document, provider, _ = ingress
    provider.error = error
    rejected(lambda: receive(service, document), code)
    assert caplog.text == "" and capsys.readouterr().out == ""


def test_provider_over_deadline_denied(ingress):
    _, document, provider, options = ingress
    ticks = iter([0.0, 0.0, 4.0])
    service = GitHubAppIngress(**(options | {"monotonic": lambda: next(ticks)}))
    rejected(lambda: receive(service, document), "PROVIDER_TIMEOUT")
    assert provider.calls


@pytest.mark.parametrize(
    "missing,code", [("contexts", "PROVIDER_UNAVAILABLE"), ("replay", "REPLAY_UNAVAILABLE")]
)
def test_missing_provider_or_replay_denies(ingress, missing, code):
    _, document, _, options = ingress
    service = GitHubAppIngress(**(options | {missing: None}))
    rejected(lambda: receive(service, document), code)


def test_credential_free_handoff_never_executes_a_worker_or_issuer(ingress, capsys, caplog):
    service, document, _, _ = ingress
    with (
        patch("helm_valuetrace.github_pr.analysis.analyze_pull_request") as worker,
        patch("helm_valuetrace.github_pr.issuer.GitHubAppCredentialIssuer.issue") as issuer,
    ):
        result = receive(service, document)
    worker.assert_not_called()
    issuer.assert_not_called()
    encoded = json.dumps(asdict(result))
    for value in (SECRET, CANARY, "attacker.invalid", "untrusted-branch"):
        assert value not in encoded + repr(result) + repr(service) + caplog.text
    for name in (
        "workflow_id",
        "run_id",
        "run_attempt",
        "artifact_id",
        "oidc",
        "signer",
        "credentials",
        "token",
        "provider",
        "path",
        "url",
    ):
        assert name not in asdict(result)
    assert capsys.readouterr().out == ""


def test_app_handoff_is_not_report_or_publication_authority(ingress):
    service, document, _, _ = ingress
    request = receive(service, document)

    class ForbiddenClient:
        def authenticated_bot(self):
            pytest.fail("Publisher contacted a client")

    result = publish_report(
        json.dumps(asdict(request)),
        expected_context=None,
        bot=None,
        artifact_id=0,
        client=ForbiddenClient(),
        enabled=True,
    )
    assert result.diagnostic == "LIVE_PUBLICATION_DISABLED"


def test_request_cannot_disable_revalidation_or_add_actions_profile(ingress):
    service, document, _, _ = ingress
    request = receive(service, document)
    rejected(lambda: replace(request, requires_api_revalidation=False).validate())
    rejected(lambda: replace(request, producer_profile="github-actions").validate())


@pytest.mark.parametrize(
    "delivery", [None, "", CANARY, "not-a-uuid", "ABCDEF01-2222-4333-8444-555555555555"]
)
def test_unsupported_delivery_shape_is_bounded(ingress, delivery):
    service, document, provider, _ = ingress
    rejected(lambda: receive(service, document, delivery_id=delivery), "INVALID_CLAIMS")
    assert not provider.calls


def test_partial_replay_reservation_and_capacity_never_create_a_handoff(ingress, tmp_path):
    _, document, _, options = ingress
    parent = tmp_path / "capacity-state"
    parent.mkdir(mode=0o700)
    replay = SQLiteReplayStore(parent / "state.sqlite3", capacity=1)
    service = GitHubAppIngress(**(options | {"replay": replay}))
    # Body reservation succeeds, delivery reservation exhausts capacity: fail closed.
    rejected(lambda: receive(service, document), "REPLAY_UNAVAILABLE")
    rejected(lambda: receive(service, document), "REPLAY")


def test_clock_rollback_never_releases_existing_replay_reservations(ingress):
    service, document, provider, options = ingress
    receive(service, document)
    document["pull_request"]["updated_at"] = datetime.fromtimestamp(NOW - 1, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    provider.observation = replace(
        provider.observation, context=requested(document), observed_at=NOW - 1
    )
    rollback = GitHubAppIngress(**(options | {"clock": lambda: NOW - 1}))
    rejected(lambda: receive(rollback, document, delivery_id=OTHER_DELIVERY), "REPLAY_UNAVAILABLE")
