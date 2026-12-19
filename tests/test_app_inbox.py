"""Real local SQLite admission/recovery and existing namespace dispatch regressions."""

from __future__ import annotations

import copy
import hashlib
import json
import multiprocessing
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest
from scripts.simulate_app_fixture import (
    DELIVERY,
    OTHER_DELIVERY,
    SECRET,
    Provider,
    Source,
    payload,
    raw,
    signature,
    synthetic_objects,
)

from helm_valuetrace.github_pr import app_dispatch, app_inbox
from helm_valuetrace.github_pr.app_dispatch import dispatch_once
from helm_valuetrace.github_pr.app_execution import AppExecutionProfile, execute_prepared
from helm_valuetrace.github_pr.app_inbox import (
    InboxError,
    InboxLimits,
    SQLiteAppInbox,
    profile_digest,
)
from helm_valuetrace.github_pr.app_ingress import AppIngressPolicy, GitHubAppIngress
from helm_valuetrace.github_pr.app_preparation import AppSourcePreparer, PreparedInputStore
from helm_valuetrace.github_pr.producer_identity.provider_contracts import ProviderPrincipal
from helm_valuetrace.github_pr.producer_identity.replay import SQLiteReplayStore
from helm_valuetrace.github_pr.publisher import publish_report
from helm_valuetrace.github_pr.secrets import Secret

CANARY = "SECRET_PROVIDER_EXCEPTION_7aebbe084"


@pytest.fixture
def rig(tmp_path):
    now = int(time.time())
    base, head, objects = synthetic_objects()
    document = payload(now=now, base=base, head=head)
    provider = Provider(document)
    policy = AppIngressPolicy(4, 3, 1, 2, "app-analysis-v1")
    profile = AppExecutionProfile(policy)
    principal = ProviderPrincipal("app-analysis-controller")
    private = tmp_path / "controller"
    private.mkdir(mode=0o700)
    path = private / "inbox.sqlite3"
    options = {"policy": policy, "execution_profile_sha256": profile_digest(profile)}
    inbox = SQLiteAppInbox.provision(path, **options)
    options["expected_database_id"] = inbox.database_id
    # Provisioning records SQLite's real clock as the durable floor. If a second
    # boundary passed since `now` was read (likely on a loaded host), a fake clock
    # starting at `now` would be a rollback and admission would fail closed.
    with sqlite3.connect(path) as db:
        floor = db.execute("SELECT floor FROM metadata").fetchone()[0]
    now = max(now, floor)
    value = SimpleNamespace(
        now=now,
        document=document,
        body=raw(document),
        policy=policy,
        profile=profile,
        provider=provider,
        principal=principal,
        inbox=inbox,
        path=path,
        options=options,
        source=Source(provider.observation.context, objects),
        objects=objects,
    )
    value.ingress = ingress_for(value)
    return value


def ingress_for(rig, *, inbox=None, contexts=None, clock=time.time):
    return GitHubAppIngress(
        policy=rig.policy,
        secret=Secret(SECRET),
        contexts=contexts or rig.provider,
        inbox=rig.inbox if inbox is None else inbox,
        principal=rig.principal,
        clock=clock,
    )


def admit(rig, *, body=None, guid=DELIVERY, ingress=None, signed=None):
    body = rig.body if body is None else body
    return (ingress or rig.ingress).receive_durable(
        body,
        signature=signature(body) if signed is None else signed,
        event="pull_request",
        delivery_id=guid,
    )


def dispatch(rig, **changes):
    options = {
        "inbox": rig.inbox,
        "contexts": rig.provider,
        "source": rig.source,
        "principal": rig.principal,
        "profile": rig.profile,
    }
    options.update(changes)
    return dispatch_once(**options)


def error(call, code):
    with pytest.raises(InboxError) as caught:
        call()
    assert caught.value.code == code
    assert CANARY not in str(caught.value)
    assert caught.value.__context__ is None and caught.value.__cause__ is None


def clock(monkeypatch, rig):
    value = [rig.now]
    monkeypatch.setattr(app_inbox, "_server_now", lambda _db: value[0])
    rig.ingress = ingress_for(rig, clock=lambda: value[0])
    return value


def sql(rig, statement, parameters=()):
    with sqlite3.connect(rig.path) as db:
        return db.execute(statement, parameters).fetchall()


def crash(path, options, operation, phase, request=None):
    """Spawned process dies without SQLite.close, exercising rollback journal recovery."""
    inbox = SQLiteAppInbox(path, **options)
    inbox._fault = lambda point: os._exit(37) if point == operation + ":" + phase else None
    if operation == "admit":
        inbox._admit_verified(request)
    else:
        inbox.claim()
    os._exit(38)


def crash_during_dispatch(path, options, document, objects, profile):
    inbox = SQLiteAppInbox(path, **options)
    # The real isolated worker completes, then the controller dies before its
    # report transaction commits. Recovery must repeat analysis, not invent success.
    inbox._fault = lambda point: os._exit(37) if point == "complete:before_commit" else None
    provider = Provider(document)
    dispatch_once(
        inbox=inbox,
        contexts=provider,
        source=Source(provider.observation.context, objects),
        principal=ProviderPrincipal("app-analysis-controller"),
        profile=profile,
    )
    os._exit(38)


def kill_process(rig, operation, phase, request=None):
    process = multiprocessing.get_context("spawn").Process(
        target=crash, args=(rig.path, rig.options, operation, phase, request)
    )
    process.start()
    process.join(15)
    if process.is_alive():
        process.kill()
        process.join(5)
        pytest.fail("crash fixture exceeded deadline")
    assert process.exitcode == 37


def prepared_result(rig, claim):
    store = PreparedInputStore()
    preparer = AppSourcePreparer(
        policy=rig.policy,
        contexts=rig.provider,
        source=rig.source,
        store=store,
        principal=rig.principal,
    )
    worker = preparer.prepare(claim.request)
    try:
        result = execute_prepared(worker, store=store, profile=rig.profile)
        assert result.analysis_completed and result.integrity_verified, result.diagnostic
        return worker, result
    finally:
        store.close()


