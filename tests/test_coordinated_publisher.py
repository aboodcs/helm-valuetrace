"""Independent publisher processes, authenticated REST mocks, and crash recovery."""

from __future__ import annotations

import json
import multiprocessing
import sqlite3
from dataclasses import replace
from unittest.mock import patch

import pytest

from helm_valuetrace.github_pr import publish_report
from helm_valuetrace.github_pr.artifact import bundle_result
from helm_valuetrace.github_pr.coordination import AttemptState, CoordinationError
from helm_valuetrace.github_pr.rest_models import PublishingCredentials
from tests.coordination_fixtures import (
    PersistentMockGitHub,
    attempt_rows,
    expire_leases,
    persistent_client,
    publish_persistent,
    publisher_process,
)
from tests.test_github_pr import BOT
from tests.test_github_pr import fixture as fixture


@pytest.fixture
def coordinated(fixture, tmp_path):
    _, config, result, _ = fixture
    bundle = bundle_result(result, config.context, profile="bubblewrap-v1")
    paths = (tmp_path / "coordination.sqlite3", tmp_path / "mock-github.sqlite3")
    client, api, backend, approval, clock = persistent_client(
        *paths, config.context, bundle.artifact
    )
    return paths, config.context, bundle, client, api, backend, approval, clock


def publish(env):
    _, _, bundle, client, _, _, _, clock = env
    return publish_persistent(client, bundle.artifact, clock)


def run_workers(paths, items, *, fault=None):
    ctx = multiprocessing.get_context("spawn")
    barrier, queue = ctx.Barrier(len(items) + 1), ctx.Queue()
    workers = [
        ctx.Process(
            target=publisher_process, args=(*paths, context, artifact, barrier, queue, fault)
        )
        for context, artifact in items
    ]
    for worker in workers:
        worker.start()
    try:
        barrier.wait(25)
        outcomes = [queue.get(timeout=25) for _ in workers] if fault != "crash_after" else []
    finally:
        for worker in workers:
            worker.join(25)
            if worker.is_alive():
                worker.kill()
                worker.join()
    assert all(worker.exitcode == (86 if fault == "crash_after" else 0) for worker in workers)
    return outcomes


@pytest.mark.parametrize("workers", [2, 10])
def test_concurrent_identical_publishers_and_duplicate_deliveries(coordinated, workers):
    paths, context, bundle, _, api, _, _, _ = coordinated
    outcomes = run_workers(paths, [(context, bundle.artifact)] * workers)
    assert sorted(r[0] for r in outcomes) == ["created"] + ["unchanged"] * (workers - 1), [
        r for r in outcomes if r[0] == "failed"
    ]
    assert len(api.documents_now()) == 1 and api.mutations() == 1
    rows = attempt_rows(paths[0])
    assert len(rows) == 1 and rows[0][1] == "SUCCEEDED" and rows[0][2] == workers


@pytest.mark.parametrize("dimension", ["pr", "repository"])
def test_concurrent_different_authority_keys(coordinated, dimension):
    paths, context, bundle, _, api, _, _, _ = coordinated
    other = replace(
        context,
        **(
            {"pull_request": 8}
            if dimension == "pr"
            else {"repository_id": 2, "head_repository_id": 2}
        ),
    )
    doc = json.loads(bundle.artifact)
    from helm_valuetrace.github_pr.artifact import decode_artifact
    from helm_valuetrace.github_pr.models import AnalysisBundle

    # Rebundle the same safe analysis document under a different trusted fixture context.
    _, report, _, _ = decode_artifact(bundle.artifact)
    doc["context"] = {
        **doc["context"],
        **(
            {"pull_request": 8}
            if dimension == "pr"
            else {"repository_id": 2, "head_repository_id": 2}
        ),
    }
    artifact = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert report and AnalysisBundle
    PersistentMockGitHub(paths[1], other, coordinated[-1])
    outcomes = run_workers(paths, [(context, bundle.artifact), (other, artifact)])
    assert [r[0] for r in outcomes] == ["created", "created"]
    assert len(api.documents_now()) == 2 and api.mutations() == 2


def test_success_retry_deleted_comment_and_bot_ownership(coordinated):
    paths, _, _, _, api, _, _, _ = coordinated
    assert publish(coordinated).status == "created"
    assert publish(coordinated).status == "unchanged"
    with sqlite3.connect(paths[1]) as db:
        db.execute("DELETE FROM comments")
    assert publish(coordinated).status == "created"
    assert api.mutations() == 2


