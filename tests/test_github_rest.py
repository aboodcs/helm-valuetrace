"""Production REST contracts exercised only with synthetic HTTP and trusted-service mocks."""

from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch

import pytest

from helm_valuetrace.git_analysis.report import failure
from helm_valuetrace.github_pr import PublisherLimits, publish_report
from helm_valuetrace.github_pr.artifact import bundle_result
from helm_valuetrace.github_pr.client import GitHubAPIError
from helm_valuetrace.github_pr.rest_http import next_page
from helm_valuetrace.github_pr.rest_models import HTTPResponse
from helm_valuetrace.pr_reporting import REPORT_MARKER
from helm_valuetrace.snapshot_analysis import AnalysisOutcome
from tests.rest_fixtures import APP_JWT, INSTALL_TOKEN, build_client, reply
from tests.test_github_pr import AFTER, BOT, CANARY, TOKEN
from tests.test_github_pr import fixture as fixture


@pytest.fixture
def rest(fixture):
    repo, config, result, _bundle = fixture
    bundle = bundle_result(result, config.context, profile="bubblewrap-v1")
    client, api, provider, coordinator, clock = build_client(config.context, bundle.artifact)
    return repo, config, bundle, client, api, provider, coordinator, clock


def publish(rest, **kwargs):
    _, config, bundle, client, _, _, _, clock = rest
    return publish_report(
        bundle.artifact,
        expected_context=config.context,
        bot=BOT,
        artifact_id=51,
        client=client,
        enabled=True,
        now=clock.wall(),
        **kwargs,
    )


def no_write(api):
    assert not any(r.method in ("POST", "PATCH") for r in api.calls)


def test_actual_git_rest_end_to_end_create_retry_update_and_human_ownership(rest):
    repo, config, bundle, client, api, _provider, _coordinator, _clock = rest
    original = repo.fingerprint()
    api.comments[1] = api.comment(1, REPORT_MARKER + "\nhuman", user_id=999, app_id=0, kind="User")
    assert publish(rest).status == "created"
    assert publish(rest).status == "unchanged"
    assert len(api.comments) == 2 and api.comments[1]["body"].endswith("human")
    api.comments[2]["body"] = REPORT_MARKER + "\nold safe report"
    assert publish(rest).status == "updated"
    patch_request = next(r for r in api.calls if r.method == "PATCH")
    assert patch_request.url.endswith("/issues/comments/2")
    assert repo.fingerprint() == original
    assert client.current_pull_request(config.context) == config.context
    for secret in (CANARY, AFTER, TOKEN, INSTALL_TOKEN, APP_JWT, str(repo.root)):
        assert secret not in bundle.artifact + bundle.markdown + repr(client) + repr(api.calls)
    assert "@owner" not in api.comments[2]["body"] and "<img" not in api.comments[2]["body"]


def test_default_disabled_and_missing_trust_providers_fail_closed(rest):
    _, config, bundle, client, api, _, _, _clock = rest
    assert (
        publish_report(
            bundle.artifact, expected_context=config.context, bot=BOT, artifact_id=51, client=client
        ).status
        == "disabled"
    )
    assert not api.calls
    client.policy = replace(client.policy, writes_enabled=False)
    assert publish(rest).diagnostic == "LIVE_PUBLICATION_DISABLED"
    client.policy = replace(client.policy, writes_enabled=True)
    for name in ("approvals", "coordinator"):
        value = getattr(client, name)
        setattr(client, name, None)
        assert publish(rest).diagnostic == "LIVE_PUBLICATION_DISABLED"
        setattr(client, name, value)
    no_write(api)


@pytest.mark.parametrize(
    "flag",
    [
        "network_denied",
        "credential_separation",
        "read_only_mounts",
        "ephemeral_storage",
        "aggregate_cgroups",
        "seccomp",
        "host_isolation",
        "artifact_retention",
    ],
)
def test_missing_independent_runner_controls_block_publication(rest, flag):
    _, _, _, _, api, provider, _, _ = rest
    provider.approval = replace(provider.approval, **{flag: False})
    assert publish(rest).status == "failed"
    no_write(api)