def test_admission_and_restart_preserve_immutable_context(rig):
    admitted = admit(rig)
    assert admitted.status == "accepted"
    restarted = SQLiteAppInbox(rig.path, **rig.options)
    view = restarted.inspect(admitted.work_id)
    assert view.state == "PENDING" and view.attempts == 0
    assert view.request.context == rig.provider.observation.context
    assert view.request.body_sha256 == hashlib.sha256(rig.body).hexdigest()
    assert view.request.analysis_policy_version == rig.policy.analysis_policy_version
    assert sql(rig, "PRAGMA integrity_check") == [("ok",)]


def test_identical_duplicate_and_unsigned_guid_alias_share_work(rig):
    accepted = admit(rig)
    assert admit(rig).status == "duplicate"
    alias = admit(rig, guid=OTHER_DELIVERY)
    assert alias.status == "duplicate" and alias.work_id == accepted.work_id
    assert sql(rig, "SELECT COUNT(*) FROM work") == [(1,)]
    assert sql(rig, "SELECT COUNT(*) FROM deliveries") == [(2,)]


def test_concurrent_duplicate_admission(rig):
    def submit(_index):
        inbox = SQLiteAppInbox(rig.path, **rig.options)
        return admit(rig, ingress=ingress_for(rig, inbox=inbox))

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(submit, range(24)))
    assert sum(r.status == "accepted" for r in results) == 1
    assert sum(r.status == "duplicate" for r in results) == 23
    assert len({r.work_id for r in results}) == 1
    assert sql(rig, "SELECT COUNT(*) FROM work") == [(1,)]


def test_authenticated_conflicting_delivery_rejected_without_second_work(rig):
    accepted = admit(rig)
    changed = copy.deepcopy(rig.document)
    changed["ignored_authenticated_field"] = "different"
    rejected = admit(rig, body=raw(changed))
    assert rejected.status == "rejected" and rejected.diagnostic == "DELIVERY_CONFLICT"
    assert rig.inbox.inspect(accepted.work_id).state == "PENDING"
    assert sql(rig, "SELECT COUNT(*) FROM work") == [(1,)]


@pytest.mark.parametrize("failure", ["signature", "installation", "repository", "pr", "expired"])
def test_invalid_webhook_cannot_poison_inbox(rig, failure):
    document = copy.deepcopy(rig.document)
    signed = None
    if failure == "signature":
        signed = "sha256=" + "0" * 64
    elif failure == "installation":
        document["installation"]["id"] = 99
    elif failure == "repository":
        document["repository"]["id"] = 99
    elif failure == "pr":
        document["pull_request"]["id"] = 99
    else:
        document = payload(now=rig.now - rig.policy.max_event_seconds - 1)
    rejected = admit(rig, body=raw(document), signed=signed)
    assert rejected.status == "rejected"
    assert sql(rig, "SELECT COUNT(*) FROM work") == [(0,)]
    assert sql(rig, "SELECT COUNT(*) FROM deliveries") == [(0,)]
    assert admit(rig).status == "accepted"


@pytest.mark.parametrize("phase,expected", [("before_commit", 0), ("after_commit", 1)])
def test_process_crash_at_admission_commit_boundary(rig, phase, expected):
    request = rig.ingress._verified_request(
        rig.body, signature=signature(rig.body), event="pull_request", delivery_id=DELIVERY
    )
    kill_process(rig, "admit", phase, request)
    rig.inbox = SQLiteAppInbox(rig.path, **rig.options)
    assert sql(rig, "SELECT COUNT(*) FROM work") == [(expected,)]
    result = admit(rig, ingress=ingress_for(rig))
    assert result.status == ("duplicate" if expected else "accepted")
    assert rig.inbox.inspect(result.work_id).state == "PENDING"


@pytest.mark.parametrize("phase", ["before_commit", "after_commit"])
def test_failed_admission_response_never_claims_false_success(rig, monkeypatch, phase):
    def fault(point):
        if point == "admit:" + phase:
            raise RuntimeError(CANARY)

    monkeypatch.setattr(rig.inbox, "_fault", fault)
    assert admit(rig).status == "unavailable"
    monkeypatch.setattr(rig.inbox, "_fault", lambda _: None)
    assert admit(rig).status == ("accepted" if phase == "before_commit" else "duplicate")


def test_partial_old_replay_failure_is_superseded_by_one_transaction(rig, monkeypatch):
    replay = SQLiteReplayStore(rig.path.parent / "old-replay.sqlite3")
    original = replay.consume
    calls = []

    def partial(*args):
        calls.append(args)
        if len(calls) == 2:
            raise RuntimeError(CANARY)
        return original(*args)

    legacy = GitHubAppIngress(
        policy=rig.policy,
        secret=Secret(SECRET),
        contexts=rig.provider,
        replay=replay,
        principal=rig.principal,
    )
    monkeypatch.setattr(replay, "consume", partial)
    from helm_valuetrace.github_pr.producer_identity.errors import IdentityVerificationError

    with pytest.raises(IdentityVerificationError):
        legacy.receive(
            rig.body, signature=signature(rig.body), event="pull_request", delivery_id=DELIVERY
        )
    # The legacy reservation remains consumed; this is a separate offline store,
    # not a production migration or permission to reset legacy replay protection.
    assert admit(rig).status == "accepted"
    assert admit(rig).status == "duplicate"
    assert sql(rig, "SELECT COUNT(*) FROM work") == [(1,)]


@pytest.mark.parametrize("outage", ["missing", "mode", "locked", "corrupt"])
def test_database_unavailability_has_no_false_admission(rig, outage):
    held = None
    if outage == "missing":
        rig.path.rename(rig.path.with_suffix(".saved"))
    elif outage == "mode":
        rig.path.chmod(0o644)
    elif outage == "locked":
        held = sqlite3.connect(rig.path)
        held.execute("BEGIN IMMEDIATE")
    else:
        rig.path.write_bytes(b"not a database")
    try:
        result = admit(rig)
        assert result.status == "unavailable" and result.work_id is None
    finally:
        if held:
            held.close()


def test_concurrent_atomic_claim_and_opaque_owner(rig):
    work_id = admit(rig).work_id
    with ThreadPoolExecutor(max_workers=8) as pool:
        claims = list(pool.map(lambda _: rig.inbox.claim(), range(16)))
    winners = [c for c in claims if c is not None]
    assert len(winners) == 1 and winners[0].work_id == work_id
    assert rig.inbox.inspect(work_id).attempts == 1
    assert winners[0]._owner._verifier() not in repr(winners[0])
    assert winners[0].request.body_sha256 not in repr(winners[0])


