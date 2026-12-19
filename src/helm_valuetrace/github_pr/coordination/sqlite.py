"""Single-host persistent reference backend. Never use on a network filesystem.

BEGIN IMMEDIATE serializes CAS transactions between independent local processes.
No in-memory fallback exists. This is not a multi-host production coordinator.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import stat
import time
from contextlib import contextmanager, suppress
from dataclasses import replace
from pathlib import Path

from .models import (
    AttemptBinding,
    AttemptRecord,
    AttemptState,
    CoordinationError,
    CoordinationKey,
    CoordinationLimits,
    Lease,
    OwnershipToken,
    check,
    positive,
)

_TRANSITIONS = {
    AttemptState.PENDING: {AttemptState.LEASED, AttemptState.FAILED, AttemptState.SUPERSEDED},
    AttemptState.LEASED: {
        AttemptState.PREPARED,
        AttemptState.SUCCEEDED,
        AttemptState.FAILED,
        AttemptState.SUPERSEDED,
    },
    AttemptState.PREPARED: {
        AttemptState.MUTATION_IN_PROGRESS,
        AttemptState.FAILED,
        AttemptState.SUPERSEDED,
    },
    AttemptState.MUTATION_IN_PROGRESS: {
        AttemptState.SUCCEEDED,
        AttemptState.UNCERTAIN,
        AttemptState.FAILED,
    },
    AttemptState.UNCERTAIN: {AttemptState.SUCCEEDED},
    AttemptState.SUCCEEDED: {AttemptState.LEASED},
    AttemptState.FAILED: {AttemptState.LEASED},
    AttemptState.SUPERSEDED: set(),
}
_SCHEMA = (
    "CREATE TABLE clock (singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
    "last_time REAL NOT NULL)",
    "INSERT INTO clock VALUES (1, 0)",
    "CREATE TABLE leases (repository_id INTEGER, pull_request INTEGER, "
    "namespace TEXT, generation INTEGER NOT NULL, owner_hash TEXT, expires REAL "
    "NOT NULL, PRIMARY KEY(repository_id,pull_request,namespace))",
    "CREATE TABLE waiters (ticket TEXT PRIMARY KEY, repository_id INTEGER, "
    "pull_request INTEGER, namespace TEXT, expires REAL NOT NULL)",
    "CREATE TABLE attempts (attempt_id TEXT PRIMARY KEY, repository_id INTEGER, "
    "pull_request INTEGER, namespace TEXT, binding TEXT NOT NULL, state TEXT "
    "NOT NULL, generation INTEGER NOT NULL, operation TEXT, comment_id INTEGER, "
    "updated REAL NOT NULL)",
    "CREATE INDEX attempts_key ON attempts(repository_id,pull_request,namespace,state)",
    "PRAGMA user_version=1",
)
_KEY = "repository_id=? AND pull_request=? AND namespace=?"
_UNRESOLVED = (AttemptState.MUTATION_IN_PROGRESS.value, AttemptState.UNCERTAIN.value)


class SQLiteCoordinationBackend:
    def __init__(self, path, limits=CoordinationLimits()):
        check(type(limits) is CoordinationLimits)
        limits.validate()
        self.limits = limits
        check(os.fspath(path) != ":memory:")
        self.path = Path(path).absolute()
        check(not self.path.is_symlink())
        parent = None
        with suppress(OSError):
            parent = self.path.parent.stat()
        check(
            parent is not None and parent.st_uid == os.geteuid() and parent.st_mode & 0o022 == 0,
            "COORDINATION_UNAVAILABLE",
        )
        # A private, trusted parent directory is a deployment precondition.
        failed, created = False, False
        try:
            descriptor = os.open(
                self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600
            )
            os.close(descriptor)
            created = True
        except FileExistsError:
            pass
        except OSError:
            failed = True
        if failed:
            raise CoordinationError()
        with self._transaction(initializing=True) as (db, _now):
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                check(created, "COORDINATION_UNAVAILABLE")
                check(
                    not db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(),
                    "COORDINATION_UNAVAILABLE",
                )
                for statement in _SCHEMA:
                    db.execute(statement)
            else:
                check(version == 1, "COORDINATION_UNAVAILABLE")

    @contextmanager
    def _transaction(self, initializing=False, timeout=None, *, polling=False):
        db, error = None, None
        budget = (
            self.limits.backend_seconds
            if timeout is None
            else min(timeout, self.limits.backend_seconds)
        )
        deadline = time.monotonic() + budget
        try:
            check(not self.path.is_symlink() and self.path.is_file(), "COORDINATION_UNAVAILABLE")
            metadata = self.path.stat()
            check(
                stat.S_ISREG(metadata.st_mode)
                and metadata.st_uid == os.geteuid()
                and metadata.st_mode & 0o077 == 0,
                "COORDINATION_UNAVAILABLE",
            )
            db = sqlite3.connect(
                self.path.as_uri() + "?mode=rw", uri=True, timeout=budget, isolation_level=None
            )
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=FULL")
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 100)
            db.execute("BEGIN" if polling else "BEGIN IMMEDIATE")
            check(time.monotonic() < deadline, "COORDINATION_DEADLINE")
            now = 0.0
            if not initializing:
                check(
                    db.execute("PRAGMA user_version").fetchone()[0] == 1, "COORDINATION_UNAVAILABLE"
                )
                # SQLite's host clock, never the publisher's injected wall clock.
                now = db.execute(
                    "SELECT MAX(last_time, (julianday('now')-2440587.5)*86400.0) FROM clock "
                    "WHERE singleton=1"
                ).fetchone()[0]
                check(type(now) is float and now > 0, "COORDINATION_UNAVAILABLE")
                if not polling:
                    db.execute("UPDATE clock SET last_time=? WHERE singleton=1", (now,))
            yield db, now
            check(time.monotonic() < deadline, "COORDINATION_DEADLINE")
            db.execute("COMMIT")
            check(time.monotonic() < deadline, "COORDINATION_DEADLINE")
        except CoordinationError as caught:
            error = caught.args[0]
        except Exception:
            error = "COORDINATION_UNAVAILABLE"
        finally:
            if db is not None:
                db.close()  # Roll back any incomplete transaction, including process exceptions.
        if error is not None:
            raise CoordinationError(error) from None

    def _owned(self, db, now, lease):
        check(type(lease) is Lease and type(lease._owner) is OwnershipToken)
        positive(lease.generation)
        row = db.execute("SELECT * FROM leases WHERE " + _KEY, lease.key.values()).fetchone()
        return bool(
            row
            and row["generation"] == lease.generation
            and row["owner_hash"] == lease._owner._verifier()
            and row["expires"] > now
        )

    def _fence(self, db, now, lease):
        check(self._owned(db, now, lease), "LEASE_LOST")

    def acquire(self, key, timeout=None):
        check(type(key) is CoordinationKey)
        values = key.values()
        if timeout is not None:
            check(type(timeout) in (int, float) and 0 < timeout <= 30)
        timeout = (
            self.limits.acquisition_seconds
            if timeout is None
            else min(timeout, self.limits.acquisition_seconds)
        )
        deadline = time.monotonic() + timeout
        ticket = hashlib.sha256(secrets.token_hex(32).encode()).hexdigest()
        owner = OwnershipToken(secrets.token_hex(32))
        acquired = False
        with self._transaction(timeout=timeout) as (db, now):
            db.execute("DELETE FROM waiters WHERE expires<=?", (now,))
            count = db.execute("SELECT COUNT(*) FROM waiters WHERE " + _KEY, values).fetchone()[0]
            check(count < self.limits.max_waiters, "COORDINATION_CAPACITY")
            db.execute(
                "INSERT INTO waiters VALUES (?,?,?,?,?)",
                (ticket, *values, now + timeout + self.limits.backend_seconds),
            )
        try:
            while time.monotonic() < deadline:
                # Waiting must not compete with the owner's fence checks for a
                # write lock or fsync on every poll. Only the oldest live ticket
                # tries the CAS; it rechecks eligibility in the write transaction.
                with self._transaction(
                    timeout=max(0.001, deadline - time.monotonic()), polling=True
                ) as (db, now):
                    eligible = self._eligible(db, now, key, ticket)
                if not eligible:
                    time.sleep(min(self.limits.poll_seconds, max(0, deadline - time.monotonic())))
                    continue
                with self._transaction(timeout=max(0.001, deadline - time.monotonic())) as (
                    db,
                    now,
                ):
                    if self._eligible(db, now, key, ticket):
                        row = db.execute("SELECT * FROM leases WHERE " + _KEY, values).fetchone()
                        generation = 1 if row is None else row["generation"] + 1
                        positive(generation)
                        expires = now + self.limits.lease_seconds
                        db.execute(
                            "INSERT INTO leases VALUES (?,?,?,?,?,?) ON "
                            "CONFLICT(repository_id,pull_request,namespace) DO UPDATE SET "
                            "generation=excluded.generation,owner_hash=excluded.owner_hash,expires=excluded.expires",
                            (*values, generation, owner._verifier(), expires),
                        )
                        db.execute("DELETE FROM waiters WHERE ticket=?", (ticket,))
                        acquired = True
                        return Lease(key, generation, expires, owner)
                time.sleep(min(self.limits.poll_seconds, max(0, deadline - time.monotonic())))
            raise CoordinationError("COORDINATION_BUSY")
        finally:
            # Ticket has bounded expiry even if storage is offline or the process dies.
            if not acquired:
                try:
                    with self._transaction() as (db, _):
                        db.execute("DELETE FROM waiters WHERE ticket=?", (ticket,))
                except CoordinationError:
                    pass

    def _eligible(self, db, now, key, ticket):
        first = db.execute(
            "SELECT ticket FROM waiters WHERE " + _KEY + " AND expires>? ORDER BY rowid LIMIT 1",
            (*key.values(), now),
        ).fetchone()
        if first is None or first["ticket"] != ticket:
            return False
        row = db.execute("SELECT * FROM leases WHERE " + _KEY, key.values()).fetchone()
        return row is None or row["owner_hash"] is None or row["expires"] <= now

    def inspect(self, lease):
        with self._transaction() as (db, now):
            return self._owned(db, now, lease)

    def check_fence(self, lease):
        with self._transaction() as (db, now):
            self._fence(db, now, lease)

    def renew(self, lease):
        with self._transaction() as (db, now):
            self._fence(db, now, lease)
            expires = now + self.limits.lease_seconds
            db.execute("UPDATE leases SET expires=? WHERE " + _KEY, (expires, *lease.key.values()))
            return Lease(lease.key, lease.generation, expires, lease._owner)

    def release(self, lease):
        with self._transaction() as (db, now):
            if not self._owned(db, now, lease):
                return False
            db.execute(
                "UPDATE leases SET owner_hash=NULL,expires=? WHERE " + _KEY,
                (now, *lease.key.values()),
            )
            return True

    def _record(self, row):
        if row is None:
            return None
        data = json.loads(row["binding"])
        data["key"] = CoordinationKey(**data["key"])
        binding = AttemptBinding(**data)
        binding.validate()
        check(
            binding.attempt_id == row["attempt_id"]
            and binding.key.values()
            == (row["repository_id"], row["pull_request"], row["namespace"]),
            "COORDINATION_UNAVAILABLE",
        )
        state = AttemptState(row["state"])
        check(
            type(row["generation"]) is int and 0 <= row["generation"] < 2**63,
            "COORDINATION_UNAVAILABLE",
        )
        check(
            row["operation"] in (None, "create", "update", "unchanged"), "COORDINATION_UNAVAILABLE"
        )
        if row["comment_id"] is not None:
            positive(row["comment_id"])
        return AttemptRecord(
            row["attempt_id"],
            binding,
            state,
            row["generation"],
            row["operation"],
            row["comment_id"],
            row["updated"],
        )

    def record_attempt(self, binding):
        check(type(binding) is AttemptBinding)
        encoded, aid = binding.canonical(), binding.attempt_id
        with self._transaction() as (db, now):
            row = db.execute("SELECT * FROM attempts WHERE attempt_id=?", (aid,)).fetchone()
            if row is not None:
                check(row["binding"] == encoded, "COORDINATION_UNAVAILABLE")
                return self._record(row)
            # Never prune uncertainty or fencing generations. Cleanup is bounded.
            db.execute(
                "DELETE FROM attempts WHERE attempt_id IN (SELECT attempt_id FROM attempts "
                "WHERE state IN ('SUCCEEDED','FAILED','SUPERSEDED') AND updated<? LIMIT 100)",
                (now - self.limits.retention_seconds,),
            )
            check(
                db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
                < self.limits.max_attempts,
                "COORDINATION_CAPACITY",
            )
            db.execute(
                "INSERT INTO attempts VALUES (?,?,?,?,?,'PENDING',0,NULL,NULL,?)",
                (aid, *binding.key.values(), encoded, now),
            )
            return self._record(
                db.execute("SELECT * FROM attempts WHERE attempt_id=?", (aid,)).fetchone()
            )

    def inspect_attempt(self, attempt_id):
        check(type(attempt_id) is str and len(attempt_id) == 64)
        with self._transaction() as (db, _):
            return self._record(
                db.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            )

    def recover(self, lease):
        with self._transaction() as (db, now):
            self._fence(db, now, lease)
            values = lease.key.values()
            db.execute(
                "UPDATE attempts SET state='UNCERTAIN',updated=? WHERE "
                + _KEY
                + " AND state='MUTATION_IN_PROGRESS' AND generation<?",
                (now, *values, lease.generation),
            )
            db.execute(
                "UPDATE attempts SET state='FAILED',updated=? WHERE "
                + _KEY
                + " AND state IN ('LEASED','PREPARED') AND generation<?",
                (now, *values, lease.generation),
            )
            rows = db.execute(
                "SELECT * FROM attempts WHERE " + _KEY + " AND state IN (?,?) LIMIT ?",
                (*values, *_UNRESOLVED, self.limits.max_attempts + 1),
            ).fetchall()
            check(len(rows) <= self.limits.max_attempts, "COORDINATION_CAPACITY")
            return tuple(self._record(row) for row in rows)

    def transition(self, lease, attempt_id, state, *, operation=None, comment_id=None):
        check(type(state) is AttemptState and operation in (None, "create", "update", "unchanged"))
        if comment_id is not None:
            positive(comment_id)
        with self._transaction() as (db, now):
            self._fence(db, now, lease)
            row = db.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            check(row is not None, "INVALID_ATTEMPT_TRANSITION")
            record = self._record(row)
            check(
                record.binding.key == lease.key and state in _TRANSITIONS[record.state],
                "INVALID_ATTEMPT_TRANSITION",
            )
            if state != AttemptState.LEASED and record.state not in (
                AttemptState.UNCERTAIN,
                AttemptState.PENDING,
            ):
                check(record.generation == lease.generation, "LEASE_LOST")
            if state in (AttemptState.PREPARED, AttemptState.MUTATION_IN_PROGRESS):
                check(operation in ("create", "update"), "INVALID_ATTEMPT_TRANSITION")
                if operation == "update":
                    positive(comment_id)
                if state == AttemptState.MUTATION_IN_PROGRESS:
                    check(
                        record.operation == operation and record.comment_id == comment_id,
                        "INVALID_ATTEMPT_TRANSITION",
                    )
            if state == AttemptState.SUCCEEDED:
                positive(comment_id)
                # Retire known completed associations replaced by this authorized revision.
                # Generations order coordinator acceptance; commit hashes have no total order.
                prior = db.execute(
                    "SELECT * FROM attempts WHERE "
                    + _KEY
                    + " AND state='SUCCEEDED' AND generation<? AND attempt_id<>?",
                    (*lease.key.values(), lease.generation, attempt_id),
                ).fetchall()
                for previous in prior:
                    old = self._record(previous)
                    if (
                        replace(old.binding, publisher_id=record.binding.publisher_id)
                        != record.binding
                    ):
                        db.execute(
                            "UPDATE attempts SET state='SUPERSEDED',updated=? WHERE attempt_id=?",
                            (now, old.attempt_id),
                        )
            reset = state in (AttemptState.LEASED, AttemptState.PREPARED)
            next_operation = operation if reset or operation is not None else record.operation
            next_comment = comment_id if reset or comment_id is not None else record.comment_id
            db.execute(
                "UPDATE attempts SET state=?,generation=?,operation=?,comment_id=?,"
                "updated=? WHERE attempt_id=?",
                (state.value, lease.generation, next_operation, next_comment, now, attempt_id),
            )
            return self._record(
                db.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            )