@pytest.mark.parametrize(
    "field,value",
    [
        ("artifact_id", 99),
        ("workflow_revision", "b" * 40),
        ("isolation_profile", "offline-fixture-v1"),
        ("job_id", 99),
        ("job_name", "wrong-job"),
        ("trigger_sha", "d" * 40),
        ("archive_sha256", "b" * 64),
        ("report_sha256", "b" * 64),
    ],
)
def test_bad_approval_and_digests_fail_closed(rest, field, value):
    _, _, _, _, api, provider, _, _ = rest
    provider.approval = replace(provider.approval, **{field: value})
    assert publish(rest).status in ("failed", "rejected")
    no_write(api)


@pytest.mark.parametrize(
    "field,value",
    [
        ("repository_id", 2),
        ("pull_request", 8),
        ("head_sha", "d" * 40),
        ("run_id", 34),
        ("run_attempt", 2),
    ],
)
def test_cross_context_approval_substitution(rest, field, value):
    _, _, _, _, api, provider, _, _ = rest
    provider.approval = replace(
        provider.approval, context=replace(provider.approval.context, **{field: value})
    )
    assert publish(rest).status == "failed"
    no_write(api)


@pytest.mark.parametrize("side", ["base", "head"])
def test_force_push_or_changed_base_blocks_report(rest, side):
    _, config, _, _, api, _, _, _ = rest
    api.documents[api.root + f"/pulls/{config.context.pull_request}"][side]["sha"] = "d" * 40
    assert publish(rest).diagnostic == "STALE_OR_MISMATCHED_CONTEXT"
    no_write(api)


@pytest.mark.parametrize(
    "route,field,value",
    [
        ("repo", "id", 2),
        ("pull", "number", 8),
        ("pull", "state", "closed"),
        ("run", "run_attempt", 2),
        ("run", "workflow_id", 23),
        ("run", "event", "pull_request_target"),
        ("run", "status", "in_progress"),
        ("run", "conclusion", "cancelled"),
        ("run", "pull_requests", [{"number": 8}]),
        ("workflow", "path", ".github/workflows/hostile.yml"),
        ("workflow", "state", "disabled_manually"),
        ("app", "id", 999),
        ("user", "id", 999),
        ("user", "type", "User"),
        ("installation", "app_id", 999),
        ("installation", "suspended_at", "now"),
        ("artifact", "expired", True),
        ("artifact", "digest", None),
        ("artifact", "created_at", "2020-01-01T00:00:00Z"),
        ("artifact", "expires_at", "2020-01-01T00:00:00Z"),
        ("artifact", "name", "another-report"),
    ],
)
def test_api_metadata_authorization_failures(rest, route, field, value):
    _, config, _, _, api, _, _, _ = rest
    routes = {
        "repo": api.root,
        "pull": api.root + f"/pulls/{config.context.pull_request}",
        "run": api.root + f"/actions/runs/{config.context.run_id}",
        "workflow": api.root + f"/actions/workflows/{config.context.workflow_id}",
        "app": "/app",
        "user": "/users/valuetrace%5Bbot%5D",
        "installation": "/app/installations/41",
        "artifact": api.root + "/actions/artifacts/51",
    }
    api.documents[routes[route]][field] = value
    result = publish(rest)
    assert result.status in ("rejected", "failed")
    no_write(api)


def test_fork_with_empty_run_pr_array_requires_independent_provenance(fixture):
    _, config, result, _ = fixture
    context = replace(config.context, head_repository_id=99)
    bundle = bundle_result(result, context, profile="bubblewrap-v1")
    client, api, _provider, _coord, clock = build_client(context, bundle.artifact)
    api.documents[api.root + f"/actions/runs/{context.run_id}"]["pull_requests"] = []
    result = publish_report(
        bundle.artifact,
        expected_context=context,
        bot=BOT,
        artifact_id=51,
        client=client,
        enabled=True,
        now=clock.wall(),
    )
    assert result.status == "created"
    assert any("/repos/fork-owner/fork-app/git/commits/" in r.url for r in api.calls)


@pytest.mark.parametrize("permission", ["contents", "actions", "pull_requests"])
def test_installation_or_issued_token_permission_changes(rest, permission):
    _, _, _, client, api, _, _, _ = rest
    api.documents["/app/installations/41"]["permissions"][permission] = "none"
    assert publish(rest).diagnostic == "MISSING_WRITE_PERMISSION"
    api.documents["/app/installations/41"]["permissions"][permission] = "write"
    credentials = client.http.credentials
    binding = replace(
        credentials.binding,
        permissions=tuple(
            (key, "none" if key == permission else level)
            for key, level in credentials.binding.permissions
        ),
    )
    client.http.credentials = replace(credentials, binding=binding)
    assert publish(rest).diagnostic == "MISSING_WRITE_PERMISSION"
    no_write(api)