@pytest.mark.parametrize("phase,state", [("before_commit", "PENDING"), ("after_commit", "RUNNING")])
def test_claim_crash_survives_restart(rig, phase, state):
    work_id = admit(rig).work_id
    kill_process(rig, "claim", phase)
    restarted = SQLiteAppInbox(rig.path, **rig.options)
    assert restarted.inspect(work_id).state == state


def test_expired_lease_recovery_and_generation_fencing(rig, monkeypatch):
    now = clock(monkeypatch, rig)
    work_id = admit(rig).work_id
    old = rig.inbox.claim()
    now[0] = old.expires_at
    rig.inbox = SQLiteAppInbox(rig.path, **rig.options)
    assert rig.inbox.claim() is None  # bounded backoff first
    now[0] += rig.inbox.limits.backoff_seconds
    new = rig.inbox.claim()
    assert new.generation == old.generation + 1 and new.work_id == work_id
    error(lambda: rig.inbox.check_claim(old), "LEASE_LOST")
    error(lambda: rig.inbox.fail(old, diagnostic="DISPATCH_FAILED"), "LEASE_LOST")
    assert rig.inbox.check_claim(new)


def test_crash_recovery_is_bounded_to_terminal_failure(rig, monkeypatch):
    now = clock(monkeypatch, rig)
    work_id = admit(rig).work_id
    for attempt in range(1, rig.inbox.limits.max_attempts + 1):
        claim = rig.inbox.claim()
        assert claim.generation == attempt
        now[0] = claim.expires_at
        rig.inbox.cleanup()
        now[0] += rig.inbox._backoff(attempt)
    assert rig.inbox.inspect(work_id).state == "FAILED"
    assert rig.inbox.inspect(work_id).diagnostic == "RETRY_EXHAUSTED"
    assert rig.inbox.claim() is None


@pytest.mark.parametrize(
    "retryable,cancelled,state",
    [(True, False, "PENDING"), (False, False, "FAILED"), (False, True, "CANCELLED")],
)
def test_explicit_failure_transitions(rig, retryable, cancelled, state):
    work_id = admit(rig).work_id
    claim = rig.inbox.claim()
    assert (
        rig.inbox.fail(
            claim, diagnostic="PROVIDER_UNAVAILABLE", retryable=retryable, cancelled=cancelled
        )
        == state
    )
    assert rig.inbox.inspect(work_id).state == state
    error(lambda: rig.inbox.check_claim(claim), "LEASE_LOST")


def test_retry_backoff_and_attempt_limit(rig, monkeypatch):
    now = clock(monkeypatch, rig)
    work_id = admit(rig).work_id
    for attempt in range(1, rig.inbox.limits.max_attempts + 1):
        claim = rig.inbox.claim()
        state = rig.inbox.fail(claim, diagnostic="PROVIDER_TIMEOUT", retryable=True)
        if attempt < rig.inbox.limits.max_attempts:
            assert state == "PENDING" and rig.inbox.claim() is None
            now[0] = rig.inbox.inspect(work_id).available_at
        else:
            assert state == "FAILED"
    assert rig.inbox.claim() is None


@pytest.mark.parametrize(
    "field,value",
    [("head_sha", "c" * 40), ("base_sha", "c" * 40), ("pull_request", 8), ("pull_request_id", 88)],
)
def test_stale_pr_work_cancelled_before_worker(rig, field, value):
    work_id = admit(rig).work_id
    rig.provider.observation = replace(
        rig.provider.observation,
        context=replace(rig.provider.observation.context, **{field: value}),
    )
    result = dispatch(rig)
    assert result.status == "cancelled" and result.diagnostic == "STALE_CONTEXT"
    assert rig.inbox.inspect(work_id).state == "CANCELLED" and not rig.source.calls


@pytest.mark.parametrize(
    "field,value",
    [
        ("installation_id", 99),
        ("repository_id", 99),
        ("app_id", 99),
        ("repository_selected", False),
        ("installation_suspended", True),
        ("pull_request_open", False),
    ],
)
def test_revoked_or_cross_tenant_context_cancels(rig, field, value):
    work_id = admit(rig).work_id
    rig.provider.observation = replace(rig.provider.observation, **{field: value})
    assert dispatch(rig).status == "cancelled"
    assert rig.inbox.inspect(work_id).diagnostic == "INVALID_SCOPE"


@pytest.mark.parametrize(
    "field,value",
    [
        ("installation_id", 99),
        ("repository_id", 99),
        ("app_id", 99),
        ("analysis_policy_version", "other"),
    ],
)
def test_store_reopen_scope_or_policy_mismatch(rig, field, value):
    options = dict(rig.options, policy=replace(rig.policy, **{field: value}))
    error(lambda: SQLiteAppInbox(rig.path, **options), "INBOX_POLICY_MISMATCH")


def test_changed_execution_profile_cannot_claim_work(rig):
    work_id = admit(rig).work_id
    assert (
        dispatch(rig, profile=replace(rig.profile, chart="different")).diagnostic
        == "INBOX_POLICY_MISMATCH"
    )
    assert rig.inbox.inspect(work_id).attempts == 0


def test_provider_outage_safe_retry_and_confidential_diagnostics(rig, monkeypatch):
    work_id = admit(rig).work_id

    def unavailable(**_kwargs):
        raise RuntimeError(CANARY + "/customer/path?token=secret")

    monkeypatch.setattr(rig.provider, "current", unavailable)
    assert admit(rig).status == "unavailable"
    result = dispatch(rig)
    assert result.status == "pending" and result.diagnostic == "PROVIDER_UNAVAILABLE"
    assert CANARY.encode() not in rig.path.read_bytes()
    assert rig.inbox.inspect(work_id).diagnostic == "PROVIDER_UNAVAILABLE"


def test_unknown_failure_diagnostic_is_never_persisted(rig):
    work_id = admit(rig).work_id
    rig.inbox.fail(rig.inbox.claim(), diagnostic=CANARY)
    assert rig.inbox.inspect(work_id).diagnostic == "DISPATCH_FAILED"
    assert CANARY.encode() not in rig.path.read_bytes()