@pytest.mark.parametrize("kind", ["human", "wrong_bot"])
def test_other_owners_never_updated(coordinated, kind):
    paths, context, bundle, _, api, _, _, _ = coordinated
    document = api.comment(
        1,
        bundle.markdown,
        user_id=999,
        app_id=0 if kind == "human" else BOT.app_id,
        kind="User" if kind == "human" else "Bot",
    )
    with sqlite3.connect(paths[1]) as db:
        db.execute(
            "INSERT INTO comments VALUES (?,?,?,?)",
            (1, context.repository_id, context.pull_request, json.dumps(document)),
        )
    assert publish(coordinated).status == "created"
    docs = api.documents_now()
    assert len(docs) == 2 and docs[0] == document


@pytest.mark.parametrize("fault", ["timeout_after", "timeout_before"])
def test_ambiguous_post_never_blindly_retried(coordinated, fault):
    paths, _, _, _, api, _, _, _ = coordinated
    api.fault = fault
    assert publish(coordinated).diagnostic == "GITHUB_TIMEOUT"
    assert attempt_rows(paths[0])[0][1] == "UNCERTAIN"
    api.fault = None
    replacement = publish(coordinated)
    if fault == "timeout_after":
        assert replacement.status == "unchanged"
        assert api.mutations() == 1 and len(api.documents_now()) == 1
        assert attempt_rows(paths[0])[0][1] == "SUCCEEDED"
    else:
        assert replacement.diagnostic == "PUBLICATION_UNCERTAIN"
        assert api.mutations() == 0 and len(api.documents_now()) == 0
        assert attempt_rows(paths[0])[0][1] == "UNCERTAIN"


def test_post_commit_process_crash_replacement_reconciles(coordinated):
    paths, context, bundle, _, api, _, _, _ = coordinated
    run_workers(paths, [(context, bundle.artifact)], fault="crash_after")
    assert attempt_rows(paths[0])[0][1] == "MUTATION_IN_PROGRESS"
    assert api.mutations() == 1
    expire_leases(paths[0])
    outcomes = run_workers(paths, [(context, bundle.artifact)])
    assert outcomes[0][0] == "unchanged"
    assert api.mutations() == 1 and attempt_rows(paths[0])[0][1] == "SUCCEEDED"


def test_success_response_crash_before_recording_success(coordinated):
    paths, _, _, _, api, backend, _, _ = coordinated
    original = backend.transition

    def crash(lease, aid, state, **kwargs):
        if state == AttemptState.SUCCEEDED:
            raise SystemExit(86)
        return original(lease, aid, state, **kwargs)

    with patch.object(backend, "transition", side_effect=crash), pytest.raises(SystemExit):
        publish(coordinated)
    assert api.mutations() == 1
    assert attempt_rows(paths[0])[0][1] == "UNCERTAIN"
    assert publish(coordinated).status == "unchanged"
    assert api.mutations() == 1


def test_force_push_new_report_updates_old_head_rejected(coordinated, fixture):
    paths, _context, _bundle, _, api, _, _, _ = coordinated
    assert publish(coordinated).status == "created"
    newer, newer_bundle = new_revision(fixture)
    artifact = newer_bundle.artifact
    client, new_api, _, _, clock = persistent_client(*paths, newer, artifact)
    new_api.set_context(newer)
    new_api.documents[new_api.root + f"/actions/runs/{newer.run_id}"]["head_sha"] = newer.head_sha
    result = publish_persistent(client, artifact, clock)
    assert result.status == "updated"
    assert publish(coordinated).diagnostic == "PUBLICATION_SUPERSEDED"
    assert api.mutations() == 2
    assert len(api.documents_now()) == 1
    assert "SUPERSEDED" in [r[1] for r in attempt_rows(paths[0])]


def test_competing_head_revisions_are_serialized_and_stale_rejected(coordinated, fixture):
    paths, context, bundle, _, api, _, _, _ = coordinated
    newer, newer_bundle = new_revision(fixture)
    artifact = newer_bundle.artifact
    api.set_context(newer)
    outcomes = run_workers(paths, [(context, bundle.artifact), (newer, artifact)])
    assert {r[0] for r in outcomes} == {"rejected", "created"}
    assert next(r for r in outcomes if r[0] == "rejected")[1] == "STALE_OR_MISMATCHED_CONTEXT"
    assert api.mutations() == 1 and len(api.documents_now()) == 1


