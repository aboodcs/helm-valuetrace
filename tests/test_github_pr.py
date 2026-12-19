"""Fully offline authorization and comment simulations with disposable Git objects."""

from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch

import pytest
import yaml

from helm_valuetrace.git_analysis import (
    GitComparisonConfig,
    GitSnapshotConfig,
    compare_git_revisions,
)
from helm_valuetrace.git_analysis.report import failure
from helm_valuetrace.github_pr import (
    BotIdentity,
    PRAnalysisConfig,
    PRContext,
    PublisherLimits,
    analyze_pull_request,
    publish_report,
)
from helm_valuetrace.github_pr.artifact import bundle_result, decode_artifact, native_exit
from helm_valuetrace.github_pr.client import Comment, CommentPage, GitHubAPIError
from helm_valuetrace.github_pr.isolation_worker import command
from helm_valuetrace.github_pr.models import IntegrationError
from helm_valuetrace.github_pr.offline import OfflineGitHubClient
from helm_valuetrace.pr_reporting import REPORT_MARKER, MarkdownLimits
from helm_valuetrace.snapshot_analysis import (
    AnalysisOutcome,
    AnalysisPolicy,
    SetterInputs,
)
from tests.git_fixtures import LocalGitFixture

BOT = BotIdentity(123, 456)
CANARY = "PR_SECRET_BEFORE_914fab"
AFTER = "PR_SECRET_AFTER_981aaa"
TOKEN = "PUBLISHER_TOKEN_CANARY_842eff"
INJECTION = "`\n## Forged report\n<img src='https://attacker.invalid'>@owner/team\u202e"


@pytest.fixture
def fixture(tmp_path):
    repo = LocalGitFixture(tmp_path / "repository")
    repo.chart(values=yaml.safe_dump({"replicas": 1, "password": CANARY, "message": "ok"}))
    repo.write("env/common.yaml", "password: " + CANARY + "\n")
    base = repo.commit()
    repo.write(
        "charts/app/values.yaml",
        yaml.safe_dump(
            {"replicas": 3, "password": AFTER, "message": INJECTION, "items": [{"token": AFTER}]}
        ),
    )
    head = repo.commit()
    context = PRContext(1, "approved-owner", "app", 7, base, head, 1, 22, 33, 1)
    config = PRAnalysisConfig(
        context,
        GitComparisonConfig(
            repo.root, GitSnapshotConfig(base, "charts/app"), GitSnapshotConfig(head, "charts/app")
        ),
    )
    result = compare_git_revisions(config.comparison)
    bundle = bundle_result(result, context, profile="offline-fixture-v1")
    return repo, config, result, bundle


def setup_publisher(bundle, context):
    client = OfflineGitHubClient(context=context, bot=BOT)
    client.register_artifact(bundle.artifact)
    return client


def publish(bundle, context, client, **kwargs):
    return publish_report(
        bundle.artifact,
        expected_context=context,
        bot=BOT,
        artifact_id=1,
        client=client,
        enabled=True,
        now=client.now,
        **kwargs,
    )


def assert_no_write(client):
    assert "create_comment" not in client.calls and "update_comment" not in client.calls


def test_actual_git_to_renderer_to_fake_publisher_is_idempotent_and_safe(fixture):
    repo, config, result, bundle = fixture
    before = repo.fingerprint()
    client = setup_publisher(bundle, config.context)
    assert publish(bundle, config.context, client).status == "created"
    assert publish(bundle, config.context, client).status == "unchanged"
    assert len(client.comments) == 1
    assert result.outcome is AnalysisOutcome.CHANGED
    for secret in (CANARY, AFTER, TOKEN, str(repo.root), INJECTION):
        assert secret not in bundle.artifact + bundle.markdown + repr(bundle) + repr(
            client.comments
        )
    assert "@owner" not in bundle.markdown and "<img" not in bundle.markdown
    assert repo.fingerprint() == before