def test_expired_original_request_requires_fresh_independent_reauthorization(rig, monkeypatch):
    now = clock(monkeypatch, rig)
    work_id = admit(rig).work_id
    original = rig.inbox.inspect(work_id).request
    now[0] = original.expires_at + 1
    claim = rig.inbox.claim()
    rig.provider.observation = replace(rig.provider.observation, observed_at=now[0])
    store = PreparedInputStore()
    try:
        preparer = AppSourcePreparer(
            policy=rig.policy,
            contexts=rig.provider,
            source=rig.source,
            store=store,
            principal=rig.principal,
            clock=lambda: now[0],
        )
        from helm_valuetrace.github_pr.producer_identity.errors import IdentityVerificationError

        with pytest.raises(IdentityVerificationError):
            preparer.prepare(original)
        renewed = preparer._renew_admitted(original, lease_expires_at=claim.expires_at)
        assert renewed.expires_at > original.expires_at
        assert preparer.prepare(renewed).base_sha == original.context.base_sha
        assert rig.inbox.inspect(work_id).request == original
    finally:
        store.close()


def test_reauthorization_cannot_extend_a_lost_lease(rig, monkeypatch):
    now = clock(monkeypatch, rig)
    admit(rig)
    claim = rig.inbox.claim()
    now[0] = claim.expires_at
    error(lambda: rig.inbox.check_claim(claim), "LEASE_LOST")


def test_retention_does_not_delete_active_work_at_webhook_expiry(rig, monkeypatch):
    now = clock(monkeypatch, rig)
    work_id = admit(rig).work_id
    now[0] += rig.policy.request_seconds + rig.policy.max_event_seconds + 1
    assert rig.inbox.cleanup() == (0, 0)
    assert rig.inbox.inspect(work_id).state == "PENDING"
    assert admit(rig).status == "rejected"  # expiration never grants replay authorization
    assert rig.inbox.claim().work_id == work_id


def test_terminal_retention_deduplication_then_bounded_cleanup(rig, monkeypatch):
    now = clock(monkeypatch, rig)
    work_id = admit(rig).work_id
    rig.inbox.fail(rig.inbox.claim(), diagnostic="ANALYSIS_INVALID_INPUT")
    assert admit(rig).status == "duplicate"
    retain = rig.inbox.inspect(work_id).retain_until
    now[0] = retain - 1
    assert rig.inbox.cleanup() == (0, 0)
    now[0] += 1
    assert rig.inbox.cleanup() == (0, 1)
    assert rig.inbox.inspect(work_id) is None
    assert sql(rig, "SELECT COUNT(*) FROM deliveries") == [(0,)]
    assert admit(rig).status == "rejected"


def test_queue_age_cancels_without_webhook_based_deletion(rig, monkeypatch):
    now = clock(monkeypatch, rig)
    work_id = admit(rig).work_id
    now[0] += rig.inbox.limits.work_seconds
    assert rig.inbox.cleanup() == (1, 0)
    assert rig.inbox.inspect(work_id).state == "CANCELLED"
    assert rig.inbox.inspect(work_id).diagnostic == "WORK_EXPIRED"


@pytest.mark.parametrize("operation", ["claim", "cleanup", "inspect", "admit", "restart"])
def test_backward_clock_fails_closed_across_restart(rig, monkeypatch, operation):
    now = clock(monkeypatch, rig)
    work_id = admit(rig).work_id
    now[0] -= 1
    if operation == "admit":
        assert admit(rig).status == "rejected"  # context timestamp is now in the future
        original = json.loads(sql(rig, "SELECT request FROM work")[0][0])
        from helm_valuetrace.github_pr.app_inbox import _decode_request

        error(
            lambda: rig.inbox._admit_verified(_decode_request(json.dumps(original))),
            "CLOCK_ROLLBACK",
        )
    else:
        if operation == "restart":
            rig.inbox = SQLiteAppInbox(rig.path, **rig.options)
            operation = "claim"
        error(
            lambda: (
                rig.inbox.inspect(work_id)
                if operation == "inspect"
                else getattr(rig.inbox, operation)()
            ),
            "CLOCK_ROLLBACK",
        )
    now[0] += 1
    assert rig.inbox.inspect(work_id).state == "PENDING"


@pytest.mark.parametrize("capacity", ["work", "aliases"])
def test_capacity_backpressure_preserves_active_jobs(rig, capacity):
    private = rig.path.parent / "bounded"
    private.mkdir(mode=0o700)
    limits = InboxLimits(max_work_items=1, max_delivery_ids=1 if capacity == "aliases" else 2)
    inbox = SQLiteAppInbox.provision(
        private / "inbox.db",
        policy=rig.policy,
        execution_profile_sha256=profile_digest(rig.profile),
        limits=limits,
    )
    ingress = ingress_for(rig, inbox=inbox)
    accepted = admit(rig, ingress=ingress)
    changed = copy.deepcopy(rig.document)
    if capacity == "work":
        changed["different"] = True
    result = admit(rig, ingress=ingress, guid=OTHER_DELIVERY, body=raw(changed))
    assert result.status == "unavailable" and result.diagnostic == "INBOX_CAPACITY"
    assert inbox.inspect(accepted.work_id).state == "PENDING"
    assert admit(rig, ingress=ingress).status == "duplicate"


@pytest.mark.parametrize("invalid", ["parent", "symlink", "hardlink", "wal", "missing_schema"])
def test_private_store_requirements(rig, invalid):
    if invalid == "parent":
        rig.path.parent.chmod(0o755)
    elif invalid == "symlink":
        rig.path.rename(rig.path.with_suffix(".saved"))
        rig.path.symlink_to(rig.path.with_suffix(".saved"))
    elif invalid == "hardlink":
        os.link(rig.path, rig.path.with_suffix(".link"))
    elif invalid == "wal":
        sql(rig, "PRAGMA journal_mode=WAL")
    else:
        rig.path.write_bytes(b"")
    error(lambda: SQLiteAppInbox(rig.path, **rig.options), "INBOX_UNAVAILABLE")