@pytest.mark.parametrize(
    "outcome",
    [
        AnalysisOutcome.RESOURCE_LIMIT,
        AnalysisOutcome.INVALID_INPUT,
        AnalysisOutcome.CHART_ERROR,
        AnalysisOutcome.INTERNAL_ERROR,
    ],
)
def test_incomplete_results_cannot_reach_http(rest, outcome):
    _, config, _, client, api, _, _, clock = rest
    bundle = bundle_result(failure(outcome, "FAILED"), config.context, profile="bubblewrap-v1")
    result = publish_report(
        bundle.artifact,
        expected_context=config.context,
        bot=BOT,
        artifact_id=51,
        client=client,
        enabled=True,
        now=clock.wall(),
    )
    assert result.diagnostic == "INCOMPLETE_ANALYSIS" and not api.calls


def test_pagination_and_other_bot_comments_are_never_overwritten(rest):
    _, _, bundle, _, api, _, _, _ = rest
    for cid in range(1, 5):
        api.comments[cid] = api.comment(cid, REPORT_MARKER + "\nforeign", user_id=999)
    api.comments[5] = api.comment(5, REPORT_MARKER + "\nold")
    assert publish(rest, limits=PublisherLimits(page_size=2)).status == "updated"
    assert all(api.comments[cid]["body"].endswith("foreign") for cid in range(1, 5))
    assert api.comments[5]["body"] == bundle.markdown


@pytest.mark.parametrize(
    "status,kind",
    [
        (401, "unauthorized"),
        (403, "permission"),
        (404, "not_found"),
        (409, "conflict"),
        (422, "validation"),
        (429, "rate_limit"),
        (500, "temporary"),
        (502, "temporary"),
        (503, "temporary"),
        (302, "invalid_response"),
    ],
)
def test_http_errors_are_fixed_and_get_retries_bounded(rest, status, kind):
    _, _, _, client, api, _, _, _ = rest
    api.faults[("GET", "/app")] = [reply({"message": TOKEN}, status)] * 3
    with pytest.raises(GitHubAPIError) as error:
        client.authenticated_bot()
    assert str(error.value) == kind and TOKEN not in repr(error.value)
    count = sum(r.url.endswith("/app") for r in api.calls)
    assert count == (3 if status in (429, 500, 502, 503) else 1)


@pytest.mark.parametrize(
    "status,headers,body",
    [
        (429, (("Retry-After", "60"),), {}),
        (403, (("X-RateLimit-Remaining", "0"), ("X-RateLimit-Reset", "1800000060")), {}),
        (403, (("Retry-After", "60"),), {"message": TOKEN}),
        (403, (), {"message": "Secondary rate limit " + TOKEN}),
    ],
)
def test_primary_secondary_limits_and_retry_hints(rest, status, headers, body):
    _, _, _, _client, api, _, _, _ = rest
    api.faults[("GET", "/app")] = [reply(body, status, headers)] * 3
    result = publish(rest)
    assert result.diagnostic == "GITHUB_RATE_LIMIT" and TOKEN not in repr(result)
    if headers:
        assert result.retry_after_seconds == 60


def test_safe_get_retry_and_operation_budget(rest):
    _, _, _, client, api, _, _, clock = rest
    api.faults[("GET", "/app")] = [TimeoutError(TOKEN), reply({}, 503)]
    assert client.authenticated_bot() == BOT
    assert 0 < clock.elapsed < 1
    client.http.limits = replace(client.http.limits, max_requests=1)
    client._budget.set(client.http.new_budget())
    with pytest.raises(GitHubAPIError, match="budget"):
        client.authenticated_bot()


def test_ambiguous_create_timeout_never_blindly_retries(rest):
    _, _, _, _, api, _, _, _ = rest
    api.after_create = TimeoutError(TOKEN)
    assert publish(rest).diagnostic == "GITHUB_TIMEOUT"
    assert sum(r.method == "POST" for r in api.calls) == 1 and len(api.comments) == 1
    assert publish(rest).status == "unchanged"
    assert sum(r.method == "POST" for r in api.calls) == 1