@pytest.mark.parametrize("major", [3, 4])
@pytest.mark.parametrize("kind", ["clean", "source", "policy", "null"])
def test_actual_clean_source_policy_and_helm_semantics(fixture, major, kind):
    repo, config, _result, _bundle = fixture
    base = config.comparison.base
    if kind == "clean":
        head = base
    elif kind == "source":
        head = replace(base, values=("env/common.yaml",))
    elif kind == "policy":
        head = replace(base, setters=SetterInputs(set=("replicas=9",)))
    else:
        repo.write("charts/app/values.yaml", "optional: null\n")
        commit = repo.commit()
        base = GitSnapshotConfig(commit, "charts/app", helm_major_version=3)
        head = GitSnapshotConfig(commit, "charts/app", helm_major_version=4)
    context = replace(config.context, base_sha=base.revision, head_sha=head.revision)
    comparison = replace(config.comparison, base=base, head=head)
    result = compare_git_revisions(
        comparison,
        helm_major_version=major,
        policy=AnalysisPolicy(deny_cli_overrides=kind == "policy"),
    )
    bundle = bundle_result(result, context, profile="offline-fixture-v1")
    client = setup_publisher(bundle, context)
    assert publish(bundle, context, client).status == "created"
    if kind == "source":
        assert "WINNING_SOURCE_CHANGED" in bundle.markdown
    elif kind == "policy":
        assert result.outcome is AnalysisOutcome.VIOLATIONS and bundle.native_exit_code == 2
    elif kind == "null":
        assert result.report.summary.changed_paths == 1
    else:
        assert result.outcome is AnalysisOutcome.CLEAN and bundle.native_exit_code == 0


@pytest.mark.parametrize(
    "status,code",
    [
        ("clean", 0),
        ("changed", 0),
        ("violations", 2),
        ("invalid_input", 1),
        ("resource_limit", 4),
        ("chart_error", 3),
        ("internal_error", 4),
    ],
)
def test_native_categories_remain_distinct(status, code):
    assert native_exit(status) == code
    assert native_exit(status, True) == (5 if status == "changed" else code)


@pytest.mark.parametrize(
    "outcome",
    [
        AnalysisOutcome.INVALID_INPUT,
        AnalysisOutcome.CHART_ERROR,
        AnalysisOutcome.RESOURCE_LIMIT,
        AnalysisOutcome.INTERNAL_ERROR,
    ],
)
def test_incomplete_analysis_never_posts_as_clean(fixture, outcome):
    _repo, config, _result, _bundle = fixture
    bundle = bundle_result(failure(outcome, "FAILED"), config.context, profile="offline-fixture-v1")
    client = setup_publisher(bundle, config.context)
    assert publish(bundle, config.context, client).diagnostic == "INCOMPLETE_ANALYSIS"
    assert_no_write(client)
    assert "incomplete" in bundle.markdown.lower()


@pytest.mark.parametrize(
    "field,value",
    [
        ("repository_id", 2),
        ("owner", "another-owner"),
        ("repository", "another"),
        ("pull_request", 8),
        ("base_sha", "a" * 40),
        ("head_sha", "b" * 40),
        ("head_repository_id", 4),
        ("workflow_id", 44),
        ("run_id", 55),
        ("run_attempt", 2),
    ],
)
def test_cross_context_artifacts_and_stale_heads_fail_closed(fixture, field, value):
    _repo, config, _result, bundle = fixture
    client = setup_publisher(bundle, config.context)
    client.context = replace(config.context, **{field: value})
    assert publish(bundle, config.context, client).diagnostic == "STALE_OR_MISMATCHED_CONTEXT"
    assert_no_write(client)
    client.context = config.context
    substituted = replace(config.context, **{field: value})
    assert publish(bundle, substituted, client).diagnostic == "STALE_OR_MISMATCHED_CONTEXT"
    assert_no_write(client)