def test_real_isolated_dispatch_and_durable_exact_report(rig):
    work_id = admit(rig).work_id
    # No credentials or administrative objects go to execute_prepared's worker request.
    result = dispatch(rig)
    assert result.status == "completed", result
    restarted = SQLiteAppInbox(rig.path, **rig.options)
    report = restarted.load_report(work_id, profile=rig.profile)
    assert (
        report.analysis_completed and report.integrity_verified and not report.publication_approved
    )
    assert report.isolation_profile == "app-synthetic-bubblewrap-v1"
    assert hashlib.sha256(report.analysis_json.encode("ascii")).hexdigest() == report.json_sha256
    assert hashlib.sha256(report.markdown.encode()).hexdigest() == report.markdown_sha256
    assert json.loads(report.analysis_json)["summary"]["changed_paths"] == 1
    assert restarted.inspect(work_id).completed_at is not None
    assert dispatch(rig).status == "idle"
    assert admit(rig).work_id == work_id
    assert sql(rig, "SELECT COUNT(*) FROM work WHERE state='COMPLETED'") == [(1,)]


@pytest.mark.parametrize(
    "field,value",
    [
        ("json_sha256", "0" * 64),
        ("markdown_sha256", "0" * 64),
        ("markdown", "modified"),
        ("publication_approved", True),
        ("analysis_completed", False),
        ("integrity_verified", False),
    ],
)
def test_invalid_result_never_commits(rig, field, value):
    work_id = admit(rig).work_id
    claim = rig.inbox.claim()
    worker, report = prepared_result(rig, claim)
    error(
        lambda: rig.inbox.complete(
            claim, worker=worker, result=replace(report, **{field: value}), profile=rig.profile
        ),
        "REPORT_INTEGRITY_FAILED",
    )
    assert rig.inbox.inspect(work_id).state == "RUNNING"


def test_repeated_execution_same_bytes_is_idempotent_and_conflicts_rejected(rig):
    work_id = admit(rig).work_id
    claim = rig.inbox.claim()
    worker, report = prepared_result(rig, claim)
    assert (
        rig.inbox.complete(claim, worker=worker, result=report, profile=rig.profile) == "completed"
    )
    assert (
        rig.inbox.complete(claim, worker=worker, result=report, profile=rig.profile) == "duplicate"
    )
    assert rig.inbox.load_report(work_id, profile=rig.profile) == report


def test_expired_worker_cannot_commit_a_valid_result(rig, monkeypatch):
    now = clock(monkeypatch, rig)
    work_id = admit(rig).work_id
    old = rig.inbox.claim()
    worker, report = prepared_result(rig, old)
    now[0] = old.expires_at
    error(
        lambda: rig.inbox.complete(old, worker=worker, result=report, profile=rig.profile),
        "LEASE_LOST",
    )
    rig.inbox.cleanup()
    now[0] = rig.inbox.inspect(work_id).available_at
    newer = rig.inbox.claim()
    error(
        lambda: rig.inbox.complete(old, worker=worker, result=report, profile=rig.profile),
        "LEASE_LOST",
    )
    assert rig.inbox.check_claim(newer)


@pytest.mark.parametrize(
    "phase,state", [("before_commit", "RUNNING"), ("after_commit", "COMPLETED")]
)
def test_report_commit_transaction_failure(rig, monkeypatch, phase, state):
    work_id = admit(rig).work_id
    claim = rig.inbox.claim()
    worker, report = prepared_result(rig, claim)

    def fault(point):
        if point == "complete:" + phase:
            raise RuntimeError(CANARY)

    monkeypatch.setattr(rig.inbox, "_fault", fault)
    error(
        lambda: rig.inbox.complete(claim, worker=worker, result=report, profile=rig.profile),
        "INBOX_UNAVAILABLE",
    )
    monkeypatch.setattr(rig.inbox, "_fault", lambda _: None)
    assert rig.inbox.inspect(work_id).state == state
    assert rig.inbox.complete(claim, worker=worker, result=report, profile=rig.profile) == (
        "completed" if phase == "before_commit" else "duplicate"
    )


@pytest.mark.parametrize("tamper", ["digest", "bytes", "context"])
def test_report_reload_independently_rejects_disk_corruption(rig, tamper):
    work_id = admit(rig).work_id
    assert dispatch(rig).status == "completed"
    row = sql(rig, "SELECT result,worker FROM work")[0]
    result, worker = map(json.loads, row)
    if tamper == "digest":
        result["json_sha256"] = "0" * 64
    elif tamper == "bytes":
        result["analysis_json"] += " "
    else:
        worker["repository_id"] = 99
    sql(rig, "UPDATE work SET result=?,worker=?", (json.dumps(result), json.dumps(worker)))
    error(lambda: rig.inbox.load_report(work_id, profile=rig.profile), "REPORT_INTEGRITY_FAILED")


def test_force_push_during_analysis_cancels_report_commit(rig, monkeypatch):
    work_id = admit(rig).work_id
    real = app_dispatch.execute_prepared

    def run(*args, **kwargs):
        result = real(*args, **kwargs)
        assert result.analysis_completed
        rig.provider.observation = replace(
            rig.provider.observation,
            context=replace(rig.provider.observation.context, head_sha="c" * 40),
        )
        return result

    monkeypatch.setattr(app_dispatch, "execute_prepared", run)
    assert dispatch(rig).status == "cancelled"
    assert rig.inbox.inspect(work_id).state == "CANCELLED"
    assert sql(rig, "SELECT result FROM work") == [(None,)]


@pytest.mark.parametrize(
    "diagnostic,state",
    [
        ("EXECUTION_TIME_LIMIT", "pending"),
        ("APP_ISOLATION_UNAVAILABLE", "pending"),
        ("UNSUPPORTED_GIT_ENTRY", "failed"),
    ],
)
def test_analysis_failures_use_bounded_dispatch_policy(rig, monkeypatch, diagnostic, state):
    from helm_valuetrace.git_analysis.report import failure
    from helm_valuetrace.github_pr.app_execution import _local_result
    from helm_valuetrace.snapshot_analysis import AnalysisOutcome

    admit(rig)

    def run(worker, *, profile, **_kwargs):
        return _local_result(
            failure(AnalysisOutcome.INVALID_INPUT, diagnostic, profile.limits.max_report_bytes),
            worker,
            profile,
            "unavailable",
            diagnostic,
        )

    monkeypatch.setattr(app_dispatch, "execute_prepared", run)
    assert dispatch(rig).status == state


