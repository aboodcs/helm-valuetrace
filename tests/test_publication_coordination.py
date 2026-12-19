"""Lease CAS, fencing, redaction, resource and durable recovery adversaries."""

from __future__ import annotations

import copy
import json
import multiprocessing
import pickle
import sqlite3
import time
from dataclasses import asdict, replace
from unittest.mock import patch

import pytest

from helm_valuetrace.github_pr.coordination import (
    AttemptBinding,
    AttemptState,
    CoordinationError,
    CoordinationKey,
    CoordinationLimits,
    Lease,
    SQLiteCoordinationBackend,
)
from helm_valuetrace.github_pr.coordination.models import OwnershipToken
from tests.coordination_fixtures import expire_leases

KEY = CoordinationKey(1, 7)


def binding(**kwargs):
    values = {
        "key": KEY,
        "installation_id": 41,
        "app_id": 456,
        "bot_user_id": 123,
        "base_sha": "a" * 40,
        "head_sha": "b" * 40,
        "workflow_id": 22,
        "workflow_revision": "c" * 40,
        "run_id": 33,
        "run_attempt": 1,
        "artifact_id": 51,
        "artifact_sha256": "d" * 64,
        "archive_sha256": "e" * 64,
        "report_sha256": "f" * 64,
        "publisher_id": "trusted-service",
    }
    values.update(kwargs)
    return AttemptBinding(**values)


@pytest.fixture
def backend(tmp_path):
    return SQLiteCoordinationBackend(tmp_path / "coordination.sqlite3")


def test_atomic_lease_wrong_owner_stale_generation_and_duplicate(backend):
    lease = backend.acquire(KEY)
    other = Lease(KEY, lease.generation, lease.expires_at, OwnershipToken("9" * 64))
    assert backend.inspect(lease) and not backend.inspect(other)
    assert not backend.release(other)
    with pytest.raises(CoordinationError, match="LEASE_LOST"):
        backend.renew(other)
    real_monotonic, elapsed = time.monotonic, [0.0]
    with (
        patch("time.monotonic", side_effect=lambda: real_monotonic() + elapsed[0]),
        patch("time.sleep", side_effect=lambda _: elapsed.__setitem__(0, 10.0)),
        pytest.raises(CoordinationError, match="COORDINATION_BUSY"),
    ):
        backend.acquire(KEY)
    forged = Lease(KEY, lease.generation + 1, lease.expires_at, lease._owner)
    with pytest.raises(CoordinationError, match="LEASE_LOST"):
        backend.check_fence(forged)
    assert backend.release(lease) and not backend.release(lease)
    replacement = backend.acquire(KEY)
    assert replacement.generation == lease.generation + 1 and not backend.inspect(lease)
    assert not backend.release(lease)
    assert backend.inspect(replacement)


def test_expiration_renewal_delayed_resume_and_storage_restart(backend):
    lease = backend.acquire(KEY)
    renewed = backend.renew(lease)
    assert renewed.generation == lease.generation and renewed.expires_at >= lease.expires_at
    expire_leases(backend.path)
    assert not backend.inspect(renewed)
    with pytest.raises(CoordinationError, match="LEASE_LOST"):
        backend.renew(renewed)
    restarted = SQLiteCoordinationBackend(backend.path)
    replacement = restarted.acquire(KEY)
    assert replacement.generation > lease.generation
    assert not backend.release(lease)
    assert restarted.inspect(replacement)


def test_storage_time_ignores_worker_wall_clocks(backend):
    lease = backend.acquire(KEY)
    for now in (-(10**10), 10**10):
        with patch("time.time", return_value=now):
            assert backend.inspect(lease)
            assert backend.renew(lease).expires_at < 10**10
    expire_leases(backend.path)
    with patch("time.time", return_value=-(10**10)):
        assert not backend.inspect(lease)


def test_tokens_nonserializable_and_not_persisted(backend):
    raw = "TOKEN_SECRET_CANARY"
    with patch("secrets.token_hex", return_value="a" * 64):
        lease = backend.acquire(KEY)
    assert "a" * 64 not in repr(lease) + repr(lease._owner) + str(lease._owner)
    assert "a" * 64 not in backend.path.read_bytes().decode("latin1")
    for value in (lease, lease._owner):
        with pytest.raises(TypeError):
            pickle.dumps(value)
        with pytest.raises(TypeError):
            json.dumps(value)
    for copier in (copy.copy, copy.deepcopy):
        with pytest.raises(TypeError):
            copier(lease._owner)
    assert raw not in str(CoordinationError(raw))