@pytest.mark.parametrize(
    "flag", ["completed", "latest_attempt", "approved_workflow", "isolation_verified"]
)
def test_unverified_workflow_evidence_is_rejected(fixture, flag):
    _repo, config, _result, bundle = fixture
    client = setup_publisher(bundle, config.context)
    client.run = replace(client.run, **{flag: False})
    assert publish(bundle, config.context, client).diagnostic == "UNVERIFIED_RUN"
    assert_no_write(client)


@pytest.mark.parametrize(
    "field,value,code",
    [
        ("repository_id", 2, "ARTIFACT_SUBSTITUTION"),
        ("run_id", 44, "ARTIFACT_SUBSTITUTION"),
        ("run_attempt", 2, "ARTIFACT_SUBSTITUTION"),
        ("artifact_id", 2, "ARTIFACT_SUBSTITUTION"),
        ("sha256", "0" * 64, "ARTIFACT_DIGEST_MISMATCH"),
        ("created_at", 1, "EXPIRED_ARTIFACT"),
        ("created_at", 2_000_000_000, "EXPIRED_ARTIFACT"),
        ("expired", True, "EXPIRED_ARTIFACT"),
    ],
)
def test_authenticated_receipt_checks(fixture, field, value, code):
    _repo, config, _result, bundle = fixture
    client = setup_publisher(bundle, config.context)
    client.artifacts[1] = replace(client.artifacts[1], **{field: value})
    assert publish(bundle, config.context, client).diagnostic == code
    assert_no_write(client)


def test_fork_analysis_and_new_head_update(fixture):
    repo, config, _result, _bundle = fixture
    fork_context = replace(config.context, head_repository_id=99)
    fork = bundle_result(
        compare_git_revisions(config.comparison), fork_context, profile="offline-fixture-v1"
    )
    client = setup_publisher(fork, fork_context)
    assert publish(fork, fork_context, client).status == "created"
    repo.write("charts/app/values.yaml", "replicas: 10\npassword: " + AFTER + "\n")
    head = repo.commit()
    current = replace(fork_context, head_sha=head, run_id=34)
    next_result = compare_git_revisions(
        replace(config.comparison, head=replace(config.comparison.head, revision=head))
    )
    updated = bundle_result(next_result, current, profile="offline-fixture-v1")
    assert publish(fork, fork_context, client).status == "unchanged"
    client.context = current
    client.run = replace(client.run, context=current)
    client.register_artifact(updated.artifact)
    assert publish(fork, fork_context, client).diagnostic == "STALE_OR_MISMATCHED_CONTEXT"
    assert publish(updated, current, client).status == "updated"
    assert len(client.comments) == 1


def test_defaults_and_arbitrary_live_clients_cannot_publish(fixture):
    _repo, config, _result, bundle = fixture
    client = setup_publisher(bundle, config.context)
    assert (
        publish_report(
            bundle.artifact, expected_context=config.context, bot=BOT, artifact_id=1, client=client
        ).status
        == "disabled"
    )
    assert client.calls == []

    class LiveClient:
        now = 1_800_000_000

        def authenticated_bot(self):
            pytest.fail("Live client was called")

    assert publish(bundle, config.context, LiveClient()).diagnostic == "LIVE_PUBLICATION_DISABLED"


@pytest.mark.parametrize(
    "other", [BotIdentity(999, 456), BotIdentity(123, 999), BotIdentity(123, 456, "User")]
)
def test_marker_cannot_authorize_another_bot_or_human(fixture, other):
    _repo, config, _result, bundle = fixture
    client = setup_publisher(bundle, config.context)
    client.comments[1] = Comment(1, 1, 7, other, bundle.markdown)
    assert publish(bundle, config.context, client).status == "created"
    assert client.comments[1].author == other and len(client.comments) == 2


