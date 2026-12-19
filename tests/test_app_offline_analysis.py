"""Offline App preparation, real namespace execution and recoverability regressions."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import asdict, fields, replace
from unittest.mock import patch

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

from helm_valuetrace.github_pr.app_analysis_worker import materialize
from helm_valuetrace.github_pr.app_execution import (
    AppExecutionProfile,
    execute_prepared,
    verify_local_result,
)
from helm_valuetrace.github_pr.app_ingress import AppIngressPolicy, GitHubAppIngress
from helm_valuetrace.github_pr.app_preparation import (
    PROFILE,
    AppSourcePreparer,
    PreparedInputStore,
    canonical,
)
from helm_valuetrace.github_pr.isolation_worker import command
from helm_valuetrace.github_pr.producer_identity.errors import IdentityVerificationError
from helm_valuetrace.github_pr.producer_identity.provider_contracts import ProviderPrincipal
from helm_valuetrace.github_pr.producer_identity.replay import SQLiteReplayStore
from helm_valuetrace.github_pr.publisher import publish_report
from helm_valuetrace.github_pr.secrets import Secret
from helm_valuetrace.snapshot_analysis import AnalysisLimits
from helm_valuetrace.snapshot_analysis import runner as transport

CANARY = "APP_ANALYSIS_SECRET_0fcb72bd"


@pytest.fixture
def setup(tmp_path):
    now = int(time.time())
    base, head, objects = synthetic_objects()
    document = payload(now=now, base=base, head=head)
    policy = AppIngressPolicy(4, 3, 1, 2, "app-analysis-v1")
    provider = Provider(document)
    principal = ProviderPrincipal("app-analysis-controller")
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    replay = SQLiteReplayStore(private / "replay.sqlite3")
    ingress = GitHubAppIngress(
        policy=policy, secret=Secret(SECRET), contexts=provider, replay=replay, principal=principal
    )
    body = raw(document)
    request = ingress.receive(
        body, signature=signature(body), event="pull_request", delivery_id=DELIVERY
    )
    source = Source(request.context, objects)
    store = PreparedInputStore()
    options = {
        "policy": policy,
        "contexts": provider,
        "source": source,
        "store": store,
        "principal": principal,
    }
    preparer = AppSourcePreparer(**options)
    yield (
        request,
        provider,
        source,
        store,
        preparer,
        AppExecutionProfile(policy),
        options,
        ingress,
        body,
        replay,
    )
    store.close()


def reject(operation, code=None):
    with pytest.raises(IdentityVerificationError) as raised:
        operation()
    if code:
        assert raised.value.code == code
    assert CANARY not in str(raised.value) + repr(raised.value)
    assert raised.value.__context__ is None and raised.value.__cause__ is None


def prepared(setup):
    return setup[4].prepare(setup[0])


def test_real_namespace_analysis_and_exact_canonical_report(setup):
    request, _provider, _source, store, _preparer, profile, *_ = setup
    worker = prepared(setup)
    result = execute_prepared(worker, store=store, profile=profile)
    assert result.analysis_completed and result.integrity_verified
    assert result.isolation_profile == PROFILE and result.diagnostic is None
    assert verify_local_result(result, worker, profile)
    document = json.loads(result.analysis_json)
    assert document["schema_version"] == 1 and document["status"] == "changed"
    assert document["summary"]["changed_paths"] == 1
    assert document["metadata"]["git"]["base_commit"] == request.context.base_sha
    assert document["metadata"]["git"]["head_commit"] == request.context.head_sha
    assert document["changes"][0]["before"]["value"] == 1
    assert document["changes"][0]["after"]["value"] == 2
    assert result.json_sha256 == hashlib.sha256(result.analysis_json.encode("ascii")).hexdigest()
    assert result.markdown_sha256 == hashlib.sha256(result.markdown.encode()).hexdigest()
    assert result.publication_approved is False
    assert not any(
        field in result.analysis_json
        for field in ("workflow_id", "run_id", "oidc", "installation_token")
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("installation_id", 99),
        ("repository_id", 99),
        ("owner_id", 99),
        ("app_id", 99),
        ("analysis_policy_version", "other"),
    ],
)
def test_wrong_enrollment_rejected_before_providers(setup, field, value):
    request, provider, source, *_ = setup
    initial = len(provider.calls)
    reject(lambda: setup[4].prepare(replace(request, **{field: value})), "INVALID_SCOPE")
    assert len(provider.calls) == initial and not source.calls


@pytest.mark.parametrize(
    "field,value",
    [
        ("head_sha", "c" * 40),
        ("base_sha", "c" * 40),
        ("pull_request", 8),
        ("pull_request_id", 88),
        ("head_repository_id", 88),
        ("head_owner_id", 88),
    ],
)
def test_latest_context_changes_reject_preparation(setup, field, value):
    provider = setup[1]
    provider.observation = replace(
        provider.observation, context=replace(provider.observation.context, **{field: value})
    )
    reject(lambda: prepared(setup), "STALE_CONTEXT")
    assert not setup[2].calls


@pytest.mark.parametrize(
    "field,value",
    [
        ("installation_id", 99),
        ("repository_id", 99),
        ("owner_id", 99),
        ("app_id", 99),
        ("repository_selected", False),
        ("installation_suspended", True),
        ("pull_request_open", False),
        ("permissions", (("contents", "write"),)),
    ],
)
def test_revalidated_provider_scope_confusion(setup, field, value):
    setup[1].observation = replace(setup[1].observation, **{field: value})
    reject(lambda: prepared(setup), "INVALID_SCOPE")


@pytest.mark.parametrize("offset", [-31, 1])
def test_stale_or_future_observation(setup, offset):
    setup[1].observation = replace(setup[1].observation, observed_at=int(time.time()) + offset)
    reject(lambda: prepared(setup), "STALE_CONTEXT")


@pytest.mark.parametrize("delta", [-1, 60])
def test_expired_request_and_clock_rollback(setup, delta):
    preparer = AppSourcePreparer(**setup[6], clock=lambda: setup[0].received_at + delta)
    reject(lambda: preparer.prepare(setup[0]), "STALE_CONTEXT")


@pytest.mark.parametrize("kind", ["contexts", "source"])
@pytest.mark.parametrize(
    "exception,code",
    [(RuntimeError(CANARY), "PROVIDER_UNAVAILABLE"), (TimeoutError(CANARY), "PROVIDER_TIMEOUT")],
)
def test_provider_failure_is_sanitized(setup, kind, exception, code):
    with patch.object(
        setup[1] if kind == "contexts" else setup[2],
        "current" if kind == "contexts" else "read",
        side_effect=exception,
    ):
        reject(lambda: prepared(setup), code)


def test_cooperative_provider_deadline_is_detected_after_return(setup):
    ticks = iter([0.0, 0.0, 0.0, 10.0])
    preparer = AppSourcePreparer(**setup[6], monotonic=lambda: next(ticks))
    reject(lambda: preparer.prepare(setup[0]), "PROVIDER_TIMEOUT")


@pytest.mark.parametrize(
    "field,value",
    [("installation_id", 99), ("repository_id", 99), ("owner_id", 99), ("app_id", 99)],
)
def test_cross_tenant_source_confusion(setup, field, value):
    setup[2].snapshot = replace(setup[2].snapshot, **{field: value})
    reject(lambda: prepared(setup), "INVALID_SCOPE")


@pytest.mark.parametrize("object_format", ["sha256", "guess", None])
def test_unsupported_object_format_rejected(setup, object_format):
    setup[2].snapshot = replace(setup[2].snapshot, object_format=object_format)
    reject(lambda: prepared(setup), "INVALID_PROVIDER_EVIDENCE")


def test_source_context_confusion(setup):
    setup[2].snapshot = replace(
        setup[2].snapshot, context=replace(setup[0].context, pull_request_id=99)
    )
    reject(lambda: prepared(setup), "STALE_CONTEXT")


@pytest.mark.parametrize("attack", ["alter", "mutable", "path", "duplicate", "kind", "oid"])
def test_nonimmutable_or_invalid_objects(setup, attack):
    objects = list(setup[2].snapshot.objects)
    oid, kind, content = objects[0]
    changes = {
        "alter": (oid, kind, content + b"x"),
        "mutable": (oid, kind, bytearray(content)),
        "path": ("../../" + oid, kind, content),
        "kind": (oid, "hook", content),
        "oid": ("c" * 40, kind, content),
    }
    if attack == "duplicate":
        objects.append(objects[0])
    else:
        objects[0] = changes[attack]
    setup[2].snapshot = replace(setup[2].snapshot, objects=tuple(objects))
    reject(lambda: prepared(setup), "INVALID_PROVIDER_EVIDENCE")


@pytest.mark.parametrize("limit", ["max_total_input_bytes", "max_file_bytes"])
def test_oversized_prepared_input(setup, limit):
    preparer = AppSourcePreparer(**setup[6], limits=replace(AnalysisLimits(), **{limit: 1}))
    reject(lambda: preparer.prepare(setup[0]), "INVALID_PROVIDER_EVIDENCE")


def test_preparation_operation_budget_and_expiry_after_source(setup):
    now = [setup[0].received_at]
    original = setup[2].read

    def read(**kwargs):
        result = original(**kwargs)
        now[0] += 60
        return result

    preparer = AppSourcePreparer(**setup[6], clock=lambda: now[0])
    with patch.object(setup[2], "read", side_effect=read):
        reject(lambda: preparer.prepare(setup[0]), "STALE_CONTEXT")


@pytest.mark.parametrize(
    "field,value",
    [
        ("content_sha256", "c" * 64),
        ("prepared_id", "c" * 64),
        ("installation_id", 99),
        ("repository_id", 99),
        ("pull_request_id", 99),
        ("base_sha", "c" * 40),
        ("head_sha", "c" * 40),
        ("analysis_policy_version", "other"),
        ("expires_at", 1),
    ],
)
def test_worker_reference_tampering_never_launches(setup, field, value):
    worker = replace(prepared(setup), **{field: value})
    with patch("helm_valuetrace.github_pr.app_execution._exchange") as exchange:
        result = execute_prepared(worker, store=setup[3], profile=setup[5])
    exchange.assert_not_called()
    assert not result.analysis_completed and not result.publication_approved


def test_store_corruption_is_detected_before_launch(setup):
    worker = prepared(setup)
    setup[3]._PreparedInputStore__records[worker.prepared_id] = (worker, b"ALTERED")
    with patch("helm_valuetrace.github_pr.app_execution._exchange") as exchange:
        result = execute_prepared(worker, store=setup[3], profile=setup[5])
    exchange.assert_not_called()
    assert result.diagnostic == "INVALID_PROVIDER_EVIDENCE"


def test_store_missing_or_closed_reference_cannot_resolve(setup):
    worker = prepared(setup)
    setup[3].close()
    reject(lambda: setup[3].resolve(worker, int(time.time())), "INVALID_SCOPE")


def test_execution_boundary_rejects_content_and_binding_mutation(setup, tmp_path):
    worker = prepared(setup)
    content = setup[3].resolve(worker, int(time.time()))
    control = {
        "request": asdict(worker),
        "analysis": asdict(setup[5].limits),
        "git": asdict(setup[5].git_limits),
    }
    with pytest.raises(ValueError):
        materialize(
            {"request": asdict(worker), "content": content.decode() + " "},
            control,
            str(tmp_path),
            time.monotonic() + 3,
        )
    manifest = json.loads(content)
    manifest["binding"]["repository_id"] = 999
    altered = canonical(manifest)
    forged = replace(worker, content_sha256=hashlib.sha256(altered).hexdigest())
    with pytest.raises(ValueError):
        materialize(
            {"request": asdict(forged), "content": altered.decode()},
            control | {"request": asdict(forged)},
            str(tmp_path),
            time.monotonic() + 3,
        )


@pytest.mark.parametrize(
    "chart",
    ["../chart", "/tmp/chart", "chart/../../x", "chart;touch /tmp/pwned", "$(touch /tmp/pwned)"],
)
def test_traversal_and_command_inputs_rejected_or_treated_as_data(setup, chart):
    worker = prepared(setup)
    with patch(
        "helm_valuetrace.github_pr.app_execution._exchange", side_effect=RuntimeError(CANARY)
    ):
        result = execute_prepared(worker, store=setup[3], profile=replace(setup[5], chart=chart))
    assert not result.analysis_completed
    assert CANARY not in result.analysis_json + result.markdown + repr(result)


@pytest.mark.parametrize(
    "field", ["json_sha256", "markdown_sha256", "request_sha256", "content_sha256"]
)
def test_incorrect_report_digest(setup, field):
    worker = prepared(setup)
    result = execute_prepared(worker, store=setup[3], profile=setup[5])
    assert result.analysis_completed
    assert not verify_local_result(replace(result, **{field: "c" * 64}), worker, setup[5])


def test_report_byte_tamper_and_self_claimed_approval_rejected(setup):
    worker = prepared(setup)
    result = execute_prepared(worker, store=setup[3], profile=setup[5])
    assert not verify_local_result(
        replace(result, markdown=result.markdown + "x"), worker, setup[5]
    )
    assert not verify_local_result(replace(result, publication_approved=True), worker, setup[5])


def test_duplicate_execution_is_idempotent_local_computation(setup):
    worker = prepared(setup)
    first = execute_prepared(worker, store=setup[3], profile=setup[5])
    second = execute_prepared(worker, store=setup[3], profile=setup[5])
    assert first.analysis_completed and first == second


def test_worker_timeout_termination_and_parent_owned_cleanup(setup, tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(transport.tempfile, "tempdir", str(scratch))
    processes = []
    original = transport.subprocess.Popen

    def launch(*args, **kwargs):
        process = original(*args, **kwargs)
        processes.append(process)
        return process

    worker = prepared(setup)
    with patch.object(transport.subprocess, "Popen", side_effect=launch):
        result = execute_prepared(
            worker,
            store=setup[3],
            profile=replace(setup[5], limits=replace(setup[5].limits, execution_seconds=0.001)),
        )
    assert result.diagnostic == "EXECUTION_TIME_LIMIT" and not result.analysis_completed
    assert processes and all(
        p.poll() is not None and p.stdin.closed and p.stdout.closed for p in processes
    )
    assert list(scratch.iterdir()) == []


def test_namespace_failure_has_no_unisolated_fallback(setup):
    worker = prepared(setup)
    with (
        patch(
            "helm_valuetrace.github_pr.app_execution._exchange", side_effect=RuntimeError(CANARY)
        ),
        patch("helm_valuetrace.git_analysis.worker.process") as unsafe,
    ):
        result = execute_prepared(worker, store=setup[3], profile=setup[5])
    unsafe.assert_not_called()
    assert result.diagnostic == "APP_ISOLATION_UNAVAILABLE" and not result.analysis_completed
    assert CANARY not in result.analysis_json + result.markdown + repr(result)


def test_worker_credentials_are_not_in_contract_or_namespace(setup, monkeypatch):
    for name in (
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
        "WEBHOOK_SECRET",
        "PRIVATE_KEY",
    ):
        monkeypatch.setenv(name, CANARY)
    worker = prepared(setup)
    assert {field.name for field in fields(worker)} == {
        "app_id",
        "installation_id",
        "repository_id",
        "owner_id",
        "pull_request",
        "pull_request_id",
        "head_repository_id",
        "head_owner_id",
        "base_sha",
        "head_sha",
        "analysis_policy_version",
        "prepared_id",
        "content_sha256",
        "expires_at",
    }
    result = execute_prepared(worker, store=setup[3], profile=setup[5])
    assert result.analysis_completed  # worker checks its actual environment and namespaces
    assert CANARY not in result.analysis_json + result.markdown + repr(result)
    argv = command(
        {
            "control": {"profile": PROFILE},
            "runtime": "/approved/runtime",
            "base_runtime": "/usr",
            "package": "/approved/sdk",
            "temporary_bytes": 1024 * 1024,
        }
    )
    assert "/repo" not in argv and "--unshare-all" in argv and "--clearenv" in argv
    assert not any("/home" in arg for arg in argv)


def test_publication_without_approval_stays_disabled(setup):
    worker = prepared(setup)
    result = execute_prepared(worker, store=setup[3], profile=setup[5])

    class Client:
        def authenticated_bot(self):
            raise AssertionError("CLIENT_CALLED")

    published = publish_report(
        result.analysis_json,
        expected_context=None,
        bot=None,
        artifact_id=0,
        client=Client(),
        enabled=True,
    )
    assert published.diagnostic == "LIVE_PUBLICATION_DISABLED" and not result.publication_approved


def test_partial_replay_failure_demonstrates_lost_retry_without_weakening_guard(setup):
    ingress = setup[7]
    body = setup[8]
    replay = setup[9]
    # Use a different signed body and delivery so the fixture's admitted event is separate.
    document = json.loads(body)
    document["action"] = "reopened"
    body = raw(document)
    count = [0]

    class Partial:
        def consume(self, *args):
            count[0] += 1
            if count[0] == 2:
                raise OSError(CANARY)
            return replay.consume(*args)

    policy = setup[5].enrollment
    service = GitHubAppIngress(
        policy=policy,
        secret=Secret(SECRET),
        contexts=setup[1],
        replay=Partial(),
        principal=ProviderPrincipal("app-analysis-controller"),
    )
    reject(
        lambda: service.receive(
            body, signature=signature(body), event="pull_request", delivery_id=OTHER_DELIVERY
        )
    )
    reject(
        lambda: ingress.receive(
            body, signature=signature(body), event="pull_request", delivery_id=OTHER_DELIVERY
        ),
        "REPLAY",
    )


def test_expired_replay_entries_are_retained_and_clock_floor_is_durable(tmp_path):
    state = tmp_path / "replay"
    state.mkdir(mode=0o700)
    path = state / "replay.sqlite3"
    store = SQLiteReplayStore(path, capacity=1)
    assert store.consume("app", "a" * 64, 101, 100)
    restarted = SQLiteReplayStore(path, capacity=1)
    assert not restarted.consume("app", "a" * 64, 201, 200)
    reject(lambda: restarted.consume("app", "b" * 64, 201, 200), "REPLAY_UNAVAILABLE")
    reject(lambda: restarted.consume("app", "b" * 64, 151, 150), "REPLAY_UNAVAILABLE")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT expires FROM replay").fetchone() == (101,)
        assert db.execute("SELECT value FROM clock_floor").fetchone() == (200,)


def malicious_chart(setup, *, value_mode=b"100644", value_name=b"values.yaml", script=False):
    objects = {}

    def add(kind, data):
        oid = hashlib.sha1(
            f"{kind} {len(data)}\0".encode() + data, usedforsecurity=False
        ).hexdigest()
        objects[oid] = (oid, kind, data)
        return oid

    metadata = add("blob", b"apiVersion: v2\nname: synthetic\nversion: 0.1.0\n")
    value = add("blob", b"replicaCount: 1\n")
    entries = [(b"Chart.yaml", b"100644", metadata), (value_name, value_mode, value)]
    if script:
        executable = add("blob", b"#!/bin/sh\ntouch /tmp/APP_HOOK_EXECUTED\nexit 123\n")
        entries.append((b"post-checkout", b"100755", executable))
    tree = add(
        "tree",
        b"".join(
            mode + b" " + name + b"\0" + bytes.fromhex(oid) for name, mode, oid in sorted(entries)
        ),
    )
    root = add("tree", b"40000 chart\0" + bytes.fromhex(tree))
    commit = add(
        "commit",
        (
            f"tree {root}\n"
            "author A <a@example.invalid> 1 +0000\n"
            "committer A <a@example.invalid> 1 +0000\n\na\n"
        ).encode(),
    )
    context = replace(setup[0].context, base_sha=commit, head_sha=commit)
    request = replace(setup[0], context=context)
    setup[1].observation = replace(setup[1].observation, context=context)
    setup[2].snapshot = replace(setup[2].snapshot, context=context, objects=tuple(objects.values()))
    return setup[4].prepare(request)


@pytest.mark.parametrize(
    "mode,name", [(b"120000", b"values.yaml"), (b"100644", b"../escape"), (b"100644", b".git")]
)
def test_actual_git_symlink_and_traversal_entries_rejected(setup, mode, name):
    worker = malicious_chart(setup, value_mode=mode, value_name=name)
    result = execute_prepared(worker, store=setup[3], profile=setup[5])
    assert not result.analysis_completed
    assert result.diagnostic in {"UNSUPPORTED_GIT_ENTRY", "INVALID_GIT_TREE_PATH"}


def test_executable_repository_script_is_inert_data(setup):
    worker = malicious_chart(setup, script=True)
    result = execute_prepared(worker, store=setup[3], profile=setup[5])
    assert result.analysis_completed and json.loads(result.analysis_json)["status"] == "clean"
    assert "APP_HOOK_EXECUTED" not in result.analysis_json + result.markdown


def test_execution_boundary_rechecks_git_object_hash_even_with_new_manifest_digest(setup, tmp_path):
    worker = prepared(setup)
    manifest = json.loads(setup[3].resolve(worker, int(time.time())))
    manifest["objects"][0][2] += "00"
    content = canonical(manifest)
    request = replace(worker, content_sha256=hashlib.sha256(content).hexdigest())
    control = {
        "request": asdict(request),
        "analysis": asdict(setup[5].limits),
        "git": asdict(setup[5].git_limits),
    }
    with pytest.raises(ValueError):
        materialize(
            {"request": asdict(request), "content": content.decode()},
            control,
            str(tmp_path),
            time.monotonic() + 3,
        )


def test_controller_store_capacity_fails_closed(setup):
    store = PreparedInputStore(capacity=1)
    preparer = AppSourcePreparer(**(setup[6] | {"store": store}))
    preparer.prepare(setup[0])
    reject(lambda: preparer.prepare(setup[0]), "PROVIDER_UNAVAILABLE")
    store.close()


def test_boolean_source_identity_is_not_a_numeric_repository(setup):
    setup[2].snapshot = replace(setup[2].snapshot, repository_id=True)
    reject(lambda: prepared(setup), "INVALID_PROVIDER_EVIDENCE")


def test_boolean_source_context_identity_is_rejected(setup):
    setup[2].snapshot = replace(
        setup[2].snapshot, context=replace(setup[0].context, head_repository_id=True)
    )
    reject(lambda: prepared(setup), "INVALID_CLAIMS")


def test_worker_manifest_boolean_binding_is_rejected(setup, tmp_path):
    worker = prepared(setup)
    manifest = json.loads(setup[3].resolve(worker, int(time.time())))
    manifest["binding"]["repository_id"] = True
    content = canonical(manifest)
    request = replace(worker, content_sha256=hashlib.sha256(content).hexdigest())
    control = {
        "request": asdict(request),
        "analysis": asdict(setup[5].limits),
        "git": asdict(setup[5].git_limits),
    }
    with pytest.raises(IdentityVerificationError):
        materialize(
            {"request": asdict(request), "content": content.decode()},
            control,
            str(tmp_path),
            time.monotonic() + 3,
        )