@pytest.mark.parametrize(
    "changes",
    [
        {"key": CoordinationKey(True, 7)},
        {"installation_id": 0},
        {"head_sha": "x" * 40},
        {"artifact_sha256": "SECRET"},
        {"publisher_id": "secret\n"},
        {"key": CoordinationKey(1, 7, "arbitrary/repo")},
    ],
)
def test_untrusted_binding_rejected(backend, changes):
    with pytest.raises(CoordinationError, match="INVALID_COORDINATION"):
        backend.record_attempt(binding(**changes))


@pytest.mark.parametrize(
    "field,value",
    [
        ("lease_seconds", 0),
        ("lease_seconds", 301),
        ("renewal_seconds", 60),
        ("acquisition_seconds", float("nan")),
        ("max_waiters", 65),
        ("reconciliation_attempts", 0),
        ("backend_seconds", float("inf")),
        ("retention_seconds", 0),
        ("max_attempts", 0),
    ],
)
def test_resource_limits(field, value):
    with pytest.raises(CoordinationError):
        replace(CoordinationLimits(), **{field: value}).validate()


def test_all_identity_fields_bind_attempt_and_head_never_changes_key():
    original = binding()
    for field in asdict(original):
        if field == "key":
            changed = replace(original, key=CoordinationKey(2, 7))
        else:
            value = getattr(original, field)
            changed = replace(
                original,
                **{
                    field: value + 1
                    if type(value) is int
                    else (
                        "0" + value[1:]
                        if field.endswith(("sha", "sha256", "revision"))
                        else value + "2"
                    )
                },
            )
        assert changed.attempt_id != original.attempt_id
    assert replace(original, head_sha="0" * 40).key == original.key


def test_durable_state_machine_and_abandoned_intents(backend):
    receipt = binding()
    assert backend.record_attempt(receipt).state == AttemptState.PENDING
    assert backend.record_attempt(receipt).attempt_id == receipt.attempt_id
    lease = backend.acquire(KEY)
    backend.transition(lease, receipt.attempt_id, AttemptState.LEASED)
    with pytest.raises(CoordinationError, match="INVALID_ATTEMPT_TRANSITION"):
        backend.transition(
            lease, receipt.attempt_id, AttemptState.MUTATION_IN_PROGRESS, operation="create"
        )
    backend.transition(lease, receipt.attempt_id, AttemptState.PREPARED, operation="create")
    backend.transition(
        lease, receipt.attempt_id, AttemptState.MUTATION_IN_PROGRESS, operation="create"
    )
    expire_leases(backend.path)
    next_lease = backend.acquire(KEY)
    unresolved = backend.recover(next_lease)
    assert unresolved[0].state == AttemptState.UNCERTAIN
    with pytest.raises(CoordinationError, match="LEASE_LOST"):
        backend.transition(lease, receipt.attempt_id, AttemptState.SUCCEEDED, comment_id=1)
    with pytest.raises(CoordinationError, match="INVALID_ATTEMPT_TRANSITION"):
        backend.transition(next_lease, receipt.attempt_id, AttemptState.LEASED)
    assert (
        SQLiteCoordinationBackend(backend.path).inspect_attempt(receipt.attempt_id).state
        == AttemptState.UNCERTAIN
    )


@pytest.mark.parametrize(
    "state", [AttemptState.PENDING, AttemptState.LEASED, AttemptState.PREPARED]
)
def test_recovery_before_external_write(backend, state):
    receipt = binding()
    backend.record_attempt(receipt)
    lease = backend.acquire(KEY)
    if state != AttemptState.PENDING:
        backend.transition(lease, receipt.attempt_id, AttemptState.LEASED)
    if state == AttemptState.PREPARED:
        backend.transition(lease, receipt.attempt_id, state, operation="create")
    expire_leases(backend.path)
    replacement = backend.acquire(KEY)
    assert backend.recover(replacement) == ()
    assert backend.inspect_attempt(receipt.attempt_id).state == (
        AttemptState.PENDING if state == AttemptState.PENDING else AttemptState.FAILED
    )
    backend.transition(replacement, receipt.attempt_id, AttemptState.LEASED)