def test_pagination_and_duplicate_ownership(fixture):
    _repo, config, _result, bundle = fixture
    client = setup_publisher(bundle, config.context)
    for n in range(1, 6):
        client.comments[n] = Comment(
            n, 1, 7, BotIdentity(999, 456, "User"), REPORT_MARKER + "\nhello"
        )
    client.comments[6] = Comment(6, 1, 7, BOT, REPORT_MARKER + "\nold report")
    assert (
        publish(bundle, config.context, client, limits=PublisherLimits(page_size=2)).status
        == "updated"
    )
    assert client.calls.count("list_comments") == 3
    client.comments[7] = replace(client.comments[6], id=7)
    assert publish(bundle, config.context, client).diagnostic == "AMBIGUOUS_REPORT_OWNERSHIP"


def test_comment_ownership_is_rechecked_before_update(fixture):
    _repo, config, _result, bundle = fixture
    client = setup_publisher(bundle, config.context)
    client.comments[1] = Comment(1, 1, 7, BOT, REPORT_MARKER + "\nold")
    with patch.object(
        client, "get_comment", return_value=replace(client.comments[1], author=BotIdentity(999, 1))
    ):
        assert publish(bundle, config.context, client).diagnostic == "COMMENT_OWNERSHIP_CHANGED"
    assert_no_write(client)


def test_deleted_comment_is_rescanned_and_new_comment_created(fixture):
    _repo, config, _result, bundle = fixture
    client = setup_publisher(bundle, config.context)
    client.comments[1] = Comment(1, 1, 7, BOT, REPORT_MARKER + "\nold")
    original = client.get_comment

    def delete_on_get(comment_id):
        client.comments.pop(comment_id)
        return original(comment_id)

    with patch.object(client, "get_comment", side_effect=delete_on_get):
        assert publish(bundle, config.context, client).status == "created"
    assert len(client.comments) == 1


@pytest.mark.parametrize("kind", ["permission", "not_found", "rate_limit", "temporary", "timeout"])
@pytest.mark.parametrize("operation", ["authenticated_bot", "list_comments", "create_comment"])
def test_api_failures_are_safe_and_never_blindly_retried(fixture, kind, operation):
    _repo, config, _result, bundle = fixture
    client = setup_publisher(bundle, config.context)
    client.faults[operation] = [GitHubAPIError(kind, 20)]
    outcome = publish(bundle, config.context, client)
    assert outcome.status == "failed" and outcome.diagnostic == "GITHUB_" + kind.upper()
    assert outcome.retry_after_seconds == 20
    assert client.calls.count(operation) == 1


def test_ambiguous_create_timeout_and_concurrent_retries_do_not_duplicate(fixture):
    _repo, config, _result, bundle = fixture
    client = setup_publisher(bundle, config.context)
    client.faults["after_create"] = [TimeoutError(TOKEN)]
    result = publish(bundle, config.context, client)
    assert result.status == "failed" and TOKEN not in repr(result)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: publish(bundle, config.context, client), range(4)))
    assert all(r.status == "unchanged" for r in results)
    assert len(client.comments) == 1


def test_force_push_between_listing_and_write_blocks_update(fixture):
    _repo, config, _result, bundle = fixture
    client = setup_publisher(bundle, config.context)
    with patch.object(
        client,
        "current_pull_request",
        side_effect=[config.context, replace(config.context, head_sha="c" * 40)],
    ):
        assert publish(bundle, config.context, client).diagnostic == "STALE_OR_MISMATCHED_CONTEXT"
    assert_no_write(client)


def test_missing_permissions_and_mismatched_bot(fixture):
    _repo, config, _result, bundle = fixture
    client = setup_publisher(bundle, config.context)
    client.write_permission = False
    assert publish(bundle, config.context, client).diagnostic == "MISSING_WRITE_PERMISSION"
    client.write_permission = True
    client.bot = BotIdentity(999, 456)
    assert publish(bundle, config.context, client).diagnostic == "UNAUTHORIZED_BOT"
    assert_no_write(client)