def test_attempted_publication_stays_disabled(rig):
    work_id = admit(rig).work_id
    assert dispatch(rig).status == "completed"
    report = rig.inbox.load_report(work_id, profile=rig.profile)

    class Forbidden:
        def authenticated_bot(self):
            pytest.fail("publication client called")

    result = publish_report(
        report.analysis_json,
        expected_context=None,
        bot=None,
        artifact_id=0,
        client=Forbidden(),
        enabled=True,
    )
    assert result.diagnostic == "LIVE_PUBLICATION_DISABLED" and report.publication_approved is False


def test_no_credentials_body_or_source_paths_in_pending_storage(rig):
    work_id = admit(rig).work_id
    request = rig.inbox.inspect(work_id).request
    assert not any(
        key in asdict(request) for key in ("token", "secret", "signing_key", "clone_url", "path")
    )
    assert SECRET.encode() not in rig.path.read_bytes()
    assert rig.body not in rig.path.read_bytes()


def test_crashed_dispatch_repeats_real_analysis_and_commits_once(rig, monkeypatch):
    from helm_valuetrace.github_pr import app_preparation

    work_id = admit(rig).work_id
    process = multiprocessing.get_context("spawn").Process(
        target=crash_during_dispatch,
        args=(rig.path, rig.options, rig.document, rig.objects, rig.profile),
    )
    process.start()
    process.join(15)
    if process.is_alive():
        process.kill()
        process.join(5)
        pytest.fail("dispatch crash exceeded deadline")
    assert process.exitcode == 37
    rig.inbox = SQLiteAppInbox(rig.path, **rig.options)
    view = rig.inbox.inspect(work_id)
    assert view.state == "RUNNING" and sql(rig, "SELECT result FROM work") == [(None,)]
    now = clock(monkeypatch, rig)
    now[0] = view.lease_until
    rig.inbox.cleanup()
    now[0] = rig.inbox.inspect(work_id).available_at
    # Keep parent/worker TTLs within the existing 120 second protocol maximum.
    monkeypatch.setattr(app_preparation, "now_seconds", lambda _: now[0])
    monkeypatch.setattr(time, "time", lambda: now[0])
    rig.provider.observation = replace(rig.provider.observation, observed_at=now[0])
    # Shorten only this test's renewed TTL so a virtual lease-expiry jump
    # also stays within the real child process's 120 second expiry protocol.
    original_renew = AppSourcePreparer._renew_admitted

    def renew(self, request, **kwargs):
        refreshed = original_renew(self, request, **kwargs)
        return replace(refreshed, expires_at=min(refreshed.expires_at, now[0] + 20))

    monkeypatch.setattr(AppSourcePreparer, "_renew_admitted", renew)
    assert dispatch(rig).status == "completed"
    assert rig.inbox.inspect(work_id).attempts == 2
    assert rig.inbox.load_report(work_id, profile=rig.profile).analysis_completed
    assert dispatch(rig).status == "idle"


def test_valid_but_different_report_cannot_overwrite_success(rig):
    from helm_valuetrace.github_pr.app_execution import verify_local_result
    from helm_valuetrace.pr_reporting import render_pr_report
    from helm_valuetrace.snapshot_analysis.report import encode_bounded

    work_id = admit(rig).work_id
    claim = rig.inbox.claim()
    worker, report = prepared_result(rig, claim)
    rig.inbox.complete(claim, worker=worker, result=report, profile=rig.profile)
    document = json.loads(report.analysis_json)
    document["metadata"]["input_bytes"] += 1
    encoded = encode_bounded(document, rig.profile.limits.max_report_bytes)
    markdown = render_pr_report(encoded).markdown
    other = replace(
        report,
        analysis_json=encoded,
        markdown=markdown,
        json_sha256=hashlib.sha256(encoded.encode("ascii")).hexdigest(),
        markdown_sha256=hashlib.sha256(markdown.encode()).hexdigest(),
    )
    assert verify_local_result(other, worker, rig.profile)
    error(
        lambda: rig.inbox.complete(claim, worker=worker, result=other, profile=rig.profile),
        "RESULT_CONFLICT",
    )
    assert rig.inbox.load_report(work_id, profile=rig.profile) == report


def test_noncanonical_json_with_correct_digest_rejected(rig):
    work_id = admit(rig).work_id
    claim = rig.inbox.claim()
    worker, report = prepared_result(rig, claim)
    encoded = report.analysis_json + " "
    modified = replace(
        report, analysis_json=encoded, json_sha256=hashlib.sha256(encoded.encode()).hexdigest()
    )
    error(
        lambda: rig.inbox.complete(claim, worker=worker, result=modified, profile=rig.profile),
        "REPORT_INTEGRITY_FAILED",
    )
    assert rig.inbox.inspect(work_id).state == "RUNNING"


def test_result_storage_limit_leaves_work_recoverable(rig):
    bounded = rig.path.parent / "reports"
    bounded.mkdir(mode=0o700)
    rig.inbox = SQLiteAppInbox.provision(
        bounded / "inbox.db",
        policy=rig.policy,
        execution_profile_sha256=profile_digest(rig.profile),
        limits=InboxLimits(max_result_bytes=2048),
    )
    work_id = admit(rig, ingress=ingress_for(rig)).work_id
    claim = rig.inbox.claim()
    worker, report = prepared_result(rig, claim)
    error(
        lambda: rig.inbox.complete(claim, worker=worker, result=report, profile=rig.profile),
        "RESULT_BYTES_LIMIT",
    )
    assert rig.inbox.inspect(work_id).state == "RUNNING"


def test_cleanup_batches_and_never_silently_discards_active_work(rig, monkeypatch):
    now = clock(monkeypatch, rig)
    directory = rig.path.parent / "batch"
    directory.mkdir(mode=0o700)
    rig.inbox = SQLiteAppInbox.provision(
        directory / "inbox.db",
        policy=rig.policy,
        execution_profile_sha256=profile_digest(rig.profile),
        limits=InboxLimits(cleanup_batch=1),
    )
    ingress = ingress_for(rig, clock=lambda: now[0])
    ids = []
    for index in range(3):
        doc = dict(rig.document, unique=index)
        guid = f"11111111-2222-4333-8444-{index:012d}"
        ids.append(admit(rig, ingress=ingress, body=raw(doc), guid=guid).work_id)
        rig.inbox.fail(rig.inbox.claim(), diagnostic="ANALYSIS_INVALID_INPUT")
    now[0] = rig.now + rig.inbox.limits.retention_seconds
    assert rig.inbox.cleanup() == (0, 1)
    assert sum(rig.inbox.inspect(work_id) is not None for work_id in ids) == 2
    assert rig.inbox.cleanup() == (0, 1)
    assert rig.inbox.cleanup() == (0, 1)