@pytest.mark.parametrize("fault", ["approval", "artifact", "credentials", "expired", "cross_repo"])
def test_preacquisition_trusted_boundaries_fail_closed(coordinated, fault):
    paths, _, bundle, client, api, _, approval, clock = coordinated
    artifact = bundle.artifact
    if fault == "approval":
        approval.approval = None
    if fault == "artifact":
        artifact = artifact.replace("bubblewrap-v1", "offline-fixture-v1")
    if fault == "credentials":
        credentials = client.http.credentials
        client.http.credentials = replace(
            credentials, binding=replace(credentials.binding, publication=None)
        )
    if fault == "expired":
        clock.elapsed = 4000
    if fault == "cross_repo":
        approval.approval = replace(
            approval.approval, context=replace(client.policy.context, repository_id=2)
        )
    assert publish_persistent(client, artifact, clock).status in ("failed", "rejected")
    assert api.mutations() == 0 and attempt_rows(paths[0]) == []


def test_defaults_disabled_and_no_credential_authority_in_artifact(coordinated):
    _, context, bundle, client, api, _, _, clock = coordinated
    assert (
        publish_report(
            bundle.artifact,
            expected_context=context,
            bot=BOT,
            artifact_id=51,
            client=client,
            now=clock.wall(),
        ).status
        == "disabled"
    )
    assert api.mutations() == 0
    assert type(client.http.credentials) is PublishingCredentials


def test_storage_outage_and_lease_loss_during_discovery(coordinated):
    paths, _, _, _, api, backend, _, _ = coordinated

    def disconnect(request):
        if request.method == "GET":
            expire_leases(paths[0])

    api.hook = disconnect
    assert publish(coordinated).diagnostic == "LEASE_LOST"
    assert api.mutations() == 0
    api.hook = None
    with patch.object(
        backend, "check_fence", side_effect=CoordinationError("COORDINATION_UNAVAILABLE")
    ):
        assert publish(coordinated).diagnostic == "COORDINATION_UNAVAILABLE"
    assert api.mutations() == 0


def test_failed_renewal_blocks_mutation(coordinated):
    _, _, _, _, api, backend, _, _ = coordinated
    from helm_valuetrace.github_pr.coordination import PublicationSession

    guard = PublicationSession.guard

    def due(session, **options):
        session._renewed -= session.backend.limits.renewal_seconds + 1
        return guard(session, **options)

    with (
        patch.object(PublicationSession, "guard", due),
        patch.object(backend, "renew", side_effect=CoordinationError("LEASE_LOST")) as renewal,
    ):
        assert publish(coordinated).diagnostic == "LEASE_LOST"
        assert renewal.call_count == 1
    assert api.mutations() == 0


def test_uncertain_other_revision_blocks_new_mutation_and_failed_reconciliation(
    coordinated, fixture
):
    paths, _context, _bundle, _, api, _, _, _ = coordinated
    api.fault = "timeout_before"
    assert publish(coordinated).diagnostic == "GITHUB_TIMEOUT"
    api.fault = None
    newer, newer_bundle = new_revision(fixture)
    artifact = newer_bundle.artifact
    client, new_api, _, _, clock = persistent_client(*paths, newer, artifact)
    new_api.set_context(newer)
    assert publish_persistent(client, artifact, clock).diagnostic == "PUBLICATION_UNCERTAIN"
    assert api.mutations() == 0


def test_final_authorization_to_mutation_external_race_is_explicit(coordinated):
    _, context, _, _, api, _, _, _ = coordinated

    def force_push(request):
        if request.method == "POST":
            api.set_context(replace(context, head_sha="d" * 40))

    api.hook = force_push
    # GitHub does not condition a comment POST on PR HEAD or coordinator generation.
    assert publish(coordinated).status == "created"
    assert api.mutations() == 1


def new_revision(fixture):
    from helm_valuetrace.git_analysis import compare_git_revisions

    repo, config, _, _ = fixture
    repo.write("charts/app/values.yaml", "replicas: 10\npassword: NEW_SAFE_SECRET_CANARY\n")
    head = repo.commit()
    context = replace(config.context, head_sha=head, run_id=34)
    result = compare_git_revisions(
        replace(config.comparison, head=replace(config.comparison.head, revision=head))
    )
    return context, bundle_result(result, context, profile="bubblewrap-v1")


def test_verified_acquisition_provider_and_issued_credentials_with_coordination(coordinated):
    from tests.artifact_fixtures import build_acquisition
    from tests.credential_fixtures import build_issuer

    _, context, bundle, client, api, _, _, _ = coordinated
    request, read_credentials, acquirer, _, _, producers, clock, *_ = build_acquisition(
        context, bundle.artifact, bundle.markdown
    )
    verified = acquirer.acquire(request, read_credentials)
    read_credentials.close()
    client.approvals = verified.approval_provider(producer_provider=producers, clock=clock.wall)
    issuer, credential_request, issuance_api, _, _, _ = build_issuer(
        context, verified.artifact, clock=clock
    )
    credential_lease = issuer.issue(credential_request)
    client.http.credentials = credential_lease.for_publisher(credential_request, clock.wall())
    api.expected_token = issuance_api.expected_token
    api.expected_app_jwt = issuance_api.expected_app_jwt
    api.documents[api.root + "/actions/artifacts/51"]["digest"] = (
        "sha256:" + verified.archive_sha256
    )
    # Persistent mock checks the synthetic installation credential issued for this request.
    from tests.credential_fixtures import ISSUED_TOKEN

    with patch("tests.coordination_fixtures.INSTALL_TOKEN", ISSUED_TOKEN):
        result = publish_persistent(client, verified.artifact, clock)
        assert result.status == "created", result
    assert api.mutations() == 1
    credential_lease.close()


