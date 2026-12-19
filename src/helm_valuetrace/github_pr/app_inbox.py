"""Private single-enrollment SQLite App inbox; no publication or worker administration.

Only verified ingress calls _admit_verified. One local transaction owns body/GUID
uniqueness and work state. The trusted controller owns this directory and store;
raw webhook bodies, credentials and provider exception text are never persisted.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import secrets
import sqlite3
import stat
import sys
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from functools import wraps
from pathlib import Path

from .app_execution import AppExecutionProfile, AppLocalResult, verify_local_result
from .app_ingress import AppAnalysisRequest, AppIngressPolicy, RequestedPR
from .app_preparation import AppWorkerRequest, canonical
from .coordination.models import OwnershipToken
from .producer_identity.crypto import digest, integer
from .producer_identity.errors import ProtectedHandle

TERMINAL = ("COMPLETED", "FAILED", "CANCELLED")
_DIAGNOSTICS = frozenset(
    (
        "PROVIDER_UNAVAILABLE",
        "PROVIDER_TIMEOUT",
        "APP_ISOLATION_UNAVAILABLE",
        "EXECUTION_TIME_LIMIT",
        "WORKER_RESOURCE_LIMIT",
        "INVALID_PROVIDER_EVIDENCE",
        "INVALID_SCOPE",
        "STALE_CONTEXT",
        "REPORT_INTEGRITY_FAILED",
        "RESULT_BYTES_LIMIT",
        "ANALYSIS_INVALID_INPUT",
        "ANALYSIS_RESOURCE_LIMIT",
        "ANALYSIS_CHART_ERROR",
        "ANALYSIS_INTERNAL_ERROR",
        "WORK_EXPIRED",
        "RETRY_EXHAUSTED",
        "POLICY_CHANGED",
        "DISPATCH_FAILED",
    )
)
_ERRORS = frozenset(
    (
        "INBOX_UNAVAILABLE",
        "INBOX_DEADLINE",
        "INBOX_CAPACITY",
        "CLOCK_ROLLBACK",
        "INVALID_INBOX_REQUEST",
        "INBOX_POLICY_MISMATCH",
        "DELIVERY_CONFLICT",
        "CONTEXT_CONFLICT",
        "LEASE_LOST",
        "REPORT_INTEGRITY_FAILED",
        "RESULT_CONFLICT",
        "RESULT_BYTES_LIMIT",
        "INBOX_MISSING",
        "INBOX_ALREADY_EXISTS",
        "INBOX_IDENTITY_REQUIRED",
        "INBOX_IDENTITY_MISMATCH",
    )
)
_SCHEMA = (
    "CREATE TABLE metadata (id INTEGER PRIMARY KEY CHECK(id=1), "
    "config TEXT NOT NULL, floor INTEGER NOT NULL)",
    "CREATE TABLE work (work_id TEXT PRIMARY KEY, body_sha TEXT UNIQUE NOT NULL, "
    "request TEXT NOT NULL, "
    "binding_sha TEXT NOT NULL, admitted INTEGER NOT NULL, deadline INTEGER NOT NULL, "
    "state TEXT NOT NULL CHECK(state IN ('PENDING','RUNNING','COMPLETED','FAILED','CANCELLED')), "
    "attempts INTEGER NOT NULL DEFAULT 0, generation INTEGER NOT NULL DEFAULT 0, owner_hash TEXT, "
    "lease_until INTEGER NOT NULL DEFAULT 0, available INTEGER NOT NULL, diagnostic TEXT, "
    "finished INTEGER, retain_until INTEGER NOT NULL, result TEXT, worker TEXT)",
    "CREATE TABLE deliveries (guid TEXT PRIMARY KEY, body_sha TEXT NOT NULL, work_id TEXT NOT NULL "
    "REFERENCES work(work_id) ON DELETE CASCADE)",
    "CREATE INDEX dispatch_work ON work(state,available,admitted)",
    "CREATE INDEX terminal_work ON work(state,retain_until)",
    "PRAGMA user_version=1",
)
_IDENTITY_SCHEMA = (
    "CREATE TABLE inbox_identity (id INTEGER PRIMARY KEY CHECK(id=1), database_id TEXT NOT NULL)"
)
_APPLICATION_ID = 0x48565441


class InboxError(Exception):
    def __init__(self, code="INBOX_UNAVAILABLE"):
        self.code = code if type(code) is str and code in _ERRORS else "INBOX_UNAVAILABLE"
        super().__init__(self.code)


def require(condition, code="INVALID_INBOX_REQUEST"):
    if not condition:
        raise InboxError(code)


def safe(method):
    @wraps(method)
    def call(*args, **kwargs):
        code = "INBOX_UNAVAILABLE"
        try:
            return method(*args, **kwargs)
        except InboxError as error:
            code = error.code
        except Exception:
            pass
        args = kwargs = None
        raise InboxError(code)

    return call


def profile_digest(profile):
    require(type(profile) is AppExecutionProfile)
    return hashlib.sha256(canonical(asdict(profile))).hexdigest()


def _binding(request):
    data = asdict(request)
    for name in ("delivery_id", "received_at", "api_observed_at", "expires_at"):
        del data[name]
    return hashlib.sha256(canonical(data)).hexdigest()


def _decode_request(encoded):
    require(type(encoded) is str and len(encoded) <= 8192, "INBOX_UNAVAILABLE")
    data = json.loads(encoded)
    data["context"] = RequestedPR(**data["context"])
    request = AppAnalysisRequest(**data)
    request.validate()
    return request


def _server_now(db):
    """Trusted SQLite host time, never a clock value submitted by a webhook/worker."""
    return db.execute("SELECT CAST(strftime('%s','now') AS INTEGER)").fetchone()[0]


@dataclass(frozen=True)
class InboxLimits:
    max_work_items: int = 1000
    max_delivery_ids: int = 4000
    max_database_bytes: int = 1024**3
    max_result_bytes: int = 768 * 1024
    work_seconds: int = 3600
    lease_seconds: int = 90
    max_attempts: int = 3
    backoff_seconds: int = 2
    max_backoff_seconds: int = 60
    retention_seconds: int = 86400
    cleanup_batch: int = 64
    backend_seconds: int = 5

    def validate(self, policy):
        ranges = {
            "max_work_items": (1, 100000),
            "max_delivery_ids": (1, 1000000),
            "max_database_bytes": (64 * 1024, 16 * 1024**3),
            "max_result_bytes": (2048, 16 * 1024**2),
            "work_seconds": (1, 86400),
            "lease_seconds": (1, 300),
            "max_attempts": (1, 10),
            "backoff_seconds": (1, 300),
            "max_backoff_seconds": (1, 3600),
            "retention_seconds": (1, 30 * 86400),
            "cleanup_batch": (1, 256),
            "backend_seconds": (1, 10),
        }
        require(all(integer(getattr(self, k), low, high) for k, (low, high) in ranges.items()))
        require(self.max_delivery_ids >= self.max_work_items)
        require(self.retention_seconds >= policy.max_event_seconds + policy.request_seconds)
        require(self.max_backoff_seconds >= self.backoff_seconds)


@dataclass(frozen=True)
class AdmissionResult:
    status: str  # accepted / duplicate / rejected / unavailable; no HTTP transport here
    work_id: str | None = None
    diagnostic: str | None = None


@dataclass(frozen=True)
class WorkClaim(ProtectedHandle):
    work_id: str
    request: AppAnalysisRequest = field(repr=False)
    generation: int
    expires_at: int
    _owner: OwnershipToken = field(repr=False)


@dataclass(frozen=True)
class InboxWork:
    work_id: str
    request: AppAnalysisRequest = field(repr=False)
    state: str
    attempts: int
    generation: int
    available_at: int
    lease_until: int
    admitted_at: int
    completed_at: int | None
    retain_until: int
    diagnostic: str | None


class SQLiteAppInbox(ProtectedHandle):
    @safe
    def __init__(
        self,
        path,
        *,
        policy,
        execution_profile_sha256,
        limits=InboxLimits(),
        expected_database_id=None,
    ):
        """OPEN_EXISTING_DATABASE; never provision or repair missing storage.

        Version 1 stores retain their original schema, configuration and clock
        floor. Version 2 requires an independently saved database identity.
        """
        self._configure(path, policy, execution_profile_sha256, limits, expected_database_id)
        require(path.exists() or path.is_symlink(), "INBOX_MISSING")
        with self._transaction("open", initializing=True) as (db, _now):
            self._database(db)

    def _configure(self, path, policy, execution_profile_sha256, limits, expected_database_id):
        require(type(policy) is AppIngressPolicy and type(limits) is InboxLimits)
        policy.validate()
        limits.validate(policy)
        require(digest(execution_profile_sha256))
        require(type(path) is type(Path()) and path.is_absolute())
        self.policy, self.limits = policy, limits
        self.profile_sha256 = execution_profile_sha256
        self.__path = path
        require(expected_database_id is None or digest(expected_database_id))
        self.database_id = expected_database_id
        self.__file_identity = None
        self.__config = canonical(
            {
                "policy": asdict(policy),
                "limits": asdict(limits),
                "profile_sha256": execution_profile_sha256,
            }
        ).decode()
        parent = path.parent.lstat()
        require(
            stat.S_ISDIR(parent.st_mode)
            and parent.st_uid == os.getuid()
            and stat.S_IMODE(parent.st_mode) & 0o077 == 0,
            "INBOX_UNAVAILABLE",
        )
        resolved = path.parent.resolve(strict=True) / path.name
        # The worker must never see the inbox through its trusted runtime/SDK mounts.
        mounts = (
            Path(__file__).resolve().parents[2],
            Path(sys.prefix).resolve(),
            Path(sys.base_prefix).resolve(),
            Path("/usr"),
            Path("/lib"),
            Path("/lib64"),
        )
        require(not any(resolved.is_relative_to(p) for p in mounts), "INBOX_UNAVAILABLE")

    @classmethod
    @safe
    def provision(
        cls, path, *, policy, execution_profile_sha256, limits=InboxLimits(), database_id=None
    ):
        """EXPLICIT_INITIAL_PROVISIONING; never replace an existing path.

        All cooperating provisioners lock the private parent directory. Only a
        fully committed and fsynced staging database is renamed into place.
        Interrupted staging files are not adopted, searched or destructively
        repaired; they contain no admitted work. Open-existing never creates.
        """
        obj = cls.__new__(cls)
        obj._configure(
            path,
            policy,
            execution_profile_sha256,
            limits,
            secrets.token_hex(32) if database_id is None else database_id,
        )
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stage = None
        try:
            # Nonblocking, bounded provisioning. No persistent lock file or queue.
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            parent = path.parent.lstat()
            info = os.fstat(directory)
            require(
                (parent.st_dev, parent.st_ino) == (info.st_dev, info.st_ino), "INBOX_UNAVAILABLE"
            )
            require(not path.exists() and not path.is_symlink(), "INBOX_ALREADY_EXISTS")
            stage = path.parent / (".inbox-provision-" + secrets.token_hex(16))
            descriptor = os.open(stage, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            os.close(descriptor)
            obj.__path = stage
            with obj._transaction("provision", initializing=True) as (db, now):
                for statement in _SCHEMA:
                    db.execute(statement)
                db.execute(_IDENTITY_SCHEMA)
                db.execute("PRAGMA user_version=2")
                db.execute(f"PRAGMA application_id={_APPLICATION_ID}")
                db.execute("INSERT INTO inbox_identity VALUES (1,?)", (obj.database_id,))
                db.execute("INSERT INTO metadata VALUES (1,?,?)", (obj.__config, now))
            with stage.open("rb") as file:
                os.fsync(file.fileno())
            obj._fault("provision:before_publish")
            require(not path.exists() and not path.is_symlink(), "INBOX_ALREADY_EXISTS")
            stage.rename(path)
            os.fsync(directory)
            obj.__path = path
            obj._fault("provision:after_publish")
            return obj
        finally:
            if stage is not None and stage.exists():
                stage.unlink()  # only this invocation's unpublished temporary file
            os.close(directory)

    def _database(self, db):
        version = db.execute("PRAGMA user_version").fetchone()[0]
        require(version in (1, 2), "INBOX_UNAVAILABLE")
        expected = {s.split()[2].split("(")[0]: s for s in _SCHEMA if s.startswith("CREATE ")}
        if version == 2:
            expected["inbox_identity"] = _IDENTITY_SCHEMA
        actual = {
            r["name"]: r["sql"]
            for r in db.execute("SELECT name,sql FROM sqlite_master WHERE sql IS NOT NULL")
        }
        require(actual == expected, "INBOX_UNAVAILABLE")
        require(
            db.execute("PRAGMA application_id").fetchone()[0]
            == (0 if version == 1 else _APPLICATION_ID),
            "INBOX_UNAVAILABLE",
        )
        if version == 2:
            require(self.database_id is not None, "INBOX_IDENTITY_REQUIRED")
            identity = db.execute("SELECT * FROM inbox_identity").fetchall()
            require(
                len(identity) == 1
                and identity[0]["id"] == 1
                and identity[0]["database_id"] == self.database_id,
                "INBOX_IDENTITY_MISMATCH",
            )
        else:
            require(self.database_id is None, "INBOX_IDENTITY_MISMATCH")
        meta = db.execute("SELECT * FROM metadata").fetchall()
        require(
            len(meta) == 1 and meta[0]["id"] == 1 and meta[0]["config"] == self.__config,
            "INBOX_POLICY_MISMATCH",
        )
        require(integer(meta[0]["floor"], 0), "INBOX_UNAVAILABLE")
        return meta[0]

    def _file(self):
        parent, info = self.__path.parent.lstat(), self.__path.lstat()
        require(
            stat.S_ISDIR(parent.st_mode)
            and parent.st_uid == os.getuid()
            and stat.S_IMODE(parent.st_mode) & 0o077 == 0,
            "INBOX_UNAVAILABLE",
        )
        identity = (info.st_dev, info.st_ino)
        require(self.__file_identity in (None, identity), "INBOX_IDENTITY_MISMATCH")
        self.__file_identity = identity
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_size <= self.limits.max_database_bytes,
            "INBOX_UNAVAILABLE",
        )

    def _fault(self, _phase):
        """Private failure-injection seam; tests can terminate a controller here."""

    @contextmanager
    def _transaction(self, operation, *, initializing=False):
        db, error = None, None
        deadline = time.monotonic() + self.limits.backend_seconds
        try:
            self._file()
            db = sqlite3.connect(
                self.__path.as_uri() + "?mode=rw",
                uri=True,
                timeout=self.limits.backend_seconds,
                isolation_level=None,
            )
            db.row_factory = sqlite3.Row
            require(
                db.execute("PRAGMA journal_mode").fetchone()[0] == "delete", "INBOX_UNAVAILABLE"
            )
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA secure_delete=ON")
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            pages = self.limits.max_database_bytes // page_size
            require(
                db.execute(f"PRAGMA max_page_count={pages}").fetchone()[0] <= pages,
                "INBOX_CAPACITY",
            )
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 100)
            db.execute("BEGIN IMMEDIATE")
            now = _server_now(db)
            require(integer(now), "INBOX_UNAVAILABLE")
            if not initializing:
                meta = self._database(db)
                require(integer(meta["floor"], 0) and now >= meta["floor"], "CLOCK_ROLLBACK")
                db.execute("UPDATE metadata SET floor=? WHERE id=1", (now,))
            yield db, now
            require(time.monotonic() < deadline, "INBOX_DEADLINE")
            self._fault(operation + ":before_commit")
            db.execute("COMMIT")
            self._fault(operation + ":after_commit")
        except InboxError as caught:
            error = caught.code
        except Exception:
            error = "INBOX_UNAVAILABLE"
        finally:
            if db is not None:
                db.close()  # incomplete transactions roll back; os._exit is covered by the journal
        if error:
            raise InboxError(error)

    def _request(self, row):
        request = _decode_request(row["request"])
        require(
            (
                request.app_id,
                request.installation_id,
                request.repository_id,
                request.owner_id,
                request.analysis_policy_version,
            )
            == (
                self.policy.app_id,
                self.policy.installation_id,
                self.policy.repository_id,
                self.policy.owner_id,
                self.policy.analysis_policy_version,
            ),
            "INBOX_POLICY_MISMATCH",
        )
        require(
            request.body_sha256 == row["body_sha"] and _binding(request) == row["binding_sha"],
            "INBOX_UNAVAILABLE",
        )
        require(
            hashlib.sha256((self.profile_sha256 + row["binding_sha"]).encode()).hexdigest()
            == row["work_id"],
            "INBOX_UNAVAILABLE",
        )
        return request

    def _view(self, row):
        if row is None:
            return None
        request = self._request(row)
        require(row["state"] in ("PENDING", "RUNNING", *TERMINAL), "INBOX_UNAVAILABLE")
        require(
            integer(row["attempts"], 0, self.limits.max_attempts) and integer(row["generation"], 0),
            "INBOX_UNAVAILABLE",
        )
        require(
            all(
                integer(row[k], 0) for k in ("available", "lease_until", "admitted", "retain_until")
            )
            and integer(row["deadline"])
            and row["deadline"] == row["admitted"] + self.limits.work_seconds
            and row["generation"] == row["attempts"],
            "INBOX_UNAVAILABLE",
        )
        if row["state"] == "RUNNING":
            require(
                row["attempts"] > 0
                and digest(row["owner_hash"])
                and row["admitted"] < row["lease_until"] <= row["deadline"],
                "INBOX_UNAVAILABLE",
            )
        require(row["diagnostic"] is None or row["diagnostic"] in _DIAGNOSTICS, "INBOX_UNAVAILABLE")
        return InboxWork(
            row["work_id"],
            request,
            row["state"],
            row["attempts"],
            row["generation"],
            row["available"],
            row["lease_until"],
            row["admitted"],
            row["finished"],
            row["retain_until"],
            row["diagnostic"],
        )

    def _backoff(self, attempts):
        return min(
            self.limits.max_backoff_seconds, self.limits.backoff_seconds * 2 ** (attempts - 1)
        )

    def _maintenance(self, db, now):
        batch = self.limits.cleanup_batch
        rows = db.execute(
            "SELECT * FROM work WHERE state='PENDING' AND deadline<=? OR "
            "state='RUNNING' AND lease_until<=? ORDER BY admitted LIMIT ?",
            (now, now, batch),
        ).fetchall()
        for row in rows:
            self._view(row)
            if row["deadline"] <= now:
                state, code, available = "CANCELLED", "WORK_EXPIRED", now
            elif row["attempts"] >= self.limits.max_attempts:
                state, code, available = "FAILED", "RETRY_EXHAUSTED", now
            else:
                state, code, available = "PENDING", None, now + self._backoff(row["attempts"])
            terminal = state in TERMINAL
            db.execute(
                "UPDATE work SET state=?,owner_hash=NULL,lease_until=0,available=?,"
                "diagnostic=?,finished=?,retain_until=? WHERE work_id=?",
                (
                    state,
                    available,
                    code,
                    now if terminal else None,
                    max(row["retain_until"], now + self.limits.retention_seconds)
                    if terminal
                    else row["retain_until"],
                    row["work_id"],
                ),
            )
        obsolete = db.execute(
            "SELECT work_id FROM work WHERE state IN ('COMPLETED','FAILED','CANCELLED') "
            "AND retain_until<=? ORDER BY retain_until LIMIT ?",
            (now, batch),
        ).fetchall()
        for row in obsolete:
            db.execute("DELETE FROM work WHERE work_id=?", (row["work_id"],))
        return len(rows), len(obsolete)

    @safe
    def _admit_verified(self, request):
        """Trusted ingress only. HMAC and independent context verification precede this call."""
        require(type(request) is AppAnalysisRequest)
        request.validate()
        require(
            (
                request.app_id,
                request.installation_id,
                request.repository_id,
                request.owner_id,
                request.analysis_policy_version,
            )
            == (
                self.policy.app_id,
                self.policy.installation_id,
                self.policy.repository_id,
                self.policy.owner_id,
                self.policy.analysis_policy_version,
            ),
            "INBOX_POLICY_MISMATCH",
        )
        binding_sha = _binding(request)
        work_id = hashlib.sha256((self.profile_sha256 + binding_sha).encode()).hexdigest()
        with self._transaction("admit") as (db, now):
            require(
                request.received_at <= now < request.expires_at
                and now - self.policy.max_observation_seconds <= request.api_observed_at <= now
                and now - self.policy.max_event_seconds <= request.context.updated_at <= now,
                "INVALID_INBOX_REQUEST",
            )
            delivery = db.execute(
                "SELECT * FROM deliveries WHERE guid=?", (request.delivery_id,)
            ).fetchone()
            if delivery is not None:
                require(
                    delivery["body_sha"] == request.body_sha256 and delivery["work_id"] == work_id,
                    "DELIVERY_CONFLICT",
                )
                row = db.execute("SELECT * FROM work WHERE work_id=?", (work_id,)).fetchone()
                require(row is not None and row["binding_sha"] == binding_sha, "CONTEXT_CONFLICT")
                self._request(row)
                db.execute(
                    "UPDATE work SET retain_until=MAX(retain_until,?) WHERE work_id=?",
                    (now + self.limits.retention_seconds, work_id),
                )
                result = AdmissionResult("duplicate", work_id)
            else:
                self._maintenance(db, now)
                require(
                    db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0]
                    < self.limits.max_delivery_ids,
                    "INBOX_CAPACITY",
                )
                row = db.execute(
                    "SELECT * FROM work WHERE body_sha=?", (request.body_sha256,)
                ).fetchone()
                if row is not None:
                    require(
                        row["work_id"] == work_id and row["binding_sha"] == binding_sha,
                        "CONTEXT_CONFLICT",
                    )
                    self._request(row)
                    db.execute(
                        "UPDATE work SET retain_until=MAX(retain_until,?) WHERE work_id=?",
                        (now + self.limits.retention_seconds, work_id),
                    )
                    result = AdmissionResult("duplicate", work_id)
                else:
                    require(
                        db.execute("SELECT COUNT(*) FROM work").fetchone()[0]
                        < self.limits.max_work_items,
                        "INBOX_CAPACITY",
                    )
                    db.execute(
                        "INSERT INTO work (work_id,body_sha,request,binding_sha,admitted,deadline,"
                        "state,available,retain_until) VALUES (?,?,?,?,?,?,'PENDING',?,?)",
                        (
                            work_id,
                            request.body_sha256,
                            canonical(asdict(request)).decode(),
                            binding_sha,
                            now,
                            now + self.limits.work_seconds,
                            now,
                            now + self.limits.retention_seconds,
                        ),
                    )
                    result = AdmissionResult("accepted", work_id)
                db.execute(
                    "INSERT INTO deliveries VALUES (?,?,?)",
                    (request.delivery_id, request.body_sha256, work_id),
                )
        return result

    @safe
    def inspect(self, work_id):
        require(digest(work_id))
        with self._transaction("inspect") as (db, _now):
            result = self._view(
                db.execute("SELECT * FROM work WHERE work_id=?", (work_id,)).fetchone()
            )
        return result

    @safe
    def cleanup(self):
        with self._transaction("cleanup") as (db, now):
            result = self._maintenance(db, now)
        return result

    @safe
    def claim(self):
        with self._transaction("claim") as (db, now):
            self._maintenance(db, now)
            row = db.execute(
                "SELECT * FROM work WHERE state='PENDING' AND available<=? AND deadline>? "
                "AND attempts<? ORDER BY admitted,work_id LIMIT 1",
                (now, now, self.limits.max_attempts),
            ).fetchone()
            result = None
            if row is not None:
                view = self._view(row)
                owner = OwnershipToken(secrets.token_hex(32))
                generation = view.generation + 1
                require(integer(generation), "INBOX_UNAVAILABLE")
                expires = min(now + self.limits.lease_seconds, row["deadline"])
                db.execute(
                    "UPDATE work SET state='RUNNING',attempts=attempts+1,generation=?,"
                    "owner_hash=?,lease_until=?,diagnostic=NULL WHERE work_id=?",
                    (generation, owner._verifier(), expires, view.work_id),
                )
                result = WorkClaim(view.work_id, view.request, generation, expires, owner)
        return result

    def _owned(self, db, now, claim, *, completed=False):
        require(type(claim) is WorkClaim and type(claim._owner) is OwnershipToken, "LEASE_LOST")
        require(
            digest(claim.work_id) and integer(claim.generation) and integer(claim.expires_at),
            "LEASE_LOST",
        )
        row = db.execute("SELECT * FROM work WHERE work_id=?", (claim.work_id,)).fetchone()
        require(
            row is not None
            and row["state"] in (("RUNNING", "COMPLETED") if completed else ("RUNNING",))
            and row["generation"] == claim.generation
            and row["owner_hash"] == claim._owner._verifier()
            and row["lease_until"] == claim.expires_at
            and now < claim.expires_at
            and now < row["deadline"],
            "LEASE_LOST",
        )
        require(self._request(row) == claim.request, "LEASE_LOST")
        return row

    @safe
    def check_claim(self, claim):
        with self._transaction("fence") as (db, now):
            self._owned(db, now, claim)
        return True

    @safe
    def fail(self, claim, *, diagnostic, retryable=False, cancelled=False):
        require(
            type(retryable) is bool and type(cancelled) is bool and not (retryable and cancelled)
        )
        code = (
            diagnostic
            if type(diagnostic) is str and diagnostic in _DIAGNOSTICS
            else "DISPATCH_FAILED"
        )
        with self._transaction("fail") as (db, now):
            row = self._owned(db, now, claim)
            if cancelled:
                state = "CANCELLED"
            elif retryable and row["attempts"] < self.limits.max_attempts:
                state = "PENDING"
            else:
                state = "FAILED"
            available = now + self._backoff(row["attempts"]) if state == "PENDING" else now
            db.execute(
                "UPDATE work SET state=?,owner_hash=NULL,lease_until=0,available=?,"
                "diagnostic=?,finished=?,retain_until=MAX(retain_until,?) WHERE work_id=?",
                (
                    state,
                    available,
                    code,
                    now if state in TERMINAL else None,
                    now + self.limits.retention_seconds,
                    claim.work_id,
                ),
            )
        return state

    def _validate_result(self, original, result, worker, profile):
        require(profile_digest(profile) == self.profile_sha256, "INBOX_POLICY_MISMATCH")
        require(
            type(worker) is AppWorkerRequest and type(result) is AppLocalResult,
            "REPORT_INTEGRITY_FAILED",
        )
        context = original.context
        require(
            (
                worker.app_id,
                worker.installation_id,
                worker.repository_id,
                worker.owner_id,
                worker.pull_request,
                worker.pull_request_id,
                worker.head_repository_id,
                worker.head_owner_id,
                worker.base_sha,
                worker.head_sha,
                worker.analysis_policy_version,
            )
            == (
                original.app_id,
                original.installation_id,
                original.repository_id,
                original.owner_id,
                context.pull_request,
                context.pull_request_id,
                context.head_repository_id,
                context.head_owner_id,
                context.base_sha,
                context.head_sha,
                original.analysis_policy_version,
            ),
            "REPORT_INTEGRITY_FAILED",
        )
        require(
            result.analysis_completed is True
            and result.integrity_verified is True
            and verify_local_result(result, worker, profile),
            "REPORT_INTEGRITY_FAILED",
        )
        from helm_valuetrace.snapshot_analysis.report import encode_bounded

        document = json.loads(result.analysis_json)
        require(
            encode_bounded(document, profile.limits.max_report_bytes) == result.analysis_json
            and document["metadata"]["helm_semantics"]
            == {"base": profile.helm_major_version, "head": profile.helm_major_version},
            "REPORT_INTEGRITY_FAILED",
        )

    @safe
    def complete(self, claim, *, result, worker, profile):
        require(type(claim) is WorkClaim, "LEASE_LOST")
        self._validate_result(claim.request, result, worker, profile)
        packed = canonical(asdict(result)).decode()
        require(len(packed) <= self.limits.max_result_bytes, "RESULT_BYTES_LIMIT")
        with self._transaction("complete") as (db, now):
            row = self._owned(db, now, claim, completed=True)
            require(now < worker.expires_at <= claim.expires_at, "LEASE_LOST")
            if row["state"] == "COMPLETED":
                previous = AppLocalResult(**json.loads(row["result"]))
                require(
                    previous.analysis_json == result.analysis_json
                    and previous.markdown == result.markdown
                    and previous.json_sha256 == result.json_sha256
                    and previous.markdown_sha256 == result.markdown_sha256,
                    "RESULT_CONFLICT",
                )
                result_state = "duplicate"
            else:
                db.execute(
                    "UPDATE work SET state='COMPLETED',result=?,worker=?,finished=?,"
                    "retain_until=MAX(retain_until,?),diagnostic=NULL WHERE work_id=?",
                    (
                        packed,
                        canonical(asdict(worker)).decode(),
                        now,
                        now + self.limits.retention_seconds,
                        claim.work_id,
                    ),
                )
                result_state = "completed"
        return result_state

    @safe
    def load_report(self, work_id, *, profile):
        require(digest(work_id))
        with self._transaction("load") as (db, _now):
            row = db.execute("SELECT * FROM work WHERE work_id=?", (work_id,)).fetchone()
            require(row is not None and row["state"] == "COMPLETED", "INVALID_INBOX_REQUEST")
            request = self._request(row)
            require(
                type(row["result"]) is str
                and len(row["result"]) <= self.limits.max_result_bytes
                and type(row["worker"]) is str
                and len(row["worker"]) <= 8192,
                "REPORT_INTEGRITY_FAILED",
            )
            result = AppLocalResult(**json.loads(row["result"]))
            worker = AppWorkerRequest(**json.loads(row["worker"]))
            self._validate_result(request, result, worker, profile)
        return result