@pytest.mark.parametrize("status", [403, 409, 422, 429, 500, 503])
def test_mutation_failures_are_not_automatically_retried(rest, status):
    _, config, _, _, api, _, _, _ = rest
    route = api.root + f"/issues/{config.context.pull_request}/comments"
    api.faults[("POST", route)] = [reply({"message": TOKEN}, status)] * 3
    assert publish(rest).status == "failed"
    assert sum(r.method == "POST" for r in api.calls) == 1


def test_concurrent_publisher_instances_use_shared_coordination(rest):
    _, config, bundle, client, api, provider, coord, clock = rest
    second, _, _, _, _ = build_client(
        config.context,
        bundle.artifact,
        transport=api,
        clock=clock,
        approvals=provider,
        coordinator=coord,
    )

    def worker(current):
        return publish_report(
            bundle.artifact,
            expected_context=config.context,
            bot=BOT,
            artifact_id=51,
            client=current,
            enabled=True,
            now=clock.wall(),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(worker, [client, second]))
    assert sorted(r.status for r in results) == ["created", "unchanged"]
    assert len(api.comments) == 1


@pytest.mark.parametrize("change", ["lease", "permissions", "head", "attempt"])
def test_changes_during_publication_are_rechecked(rest, change):
    _, config, _, client, api, _, coord, _ = rest
    original = client.authorize_publication

    def alter(*args):
        original(*args)
        if change == "lease":
            coord.owned = False
        elif change == "permissions":
            api.documents["/app/installations/41"]["permissions"]["pull_requests"] = "read"
        elif change == "head":
            api.documents[api.root + f"/pulls/{config.context.pull_request}"]["head"]["sha"] = (
                "d" * 40
            )
        else:
            api.documents[api.root + f"/actions/runs/{config.context.run_id}"]["run_attempt"] = 2

    with patch.object(client, "authorize_publication", side_effect=alter):
        assert publish(rest).status in ("failed", "rejected")
    no_write(api)


@pytest.mark.parametrize(
    "response",
    [
        HTTPResponse(200, body=b'[{"secret":"raw"}]'),
        HTTPResponse(200, body=b'{"id":true,"slug":"valuetrace"}'),
        HTTPResponse(200, body=b'{"id":456,"id":456,"slug":"valuetrace"}'),
        HTTPResponse(200, body=(" " * (512 * 1024 + 1)).encode()),
        HTTPResponse(200, body=b'{"id":NaN}'),
        HTTPResponse(200, body=b"\xff"),
        HTTPResponse(200, (("Secret", TOKEN + "\n"),), b"{}"),
    ],
)
def test_malformed_api_responses_cannot_authorize_writes(rest, response):
    _, _, _, _, api, _, _, _ = rest
    api.overrides[("GET", "/app")] = response
    result = publish(rest)
    assert result.diagnostic == "GITHUB_INVALID_RESPONSE"
    assert TOKEN not in repr(result)
    no_write(api)


@pytest.mark.parametrize(
    "link",
    [
        '<https://attacker.invalid/comments?per_page=100&page=2>; rel="next"',
        '<https://api.github.com/wrong?per_page=100&page=2>; rel="next"',
        '<https://api.github.com/comments?per_page=100&page=1>; rel="next"',
        '<https://api.github.com/comments?per_page=100&page=2&page=3>; rel="next"',
        '<https://api.github.com/comments?per_page=100&page=2#bad>; rel="next"',
    ],
)
def test_pagination_cannot_redirect_or_cycle(link):
    with pytest.raises((GitHubAPIError, ValueError)):
        next_page({"link": link}, "/comments", 1, 100)


def test_direct_mutations_without_artifact_authorization_fail(rest):
    _, config, _, client, api, _, _, _ = rest
    with pytest.raises(GitHubAPIError):
        client.create_comment(config.context, TOKEN)
    with client.lease(config.context), pytest.raises(GitHubAPIError):
        client.create_comment(config.context, REPORT_MARKER + "\n" + TOKEN)
    no_write(api)


def test_lease_not_distributed_and_missing_provenance_fail(rest):
    _, _, _, _, api, provider, coord, _ = rest
    coord.scope = "process-local"
    assert publish(rest).status == "failed"
    coord.scope = "distributed"
    provider.approval = None
    assert publish(rest).status == "failed"
    no_write(api)