@pytest.mark.parametrize("point", ["run", "artifact", "final_pr"])
def test_context_and_approval_changes_during_api_work_block_mutation(coordinated, point):
    _, context, _, _client, api, _, approval, _ = coordinated
    original = api.send
    seen = [0]

    def change(request):
        response = original(request)
        if point == "run" and request.url.endswith("/comments?per_page=100&page=1"):
            api.documents[api.root + f"/actions/runs/{context.run_id}"]["run_attempt"] = 2
        elif point == "artifact" and request.url.endswith("/comments?per_page=100&page=1"):
            approval.approval = replace(approval.approval, report_sha256="9" * 64)
        elif point == "final_pr" and request.url.endswith(f"/pulls/{context.pull_request}"):
            seen[0] += 1
            if seen[0] == 2:
                api.set_context(replace(context, head_sha="d" * 40))
        return response

    with patch.object(api, "send", side_effect=change):
        assert publish(coordinated).status in ("failed", "rejected")
    assert api.mutations() == 0


def test_lease_loss_after_mutation_leaves_recoverable_intent(coordinated):
    paths, _, _, _, api, backend, _, _ = coordinated
    original = api.send

    def lose(request):
        response = original(request)
        if request.method == "POST":
            expire_leases(paths[0])
        return response

    with patch.object(api, "send", side_effect=lose):
        assert publish(coordinated).diagnostic == "LEASE_LOST"
    assert api.mutations() == 1
    assert attempt_rows(paths[0])[0][1] == "MUTATION_IN_PROGRESS"
    assert publish(coordinated).status == "unchanged"
    assert api.mutations() == 1
    assert backend.inspect_attempt(attempt_rows(paths[0])[0][0]).state == AttemptState.SUCCEEDED


def test_ambiguous_update_reconciles_by_id_and_digest(coordinated):
    paths, _, _, _, api, _, _, _ = coordinated
    assert publish(coordinated).status == "created"
    with sqlite3.connect(paths[1]) as db:
        document = json.loads(db.execute("SELECT document FROM comments WHERE id=1").fetchone()[0])
        document["body"] = document["body"].split("\n")[0] + "\nold report"
        db.execute("UPDATE comments SET document=?", (json.dumps(document),))
    api.fault = "timeout_after"
    assert publish(coordinated).diagnostic == "GITHUB_TIMEOUT"
    assert attempt_rows(paths[0])[0][1] == "UNCERTAIN"
    assert publish(coordinated).status == "unchanged"
    assert api.mutations() == 2


def test_untrusted_artifact_cannot_supply_coordination_authority(coordinated):
    paths, _, bundle, client, api, _, _, clock = coordinated
    document = json.loads(bundle.artifact)
    document["coordination"] = {
        "publisher_id": "trusted-publisher-service",
        "lease": "FORGED_SECRET_TOKEN",
    }
    result = publish_persistent(client, json.dumps(document), clock)
    assert result.diagnostic == "INVALID_ARTIFACT"
    assert api.mutations() == 0 and attempt_rows(paths[0]) == []
    assert "FORGED_SECRET" not in repr(result)


def test_retention_cannot_erase_authorization_history_within_artifact_lifetime(coordinated):
    _, _, _, _, api, backend, _, _ = coordinated
    backend.limits = replace(backend.limits, retention_seconds=60)
    assert publish(coordinated).diagnostic == "INVALID_PUBLISHER_LIMITS"
    assert api.mutations() == 0


def test_credential_installation_cannot_change_after_acquisition(coordinated):
    _, _, _, client, api, _, _, _ = coordinated

    def substitute(request):
        if request.method == "GET":
            credentials = client.http.credentials
            client.http.credentials = replace(
                credentials, binding=replace(credentials.binding, installation_id=42)
            )

    api.hook = substitute
    assert publish(coordinated).diagnostic == "GITHUB_INVALID_RESPONSE"
    assert api.mutations() == 0
    assert not any("/app/installations/42" in request.url for request in api.calls)