def test_inbox_cannot_reside_in_worker_runtime_mount(rig, monkeypatch):
    monkeypatch.setattr(app_inbox.sys, "prefix", str(rig.path.parent))
    location = rig.path.parent / "worker-visible.db"
    error(lambda: SQLiteAppInbox(location, **rig.options), "INBOX_UNAVAILABLE")
    assert not location.exists()


def test_worker_transport_has_no_inbox_capability_or_controller_mount(rig, monkeypatch):
    from helm_valuetrace.github_pr.isolation_worker import command
    from helm_valuetrace.snapshot_analysis import runner

    real_exchange = runner._exchange
    from helm_valuetrace.github_pr import app_execution

    seen = []

    def exchange(payload, limits, deadline, **kwargs):
        arguments = command(kwargs["worker_options"])
        seen.append(arguments)
        assert str(rig.path.parent) not in " ".join(arguments)
        assert "inbox" not in kwargs["worker_options"]["control"]
        assert SECRET.encode() not in payload
        return real_exchange(payload, limits, deadline, **kwargs)

    monkeypatch.setattr(app_execution, "_exchange", exchange)
    admit(rig)
    assert dispatch(rig).status == "completed"
    assert seen


# Step 10H corrections: actual SQLite startup/crash boundaries and dispatcher
# classification. Existing worker/authorization checks remain exercised above.
def provision_options(rig):
    return {k: v for k, v in rig.options.items() if k != "expected_database_id"}


@pytest.mark.parametrize("defect", ["digest", "publication", "size"])
def test_dispatch_permanent_report_failure_preserves_original_reason(rig, monkeypatch, defect):
    if defect == "size":
        parent = rig.path.parent / "small-result"
        parent.mkdir(mode=0o700)
        rig.inbox = SQLiteAppInbox.provision(
            parent / "inbox.db", **provision_options(rig), limits=InboxLimits(max_result_bytes=2048)
        )
        rig.ingress = ingress_for(rig)
    work_id = admit(rig).work_id
    real = app_dispatch.execute_prepared
    calls = []

    def execute(*args, **kwargs):
        calls.append(True)
        report = real(*args, **kwargs)
        assert report.analysis_completed and report.integrity_verified
        if defect == "digest":
            return replace(report, json_sha256="0" * 64)
        if defect == "publication":
            return replace(report, publication_approved=True)
        return report

    monkeypatch.setattr(app_dispatch, "execute_prepared", execute)
    result = dispatch(rig)
    expected = "RESULT_BYTES_LIMIT" if defect == "size" else "REPORT_INTEGRITY_FAILED"
    assert result.status == "failed" and result.diagnostic == expected
    view = rig.inbox.inspect(work_id)
    assert view.state == "FAILED" and view.attempts == 1 and view.diagnostic == expected
    assert dispatch(rig).status == "idle" and calls == [True]
    error(lambda: rig.inbox.load_report(work_id, profile=rig.profile), "INVALID_INBOX_REQUEST")


@pytest.mark.parametrize(
    "phase,state", [("before_commit", "RUNNING"), ("after_commit", "COMPLETED")]
)
def test_dispatch_uncertain_report_commit_remains_recoverable(rig, monkeypatch, phase, state):
    work_id = admit(rig).work_id

    def fault(point):
        if point == "complete:" + phase:
            raise OSError(CANARY)

    monkeypatch.setattr(rig.inbox, "_fault", fault)
    result = dispatch(rig)
    assert result.status == "unavailable" and result.diagnostic == "INBOX_UNAVAILABLE"
    monkeypatch.setattr(rig.inbox, "_fault", lambda _: None)
    restarted = SQLiteAppInbox(rig.path, **rig.options)
    assert restarted.inspect(work_id).state == state
    assert restarted.inspect(work_id).diagnostic is None
    if state == "COMPLETED":
        assert restarted.load_report(work_id, profile=rig.profile).integrity_verified
        assert restarted.claim() is None


def test_dispatch_permanent_failure_is_still_fenced(rig, monkeypatch):
    now = clock(monkeypatch, rig)
    work_id = admit(rig).work_id
    real = rig.inbox.complete
    newer = []

    def reject_after_reassignment(claim, **kwargs):
        now[0] = claim.expires_at
        rig.inbox.cleanup()
        now[0] = rig.inbox.inspect(work_id).available_at
        newer.append(rig.inbox.claim())
        return real(claim, **dict(kwargs, result=replace(kwargs["result"], json_sha256="0" * 64)))

    monkeypatch.setattr(rig.inbox, "complete", reject_after_reassignment)
    assert dispatch(rig).status == "lost"
    assert rig.inbox.check_claim(newer[0])
    assert rig.inbox.inspect(work_id).state == "RUNNING"
    assert rig.inbox.inspect(work_id).diagnostic is None


def test_missing_established_inbox_restart_never_reprovisions(rig):
    work_id = admit(rig).work_id
    floor = sql(rig, "SELECT floor FROM metadata")[0][0]
    saved = rig.path.with_suffix(".saved")
    rig.path.rename(saved)
    error(lambda: SQLiteAppInbox(rig.path, **rig.options), "INBOX_MISSING")
    assert not rig.path.exists()
    saved.rename(rig.path)
    reopened = SQLiteAppInbox(rig.path, **rig.options)
    assert reopened.inspect(work_id).state == "PENDING"
    assert sql(rig, "SELECT floor FROM metadata")[0][0] >= floor
    assert admit(rig, ingress=ingress_for(rig, inbox=reopened)).status == "duplicate"


def test_wrong_database_mount_rejected_even_with_same_enrollment(rig):
    work_id = admit(rig).work_id
    saved = rig.path.with_suffix(".saved")
    rig.path.rename(saved)
    replacement = SQLiteAppInbox.provision(rig.path, **provision_options(rig))
    assert replacement.database_id != rig.inbox.database_id
    error(lambda: SQLiteAppInbox(rig.path, **rig.options), "INBOX_IDENTITY_MISMATCH")
    error(lambda: rig.inbox.inspect(work_id), "INBOX_IDENTITY_MISMATCH")