def test_backend_timeout_and_secret_exception_redaction(backend):
    lease = backend.acquire(KEY)
    locked = sqlite3.connect(backend.path)
    locked.execute("BEGIN IMMEDIATE")
    bounded = SQLiteCoordinationBackend.__new__(SQLiteCoordinationBackend)
    bounded.path, bounded.limits = backend.path, replace(backend.limits, backend_seconds=0.02)
    try:
        with pytest.raises(CoordinationError, match="COORDINATION_UNAVAILABLE"):
            bounded.inspect(lease)
    finally:
        locked.close()
    with (
        patch("sqlite3.connect", side_effect=RuntimeError("SECRET_PATH_TOKEN")),
        pytest.raises(CoordinationError) as captured,
    ):
        backend.inspect(lease)
    assert "SECRET" not in repr(captured.value) and captured.value.__context__ is None


@pytest.mark.parametrize("fault", ["missing", "corrupt", "version", "row"])
def test_backend_corruption_and_loss_fail_closed(backend, fault):
    receipt = binding()
    backend.record_attempt(receipt)
    lease = backend.acquire(KEY)
    if fault == "missing":
        backend.path.rename(backend.path.with_suffix(".lost"))
    elif fault == "corrupt":
        backend.path.write_bytes(b"CORRUPT_SECRET_CANARY")
    else:
        with sqlite3.connect(backend.path) as db:
            db.execute(
                "PRAGMA user_version=99"
                if fault == "version"
                else "UPDATE attempts SET binding='SECRET_CANARY'"
            )
    with pytest.raises(CoordinationError) as error:
        backend.inspect_attempt(receipt.attempt_id) if fault == "row" else backend.check_fence(
            lease
        )
    assert "SECRET" not in repr(error.value)


def test_retention_capacity_never_discards_uncertainty(backend):
    backend.limits = replace(backend.limits, max_attempts=1)
    backend.record_attempt(binding())
    with pytest.raises(CoordinationError, match="COORDINATION_CAPACITY"):
        backend.record_attempt(binding(run_id=34))
    with sqlite3.connect(backend.path) as db:
        db.execute("UPDATE attempts SET state='UNCERTAIN',updated=0")
    with pytest.raises(CoordinationError, match="COORDINATION_CAPACITY"):
        backend.record_attempt(binding(run_id=34))
    with sqlite3.connect(backend.path) as db:
        db.execute("UPDATE attempts SET state='FAILED'")
    assert backend.record_attempt(binding(run_id=34)).state == AttemptState.PENDING


def test_waiter_capacity_and_cross_repository_attempt_confusion(backend):
    with sqlite3.connect(backend.path) as db:
        db.execute(
            "INSERT INTO waiters VALUES (?,?,?,?,?)", ("ticket", 1, 7, KEY.namespace, 10**10)
        )
    backend.limits = replace(backend.limits, max_waiters=1)
    with pytest.raises(CoordinationError, match="COORDINATION_CAPACITY"):
        backend.acquire(KEY)
    backend.record_attempt(binding())
    other = backend.acquire(CoordinationKey(2, 7))
    with pytest.raises(CoordinationError, match="INVALID_ATTEMPT_TRANSITION"):
        backend.transition(other, binding().attempt_id, AttemptState.LEASED)


def test_fifo_waiting_reads_do_not_take_writer_lock_or_advance_clock(backend):
    with sqlite3.connect(backend.path) as db:
        db.executemany(
            "INSERT INTO waiters VALUES (?,?,?,?,?)",
            [
                ("expired", 1, 7, KEY.namespace, 0),
                ("first", 1, 7, KEY.namespace, 10**10),
                ("second", 1, 7, KEY.namespace, 10**10),
            ],
        )
        floor = db.execute("SELECT last_time FROM clock").fetchone()[0]
        db.commit()
        db.execute("BEGIN IMMEDIATE")
        # A waiting reader can proceed while the owner has the write reservation.
        with backend._transaction(polling=True) as (reader, now):
            assert backend._eligible(reader, now, KEY, "first")
            assert not backend._eligible(reader, now, KEY, "second")
        assert db.execute("SELECT last_time FROM clock").fetchone()[0] == floor
        db.execute("DELETE FROM waiters WHERE ticket='first'")
    with backend._transaction(polling=True) as (reader, now):
        assert backend._eligible(reader, now, KEY, "second")


def lease_worker(path, key, barrier, output, hold):
    backend = SQLiteCoordinationBackend(path)
    barrier.wait(20)
    lease = backend.acquire(key)
    output.put((key.repository_id, key.pull_request, lease.generation, "acquired"))
    hold.wait(20)
    backend.release(lease)