def test_independent_archive_and_json_digests_are_not_interchangeable(rest):
    _, _, bundle, client, api, provider, _, _ = rest
    assert provider.approval.archive_sha256 != provider.approval.report_sha256
    assert (
        client.verified_artifact(51).sha256 == hashlib.sha256(bundle.artifact.encode()).hexdigest()
    )
    api.documents[api.root + "/actions/artifacts/51"]["digest"] = (
        "sha256:" + provider.approval.report_sha256
    )
    assert publish(rest).diagnostic == "GITHUB_INVALID_RESPONSE"
    no_write(api)


@pytest.mark.parametrize("kind", ["clean", "source", "policy"])
@pytest.mark.parametrize("major", [3, 4])
def test_complete_outcomes_and_source_changes_publish_truthfully(fixture, kind, major):
    from helm_valuetrace.git_analysis import compare_git_revisions
    from helm_valuetrace.snapshot_analysis import AnalysisPolicy, SetterInputs

    _, config, _result, _bundle = fixture
    base = config.comparison.base
    head = base if kind == "clean" else replace(base, values=("env/common.yaml",))
    if kind == "policy":
        head = replace(base, setters=SetterInputs(set=("replicas=10",)))
    context = replace(config.context, head_sha=base.revision)
    result = compare_git_revisions(
        replace(config.comparison, head=head),
        helm_major_version=major,
        policy=AnalysisPolicy(deny_cli_overrides=kind == "policy"),
    )
    bundle = bundle_result(result, context, profile="bubblewrap-v1")
    client, api, _provider, _coordinator, clock = build_client(context, bundle.artifact)
    api.documents[api.root + f"/actions/runs/{context.run_id}"]["conclusion"] = (
        "failure" if kind == "policy" else "success"
    )
    outcome = publish_report(
        bundle.artifact,
        expected_context=context,
        bot=BOT,
        artifact_id=51,
        client=client,
        enabled=True,
        now=clock.wall(),
    )
    assert outcome.status == "created"
    if kind == "source":
        assert "WINNING_SOURCE_CHANGED" in api.comments[1]["body"]
    if kind == "policy":
        assert bundle.native_exit_code == 2
    if kind == "clean":
        assert bundle.status == "clean"


def test_deleted_comment_rescan_and_changed_ownership(rest):
    _, _, _, _client, api, _, _, _ = rest
    api.comments[1] = api.comment(1, REPORT_MARKER + "\nold")
    route = api.root + "/issues/comments/1"

    def delete(_request):
        api.comments.pop(1)
        del api.overrides[("GET", route)]
        return reply({"message": TOKEN}, 404)

    api.overrides[("GET", route)] = delete
    assert publish(rest).status == "created" and len(api.comments) == 1
    api.comments[1]["body"] = REPORT_MARKER + "\nold"
    api.overrides[("GET", route)] = reply(
        api.comment(1, REPORT_MARKER + "\nhuman", user_id=999, app_id=0, kind="User")
    )
    before = sum(r.method in ("POST", "PATCH") for r in api.calls)
    assert publish(rest).diagnostic == "COMMENT_OWNERSHIP_CHANGED"
    assert sum(r.method in ("POST", "PATCH") for r in api.calls) == before


@pytest.mark.parametrize("method,status", [("GET", 201), ("POST", 200), ("PATCH", 201)])
def test_method_specific_success_status_is_required(rest, method, status):
    _, _, _, client, api, _, _, _ = rest
    api.overrides[(method, "/app")] = reply({"id": BOT.app_id, "slug": "valuetrace"}, status)
    with pytest.raises(GitHubAPIError, match="invalid_response"):
        client.http.request(method, "/app", client.http.new_budget(), app=True)


def test_comment_limit_is_checked_before_any_api_call(rest):
    _, _, _, _, api, _, _, _ = rest
    assert (
        publish(rest, limits=PublisherLimits(max_comment_bytes=1)).diagnostic
        == "COMMENT_BODY_LIMIT"
    )
    assert not api.calls


def test_expired_credentials_and_secret_transport_exceptions_are_safe(rest):
    _, _, _, _client, api, _, _, clock = rest
    api.faults[("GET", "/app")] = [RuntimeError(INSTALL_TOKEN)] * 3
    outcome = publish(rest)
    assert outcome.diagnostic == "GITHUB_TEMPORARY" and INSTALL_TOKEN not in repr(outcome)
    clock.elapsed = 4000
    assert publish(rest).status == "failed"
    no_write(api)