@pytest.mark.parametrize(
    "replacement", ["symlink", "directory", "unsafe_mode", "unrelated", "empty"]
)
def test_open_existing_rejects_invalid_storage_without_repair(rig, replacement):
    rig.path.rename(rig.path.with_suffix(".saved"))
    if replacement == "symlink":
        rig.path.symlink_to(rig.path.with_suffix(".saved"))
    elif replacement == "directory":
        rig.path.mkdir(mode=0o700)
    else:
        rig.path.touch(mode=0o644 if replacement == "unsafe_mode" else 0o600)
        if replacement == "unrelated":
            sql(rig, "CREATE TABLE unrelated (id INTEGER)")
    before = rig.path.lstat()
    error(lambda: SQLiteAppInbox(rig.path, **rig.options), "INBOX_UNAVAILABLE")
    assert rig.path.lstat().st_ino == before.st_ino


def test_new_database_requires_independently_pinned_identity(rig):
    error(lambda: SQLiteAppInbox(rig.path, **provision_options(rig)), "INBOX_IDENTITY_REQUIRED")
    assert SQLiteAppInbox(rig.path, **rig.options).database_id == rig.inbox.database_id


@pytest.mark.parametrize("tamper", ["version", "application", "identity", "trigger"])
def test_existing_database_schema_and_identity_validated(rig, tamper):
    if tamper == "version":
        sql(rig, "PRAGMA user_version=7")
    elif tamper == "application":
        sql(rig, "PRAGMA application_id=99")
    elif tamper == "identity":
        sql(rig, "UPDATE inbox_identity SET database_id=?", ("0" * 64,))
    else:
        sql(rig, "CREATE TRIGGER unexpected AFTER INSERT ON work BEGIN SELECT 1; END")
    error(
        lambda: SQLiteAppInbox(rig.path, **rig.options),
        "INBOX_IDENTITY_MISMATCH" if tamper == "identity" else "INBOX_UNAVAILABLE",
    )


def test_legitimate_version_one_database_keeps_work_and_clock_floor(rig, monkeypatch):
    work_id = admit(rig).work_id
    floor = sql(rig, "SELECT floor FROM metadata")[0][0]
    # Version 1 has exactly Step 10G's original schema; no implicit migration.
    sql(rig, "DROP TABLE inbox_identity")
    sql(rig, "PRAGMA user_version=1")
    sql(rig, "PRAGMA application_id=0")
    rig.inbox = SQLiteAppInbox(rig.path, **provision_options(rig))
    assert rig.inbox.database_id is None
    assert rig.inbox.inspect(work_id).state == "PENDING"
    monkeypatch.setattr(app_inbox, "_server_now", lambda _: floor - 1)
    error(lambda: rig.inbox.claim(), "CLOCK_ROLLBACK")
    assert sql(rig, "SELECT floor FROM metadata")[0][0] >= floor


def crash_provision(path, options, phase):
    SQLiteAppInbox._fault = lambda self, point: os._exit(51) if point == phase else None
    SQLiteAppInbox.provision(path, **options, database_id="a" * 64)
    os._exit(52)


@pytest.mark.parametrize(
    "phase,published",
    [
        ("provision:before_commit", False),
        ("provision:after_commit", False),
        ("provision:before_publish", False),
        ("provision:after_publish", True),
    ],
)
def test_interrupted_explicit_provisioning_is_recoverable_without_overwrite(rig, phase, published):
    path = rig.path.parent / "initial.sqlite3"
    process = multiprocessing.get_context("spawn").Process(
        target=crash_provision, args=(path, provision_options(rig), phase)
    )
    process.start()
    process.join(10)
    if process.is_alive():
        process.kill()
        process.join(5)
        pytest.fail("provisioning crash exceeded deadline")
    assert process.exitcode == 51
    assert path.exists() is published
    options = dict(provision_options(rig), expected_database_id="a" * 64)
    if published:
        inbox = SQLiteAppInbox(path, **options)
        assert inbox.claim() is None
        error(
            lambda: SQLiteAppInbox.provision(path, **provision_options(rig)), "INBOX_ALREADY_EXISTS"
        )
    else:
        error(lambda: SQLiteAppInbox(path, **options), "INBOX_MISSING")
        orphaned = {p.name: p.read_bytes() for p in path.parent.glob(".inbox-provision-*")}
        inbox = SQLiteAppInbox.provision(path, **provision_options(rig), database_id="a" * 64)
        assert inbox.claim() is None
        assert all((path.parent / name).read_bytes() == data for name, data in orphaned.items())


def test_concurrent_provisioners_publish_only_one_database(rig):
    path = rig.path.parent / "concurrent.sqlite3"

    def create(_):
        try:
            return SQLiteAppInbox.provision(path, **provision_options(rig)).database_id
        except InboxError as exc:
            assert exc.code in ("INBOX_ALREADY_EXISTS", "INBOX_UNAVAILABLE")
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(create, range(24)))
    ids = [value for value in results if value is not None]
    assert len(ids) == 1
    inbox = SQLiteAppInbox(path, **provision_options(rig), expected_database_id=ids[0])
    assert inbox.claim() is None


def test_explicit_provisioning_never_overwrites_established_work(rig):
    work_id = admit(rig).work_id
    error(
        lambda: SQLiteAppInbox.provision(rig.path, **provision_options(rig)), "INBOX_ALREADY_EXISTS"
    )
    assert rig.inbox.inspect(work_id).state == "PENDING"
    assert admit(rig).status == "duplicate"


def test_provider_unavailable_before_admission_is_explicitly_not_recoverable(rig, monkeypatch):
    calls = []

    def unavailable(**_kwargs):
        raise OSError(CANARY)

    monkeypatch.setattr(rig.provider, "current", unavailable)
    monkeypatch.setattr(app_dispatch, "execute_prepared", lambda *a, **k: calls.append(True))
    response = admit(rig)
    assert response.status == "unavailable" and response.work_id is None
    assert response.diagnostic == "PROVIDER_UNAVAILABLE"
    assert sql(rig, "SELECT COUNT(*) FROM work") == [(0,)]
    assert sql(rig, "SELECT COUNT(*) FROM deliveries") == [(0,)]
    assert dispatch(rig).status == "idle" and not calls
    assert CANARY.encode() not in rig.path.read_bytes()