def test_independent_prs_and_repositories_acquire_simultaneously(backend):
    ctx = multiprocessing.get_context("spawn")
    keys = [KEY, CoordinationKey(1, 8), CoordinationKey(2, 7)]
    barrier, hold, output = ctx.Barrier(4), ctx.Event(), ctx.Queue()
    workers = [
        ctx.Process(target=lease_worker, args=(backend.path, key, barrier, output, hold))
        for key in keys
    ]
    for worker in workers:
        worker.start()
    try:
        barrier.wait(20)
        records = [output.get(timeout=20) for _ in keys]
        assert len({(r[0], r[1]) for r in records}) == 3
    finally:
        hold.set()
        for worker in workers:
            worker.join(20)
            if worker.is_alive():
                worker.kill()
                worker.join()
    assert all(worker.exitcode == 0 for worker in workers)


def crashing_worker(path, phase):
    import os

    backend = SQLiteCoordinationBackend(path)
    receipt = binding()
    backend.record_attempt(receipt)
    if phase != "PENDING":
        lease = backend.acquire(KEY)
        backend.transition(lease, receipt.attempt_id, AttemptState.LEASED)
        if phase in ("PREPARED", "MUTATION_IN_PROGRESS"):
            backend.transition(lease, receipt.attempt_id, AttemptState.PREPARED, operation="create")
        if phase == "MUTATION_IN_PROGRESS":
            backend.transition(
                lease, receipt.attempt_id, AttemptState.MUTATION_IN_PROGRESS, operation="create"
            )
    os._exit(86)


@pytest.mark.parametrize("phase", ["PENDING", "LEASED", "PREPARED", "MUTATION_IN_PROGRESS"])
def test_process_death_restart_and_durable_recovery(backend, phase):
    ctx = multiprocessing.get_context("spawn")
    worker = ctx.Process(target=crashing_worker, args=(backend.path, phase))
    worker.start()
    worker.join(20)
    if worker.is_alive():
        worker.kill()
        worker.join()
    assert worker.exitcode == 86
    expire_leases(backend.path)
    restarted = SQLiteCoordinationBackend(backend.path)
    lease = restarted.acquire(KEY)
    unresolved = restarted.recover(lease)
    record = restarted.inspect_attempt(binding().attempt_id)
    if phase == "MUTATION_IN_PROGRESS":
        assert unresolved and record.state == AttemptState.UNCERTAIN
    else:
        assert not unresolved
        assert record.state == (AttemptState.PENDING if phase == "PENDING" else AttemptState.FAILED)


def test_abandoned_waiters_expire_and_schema_symlinks_are_rejected(backend, tmp_path):
    with sqlite3.connect(backend.path) as db:
        db.execute("INSERT INTO waiters VALUES (?,?,?,?,?)", ("abandoned", 1, 7, KEY.namespace, 0))
    lease = backend.acquire(KEY)
    assert backend.inspect(lease)
    link = tmp_path / "link.sqlite3"
    link.symlink_to(backend.path)
    with pytest.raises(CoordinationError):
        SQLiteCoordinationBackend(link)
    with pytest.raises(CoordinationError) as captured:
        SQLiteCoordinationBackend(tmp_path / "SECRET_CANARY_MISSING" / "store.sqlite3")
    assert "SECRET" not in repr(captured.value) and captured.value.__context__ is None


@pytest.mark.parametrize("fault", ["empty", "permissions"])
def test_store_truncation_or_untrusted_permissions_never_reset_fences(backend, fault):
    lease = backend.acquire(KEY)
    if fault == "empty":
        backend.path.write_bytes(b"")
    else:
        backend.path.chmod(0o666)
    with pytest.raises(CoordinationError):
        SQLiteCoordinationBackend(backend.path)
    with pytest.raises(CoordinationError):
        backend.check_fence(lease)


@pytest.mark.parametrize("timeout", [True, "SECRET_CANARY", float("nan"), float("inf"), -1])
def test_invalid_acquisition_deadlines_are_fixed_errors(backend, timeout):
    with pytest.raises(CoordinationError) as error:
        backend.acquire(KEY, timeout)
    assert error.value.args == ("INVALID_COORDINATION",)


def test_completed_association_cannot_overwrite_later_authorized_same_head(backend):
    first = binding()
    second = binding(run_id=34)
    for receipt in (first, second):
        backend.record_attempt(receipt)
        lease = backend.acquire(KEY)
        backend.recover(lease)
        backend.transition(lease, receipt.attempt_id, AttemptState.LEASED)
        backend.transition(
            lease, receipt.attempt_id, AttemptState.SUCCEEDED, comment_id=1, operation="unchanged"
        )
        backend.release(lease)
    assert backend.inspect_attempt(first.attempt_id).state == AttemptState.SUPERSEDED
    assert backend.inspect_attempt(second.attempt_id).state == AttemptState.SUCCEEDED