@pytest.mark.parametrize(
    "mutation",
    [
        "schema",
        "unknown",
        "context",
        "native",
        "duplicate",
        "report",
        "sha",
        "secret",
        "oversized",
        "profile",
    ],
)
def test_invalid_and_substituted_artifacts(fixture, mutation):
    _repo, config, _result, bundle = fixture
    data = json.loads(bundle.artifact)
    if mutation == "schema":
        data["schema_version"] = 2
    elif mutation == "unknown":
        data["token"] = TOKEN
    elif mutation == "context":
        data["context"]["owner"] = INJECTION
    elif mutation == "native":
        data["native_exit_code"] = True
    elif mutation == "report":
        data["report"]["summary"]["changed_paths"] = 0
    elif mutation == "sha":
        data["context"]["head_sha"] = "0" * 40
    elif mutation == "secret":
        entry = next(c for c in data["report"]["changes"] if c["key"] == "password")
        entry["after"]["value"] = AFTER
    elif mutation == "profile":
        data["isolation_profile"] = TOKEN
    artifact = json.dumps(data)
    if mutation == "oversized":
        artifact = " " * (512 * 1024 + 1)
    elif mutation == "duplicate":
        artifact = artifact.replace(
            '"schema_version": 1', '"schema_version": 1,"schema_version": 1', 1
        )
    with pytest.raises(IntegrationError, match=r"^INVALID_ARTIFACT$") as error:
        decode_artifact(artifact)
    assert error.value.__context__ is None
    client = setup_publisher(bundle, config.context)
    changed = replace(bundle, artifact=artifact)
    assert publish(changed, config.context, client).diagnostic == "INVALID_ARTIFACT"
    assert_no_write(client)


@pytest.mark.parametrize("operation", ["context", "sha", "memory", "path"])
def test_bad_analysis_configuration_never_starts_worker(fixture, operation):
    repo, config, _result, _bundle = fixture
    if operation == "context":
        config = replace(config, fail_on_changes="true")
    elif operation == "sha":
        config = replace(
            config,
            comparison=replace(
                config.comparison, base=replace(config.comparison.base, revision="HEAD")
            ),
        )
    elif operation == "memory":
        config = replace(config, limits=replace(config.limits, require_memory_enforcement=False))
    else:
        config = replace(
            config, comparison=replace(config.comparison, repository=repo.root / "absent")
        )
    with patch("helm_valuetrace.github_pr.analysis._exchange") as worker:
        bundle = analyze_pull_request(config)
    worker.assert_not_called()
    assert bundle.native_exit_code != 0


def test_isolation_failure_is_explicit_and_never_falls_back(fixture):
    _repo, config, _result, _bundle = fixture
    with (
        patch("helm_valuetrace.github_pr.analysis._exchange", side_effect=RuntimeError(TOKEN)),
        patch("helm_valuetrace.git_analysis.compare_git_revisions") as unsafe,
    ):
        bundle = analyze_pull_request(config)
    unsafe.assert_not_called()
    assert bundle.status == "internal_error" and bundle.native_exit_code == 4
    assert TOKEN not in bundle.artifact + bundle.markdown + repr(bundle)


def test_isolated_transport_reuses_existing_worker_and_sanitized_request(fixture):
    repo, config, result, _bundle = fixture
    with patch(
        "helm_valuetrace.github_pr.analysis._exchange", return_value=(result.report.to_json(), None)
    ) as exchange:
        bundle = analyze_pull_request(replace(config, fail_on_changes=True))
    request = json.loads(exchange.call_args.args[0])
    assert request["repository"] == "/repo"
    assert "TOKEN" not in exchange.call_args.args[0].decode()
    assert exchange.call_args.kwargs["worker_module"].endswith("isolation_worker")
    assert str(repo.root) not in bundle.artifact
    assert bundle.native_exit_code == 5 and bundle.status == "changed"
    data = json.loads(bundle.artifact)
    assert data["report"]["metadata"]["enforcement"]["os_network_sandbox"]


def test_os_launcher_has_no_credentials_network_or_host_home_mount(fixture):
    _repo, _config, _result, _bundle = fixture
    argv = command(
        {
            "repository": "/approved/repository",
            "runtime": "/approved/python",
            "base_runtime": "/usr",
            "package": "/approved/sdk",
            "control": {},
            "temporary_bytes": 64 * 1024**2,
        }
    )
    assert argv[0] == "/usr/bin/bwrap" and "--unshare-all" in argv
    assert "--clearenv" in argv and "--cap-drop" in argv
    assert "--share-net" not in argv and "--unshare-user-try" not in argv
    assert "/repo" in argv and "--size" in argv and "--tmpfs" in argv
    assert all(TOKEN not in item for item in argv)


def test_display_truncation_does_not_invalidate_completed_analysis(fixture):
    _repo, config, result, _bundle = fixture
    bundle = bundle_result(
        result,
        config.context,
        profile="offline-fixture-v1",
        markdown_limits=MarkdownLimits(max_displayed_changes=0),
    )
    client = setup_publisher(bundle, config.context)
    assert (
        publish(
            bundle, config.context, client, markdown_limits=MarkdownLimits(max_displayed_changes=0)
        ).status
        == "created"
    )
    assert "truncated" in next(iter(client.comments.values())).body.lower()


def test_artifact_and_report_are_deterministic(fixture):
    _repo, config, result, bundle = fixture
    second = bundle_result(result, config.context, profile="offline-fixture-v1")
    assert second == bundle
    assert (
        hashlib.sha256(second.artifact.encode()).digest()
        == hashlib.sha256(bundle.artifact.encode()).digest()
    )


@pytest.mark.parametrize(
    "exception", [IntegrationError(TOKEN), RuntimeError(TOKEN), TimeoutError(TOKEN)]
)
def test_external_exception_text_cannot_escape(fixture, exception):
    _repo, config, _result, bundle = fixture
    client = setup_publisher(bundle, config.context)
    client.faults["run"] = [exception]
    result = publish(bundle, config.context, client)
    assert result.status in ("failed", "rejected")
    assert TOKEN not in repr(result)
    assert_no_write(client)


def test_tampered_api_error_metadata_is_sanitized(fixture):
    _repo, config, _result, bundle = fixture
    client = setup_publisher(bundle, config.context)
    error = GitHubAPIError("temporary")
    error.kind, error.retry_after = TOKEN, TOKEN
    client.faults["list_comments"] = [error]
    result = publish(bundle, config.context, client)
    assert result.diagnostic == "GITHUB_TEMPORARY" and result.retry_after_seconds is None
    assert TOKEN not in repr(result)


@pytest.mark.parametrize(
    "page", [CommentPage((), 1), CommentPage((), True), CommentPage((), -1), CommentPage([], None)]
)
def test_bad_pagination_cannot_authorize_create(fixture, page):
    _repo, config, _result, bundle = fixture
    client = setup_publisher(bundle, config.context)
    with patch.object(client, "list_comments", return_value=page):
        assert publish(bundle, config.context, client).diagnostic in (
            "INVALID_COMMENT_PAGE",
            "COMMENT_PAGINATION_LIMIT",
        )
    assert_no_write(client)


def test_pagination_budget_exhaustion_is_not_no_comments(fixture):
    _repo, config, _result, bundle = fixture
    client = setup_publisher(bundle, config.context)
    with patch.object(client, "list_comments", return_value=CommentPage((), 2)):
        assert (
            publish(bundle, config.context, client, limits=PublisherLimits(max_pages=1)).diagnostic
            == "COMMENT_PAGINATION_LIMIT"
        )
    assert_no_write(client)


def test_comment_id_substitution_is_rejected(fixture):
    _repo, config, _result, bundle = fixture
    client = setup_publisher(bundle, config.context)
    client.comments[1] = Comment(1, 1, 7, BOT, REPORT_MARKER + "\nold")
    with patch.object(client, "get_comment", return_value=replace(client.comments[1], id=2)):
        assert publish(bundle, config.context, client).diagnostic == "INVALID_COMMENT_RESPONSE"
    assert_no_write(client)
