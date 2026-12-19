"""Finite pilot evidence ledger and disabled ASGI callable; never analysis admission.

No listener, framework route, provider, worker or publisher is installed. Raw
payloads/signatures are transient. Evidence cannot reconstruct a signed request.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import stat
import sys
import time
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from pathlib import Path

from .app_inbox import _server_now
from .app_ingress import RequestedPR, _timestamp
from .app_preparation import canonical
from .pilot_auth import PilotError, PilotScope, check, safe
from .producer_identity.crypto import digest, integer
from .producer_identity.errors import ProtectedHandle
from .rest_http import parse_json
from .secrets import Secret

_GUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_ACTIONS = ("opened", "synchronize", "reopened", "closed", "edited")
_SCHEMA = (
    "CREATE TABLE metadata (id INTEGER PRIMARY KEY CHECK(id=1), config TEXT NOT NULL, "
    "database_id TEXT NOT NULL, floor INTEGER NOT NULL, expires INTEGER NOT NULL)",
    "CREATE TABLE captures (guid TEXT PRIMARY KEY, body_sha TEXT NOT NULL, "
    "body_bytes INTEGER NOT NULL, "
    "event TEXT NOT NULL, projection TEXT NOT NULL, projection_sha TEXT NOT NULL, "
    "first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL, hits INTEGER NOT NULL)",
)
_APPLICATION_ID = 0x48565043


@dataclass(frozen=True)
class CaptureLimits:
    max_records: int = 200
    max_hits: int = 20
    max_body_bytes: int = 256 * 1024
    max_projection_bytes: int = 8192
    max_evidence_bytes: int = 1024**2
    max_database_bytes: int = 4 * 1024**2
    session_seconds: int = 3600
    backend_seconds: int = 1

    def validate(self):
        for key, maximum in (
            ("max_records", 200),
            ("max_hits", 100),
            ("max_body_bytes", 256 * 1024),
            ("max_projection_bytes", 8192),
            ("max_evidence_bytes", 1024**2),
            ("max_database_bytes", 4 * 1024**2),
            ("session_seconds", 3600),
            ("backend_seconds", 2),
        ):
            check(integer(getattr(self, key), 1, maximum))
        check(self.max_database_bytes >= 64 * 1024)


@dataclass(frozen=True)
class CaptureEvidence:
    guid: str
    body_sha256: str
    body_bytes: int
    event: str
    projection: str
    first_seen: int
    last_seen: int
    receipts: int
    analysis_authorized: bool = False
    publication_approved: bool = False


def _projection(body, event, scope):
    data = parse_json(body, 256 * 1024)
    check(type(data) is dict, "INVALID_CAPTURE")
    if event == "ping":
        return {"event": "ping", "analysis_authorized": False}
    check(event == "pull_request", "INVALID_CAPTURE")
    action, repo, installation, pr = (
        data["action"],
        data["repository"],
        data["installation"],
        data["pull_request"],
    )
    check(action in _ACTIONS and type(action) is str, "INVALID_CAPTURE")
    check(
        integer(repo["id"])
        and repo["id"] == scope.repository_id
        and integer(repo["owner"]["id"])
        and repo["owner"]["id"] == scope.owner_id
        and repo["private"] is False
        and integer(installation["id"])
        and installation["id"] == scope.installation_id,
        "INVALID_CAPTURE",
    )
    base, head = pr["base"], pr["head"]
    check(
        base["repo"]["id"] == repo["id"]
        and integer(base["repo"]["id"])
        and base["repo"]["owner"]["id"] == scope.owner_id
        and integer(base["repo"]["owner"]["id"])
        and base["repo"]["private"] is False,
        "INVALID_CAPTURE",
    )
    context = RequestedPR(
        pr["number"],
        pr["id"],
        base["sha"],
        head["sha"],
        head["repo"]["id"],
        head["repo"]["owner"]["id"],
        False,
        head["repo"]["private"],
        _timestamp(pr["updated_at"]),
    )
    context.validate()
    check(
        integer(data["number"])
        and data["number"] == context.pull_request
        and pr["state"] in ("open", "closed"),
        "INVALID_CAPTURE",
    )
    # Claimed context and enrolled App identity are not current authorization.
    return {
        "event": event,
        "action": action,
        "installation_id": installation["id"],
        "repository_id": repo["id"],
        "owner_id": scope.owner_id,
        "state": pr["state"],
        "context": asdict(context),
        "analysis_authorized": False,
    }


class SQLiteCaptureLedger(ProtectedHandle):
    """One enrolled finite capture session; no replay pruning/work/publication APIs.

    FULL commits assume honest local fsync. The trusted host owns the directory.
    Use explicit provisioning and pin its identity independently before activation.
    """

    @safe
    def __init__(self, path, *, scope, database_id, limits=CaptureLimits()):
        self._configure(path, scope, database_id, limits)
        check(path.exists() or path.is_symlink(), "CAPTURE_MISSING")
        with self._transaction("open"):
            pass

    def _configure(self, path, scope, database_id, limits):
        check(
            type(path) is type(Path())
            and path.is_absolute()
            and type(scope) is PilotScope
            and digest(database_id)
            and type(limits) is CaptureLimits
        )
        scope.validate()
        limits.validate()
        self.scope, self.database_id, self.limits = scope, database_id, limits
        self.__path, self.__inode = path, None
        self.__config = canonical({"scope": asdict(scope), "limits": asdict(limits)}).decode()
        self._parent()
        resolved = path.parent.resolve(strict=True) / path.name
        mounts = (
            Path(__file__).resolve().parents[2],
            Path(sys.prefix).resolve(),
            Path(sys.base_prefix).resolve(),
            Path("/usr"),
            Path("/lib"),
            Path("/lib64"),
        )
        check(not any(resolved.is_relative_to(p) for p in mounts), "CAPTURE_UNAVAILABLE")

    def _parent(self):
        info = self.__path.parent.lstat()
        check(
            stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) & 0o077 == 0,
            "CAPTURE_UNAVAILABLE",
        )

    def _file(self):
        self._parent()
        info = self.__path.lstat()
        check(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_size <= self.limits.max_database_bytes,
            "CAPTURE_UNAVAILABLE",
        )
        identity = (info.st_dev, info.st_ino)
        check(self.__inode in (None, identity), "CAPTURE_UNAVAILABLE")
        self.__inode = identity

    @classmethod
    @safe
    def provision(cls, path, *, scope, limits=CaptureLimits(), database_id=None):
        obj = cls.__new__(cls)
        obj._configure(
            path, scope, secrets.token_hex(32) if database_id is None else database_id, limits
        )
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stage = None
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            check(not path.exists() and not path.is_symlink(), "CAPTURE_EXISTS")
            stage = path.parent / (".capture-provision-" + secrets.token_hex(16))
            descriptor = os.open(stage, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            os.close(descriptor)
            obj.__path = stage
            with obj._transaction("provision", initializing=True) as (db, now):
                for statement in _SCHEMA:
                    db.execute(statement)
                db.execute("PRAGMA user_version=1")
                db.execute(f"PRAGMA application_id={_APPLICATION_ID}")
                db.execute(
                    "INSERT INTO metadata VALUES (1,?,?,?,?)",
                    (obj.__config, obj.database_id, now, now + limits.session_seconds),
                )
            with stage.open("rb") as file:
                os.fsync(file.fileno())
            obj._fault("provision:before_publish")
            check(not path.exists() and not path.is_symlink(), "CAPTURE_EXISTS")
            stage.rename(path)
            os.fsync(directory)
            obj.__path = path
            obj._fault("provision:after_publish")
            return obj
        finally:
            if stage is not None and stage.exists():
                stage.unlink()
            os.close(directory)

    def _fault(self, _phase):
        """Private injection point for local crash/commit-uncertainty tests."""

    @contextmanager
    def _transaction(self, operation, *, initializing=False, deadline=None):
        db, code = None, None
        deadline = min(
            time.monotonic() + self.limits.backend_seconds,
            deadline if deadline is not None else float("inf"),
        )
        try:
            self._file()
            check(time.monotonic() < deadline, "PILOT_DEADLINE")
            db = sqlite3.connect(
                self.__path.as_uri() + "?mode=rw",
                uri=True,
                timeout=max(0.001, deadline - time.monotonic()),
                isolation_level=None,
            )
            db.row_factory = sqlite3.Row
            check(
                db.execute("PRAGMA journal_mode").fetchone()[0] == "delete", "CAPTURE_UNAVAILABLE"
            )
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA secure_delete=ON")
            size = db.execute("PRAGMA page_size").fetchone()[0]
            pages = self.limits.max_database_bytes // size
            check(
                db.execute(f"PRAGMA max_page_count={pages}").fetchone()[0] <= pages,
                "CAPTURE_CAPACITY",
            )
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 100)
            db.execute("BEGIN IMMEDIATE")
            now = _server_now(db)
            check(integer(now), "CAPTURE_UNAVAILABLE")
            if not initializing:
                expected = {s.split()[2]: s for s in _SCHEMA}
                actual = {
                    r["name"]: r["sql"]
                    for r in db.execute("SELECT name,sql FROM sqlite_master WHERE sql IS NOT NULL")
                }
                check(
                    actual == expected
                    and db.execute("PRAGMA user_version").fetchone()[0] == 1
                    and db.execute("PRAGMA application_id").fetchone()[0] == _APPLICATION_ID,
                    "CAPTURE_UNAVAILABLE",
                )
                rows = db.execute("SELECT * FROM metadata").fetchall()
                check(
                    len(rows) == 1
                    and rows[0]["id"] == 1
                    and rows[0]["config"] == self.__config
                    and rows[0]["database_id"] == self.database_id
                    and integer(rows[0]["expires"]),
                    "CAPTURE_UNAVAILABLE",
                )
                check(integer(rows[0]["floor"], 0) and now >= rows[0]["floor"], "CLOCK_ROLLBACK")
                db.execute("UPDATE metadata SET floor=? WHERE id=1", (now,))
            yield db, now
            check(time.monotonic() < deadline, "PILOT_DEADLINE")
            self._fault(operation + ":before_commit")
            db.execute("COMMIT")
            self._fault(operation + ":after_commit")
        except PilotError as error:
            code = error.code
        except Exception:
            code = "CAPTURE_UNAVAILABLE"
        finally:
            if db is not None:
                db.close()
        if code:
            raise PilotError(code)

    @safe
    def capture(self, body, *, signature, event, guid, secret, deadline=None):
        check(
            type(body) is bytes
            and 0 < len(body) <= self.limits.max_body_bytes
            and type(secret) is Secret
            and 32 <= len(secret._authorization_value()) <= 256,
            "INVALID_CAPTURE",
        )
        check(
            type(signature) is str and re.fullmatch(r"sha256=[0-9a-f]{64}", signature),
            "INVALID_SIGNATURE",
        )
        expected = (
            "sha256="
            + hmac.new(
                secret._authorization_value().encode("ascii"), body, hashlib.sha256
            ).hexdigest()
        )
        check(hmac.compare_digest(expected, signature), "INVALID_SIGNATURE")
        check(
            type(guid) is str and re.fullmatch(_GUID, guid) and event in ("pull_request", "ping"),
            "INVALID_CAPTURE",
        )
        projection = None
        with suppress(Exception):
            projection = canonical(_projection(body, event, self.scope)).decode()
        check(projection is not None, "INVALID_CAPTURE")
        check(len(projection) <= self.limits.max_projection_bytes, "CAPTURE_CAPACITY")
        sha = hashlib.sha256(body).hexdigest()
        with self._transaction("capture", deadline=deadline) as (db, now):
            check(now < db.execute("SELECT expires FROM metadata").fetchone()[0], "PILOT_DEADLINE")
            old = db.execute("SELECT * FROM captures WHERE guid=?", (guid,)).fetchone()
            if old is not None:
                self._evidence(old)
                check(
                    old["body_sha"] == sha
                    and old["event"] == event
                    and old["projection"] == projection,
                    "CAPTURE_CONFLICT",
                )
                check(old["hits"] < self.limits.max_hits, "CAPTURE_CAPACITY")
                db.execute("UPDATE captures SET hits=hits+1,last_seen=? WHERE guid=?", (now, guid))
                status = "duplicate"
            else:
                count, used = db.execute(
                    "SELECT COUNT(*),COALESCE(SUM(length(projection)+256),0) FROM captures"
                ).fetchone()
                check(
                    count < self.limits.max_records
                    and used + len(projection) + 256 <= self.limits.max_evidence_bytes,
                    "CAPTURE_CAPACITY",
                )
                alias = db.execute(
                    "SELECT guid FROM captures WHERE body_sha=? LIMIT 1", (sha,)
                ).fetchone()
                db.execute(
                    "INSERT INTO captures VALUES (?,?,?,?,?,?,?,?,1)",
                    (
                        guid,
                        sha,
                        len(body),
                        event,
                        projection,
                        hashlib.sha256(projection.encode()).hexdigest(),
                        now,
                        now,
                    ),
                )
                status = "alias" if alias else "captured"
        return status

    def _evidence(self, row):
        check(
            type(row["guid"]) is str
            and re.fullmatch(_GUID, row["guid"])
            and digest(row["body_sha"])
            and integer(row["body_bytes"], 1, self.limits.max_body_bytes)
            and integer(row["hits"], 1, self.limits.max_hits)
            and integer(row["first_seen"])
            and integer(row["last_seen"], row["first_seen"])
            and row["event"] in ("pull_request", "ping")
            and type(row["projection"]) is str
            and len(row["projection"]) <= self.limits.max_projection_bytes
            and hashlib.sha256(row["projection"].encode()).hexdigest() == row["projection_sha"],
            "CAPTURE_UNAVAILABLE",
        )
        data = json.loads(row["projection"])
        check(canonical(data).decode() == row["projection"], "CAPTURE_UNAVAILABLE")
        if row["event"] == "ping":
            check(data == {"event": "ping", "analysis_authorized": False}, "CAPTURE_UNAVAILABLE")
        else:
            check(
                set(data)
                == {
                    "event",
                    "action",
                    "installation_id",
                    "repository_id",
                    "owner_id",
                    "state",
                    "context",
                    "analysis_authorized",
                }
                and data["event"] == row["event"]
                and data["action"] in _ACTIONS
                and data["installation_id"] == self.scope.installation_id
                and data["repository_id"] == self.scope.repository_id
                and data["owner_id"] == self.scope.owner_id
                and data["state"] in ("open", "closed")
                and data["analysis_authorized"] is False,
                "CAPTURE_UNAVAILABLE",
            )
            context = RequestedPR(**data["context"])
            context.validate()
            check(context.repository_private is False, "CAPTURE_UNAVAILABLE")
        return CaptureEvidence(
            row["guid"],
            row["body_sha"],
            row["body_bytes"],
            row["event"],
            row["projection"],
            row["first_seen"],
            row["last_seen"],
            row["hits"],
        )

    @safe
    def records(self):
        with self._transaction("read") as (db, _now):
            rows = db.execute(
                "SELECT * FROM captures ORDER BY first_seen,guid LIMIT ?",
                (self.limits.max_records + 1,),
            ).fetchall()
            check(len(rows) <= self.limits.max_records, "CAPTURE_UNAVAILABLE")
            result = tuple(self._evidence(row) for row in rows)
        return result


class PilotCaptureASGI(ProtectedHandle):
    """Raw ASGI headers preserve duplicates, unlike a WSGI/Django META mapping.

    Receive has a three-second absolute bound; the entire operation an eight-second
    budget. SQLite has <=2s lock/progress bounds. OS fsync remains cooperative;
    future server/storage deployment must enforce buffering and latency bounds.
    """

    def __init__(self, *, ledger=None, secret=None, enabled=False):
        check(type(enabled) is bool)
        if enabled:
            check(
                type(ledger) is SQLiteCaptureLedger
                and type(secret) is Secret
                and 32 <= len(secret._authorization_value()) <= 256
            )
        self.__ledger, self.__secret, self.__enabled = ledger, secret, enabled

    async def __call__(self, scope, receive, send):
        status, diagnostic = 503, "PILOT_DISABLED"
        if self.__enabled:
            status, diagnostic = 400, "INVALID_CAPTURE"
            try:
                check(
                    scope.get("type") == "http"
                    and scope.get("method") == "POST"
                    and scope.get("path") == "/pilot-capture"
                    and not scope.get("query_string"),
                    "INVALID_CAPTURE",
                )
                headers = self._headers(scope.get("headers"))
                length = headers.get("content-length", "")
                if not re.fullmatch(r"[0-9]{1,10}", length):
                    raise PilotError("INVALID_CAPTURE")
                if not 0 < int(length) <= self.__ledger.limits.max_body_bytes:
                    status = 413
                    raise PilotError("INVALID_CAPTURE")
                check(
                    headers.get("content-type")
                    in ("application/json", "application/json; charset=utf-8"),
                    "INVALID_CAPTURE",
                )
                check(
                    "transfer-encoding" not in headers and "content-encoding" not in headers,
                    "INVALID_CAPTURE",
                )
                end, read_end = time.monotonic() + 8, time.monotonic() + 3
                body = bytearray()
                for _ in range(1024):
                    remaining = read_end - time.monotonic()
                    check(remaining > 0, "PILOT_DEADLINE")
                    message = await asyncio.wait_for(receive(), remaining)
                    check(
                        type(message) is dict
                        and message.get("type") == "http.request"
                        and type(message.get("body", b"")) is bytes
                        and type(message.get("more_body", False)) is bool,
                        "INVALID_CAPTURE",
                    )
                    chunk = message.get("body", b"")
                    check(len(body) + len(chunk) <= int(length), "INVALID_CAPTURE")
                    body.extend(chunk)
                    if not message.get("more_body", False):
                        break
                else:
                    raise PilotError("INVALID_CAPTURE")
                check(len(body) == int(length), "INVALID_CAPTURE")
                result = self.__ledger.capture(
                    bytes(body),
                    secret=self.__secret,
                    signature=headers.get("x-hub-signature-256"),
                    event=headers.get("x-github-event"),
                    guid=headers.get("x-github-delivery"),
                    deadline=end,
                )
                status, diagnostic = (202 if result == "captured" else 200), result
            except PilotError as error:
                diagnostic = error.code
                status = {
                    "INVALID_SIGNATURE": 401,
                    "CAPTURE_CONFLICT": 409,
                    "CAPTURE_CAPACITY": 503,
                    "CAPTURE_UNAVAILABLE": 503,
                    "CAPTURE_MISSING": 503,
                    "CLOCK_ROLLBACK": 503,
                    "PILOT_DEADLINE": 503,
                    "PILOT_UNAVAILABLE": 503,
                }.get(diagnostic, status)
            except (TimeoutError, asyncio.TimeoutError):
                status, diagnostic = 503, "PILOT_DEADLINE"
            except Exception:
                status, diagnostic = 503, "CAPTURE_UNAVAILABLE"
        encoded = canonical(
            {
                "status": diagnostic,
                "analysis_authorized": False,
                "publication": "LIVE_PUBLICATION_DISABLED",
            }
        )
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(encoded)).encode()),
                    (b"cache-control", b"no-store"),
                    (b"x-content-type-options", b"nosniff"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": encoded})

    def _headers(self, pairs):
        check(type(pairs) in (list, tuple) and len(pairs) <= 32, "INVALID_CAPTURE")
        found, size = {}, 0
        for pair in pairs:
            check(
                type(pair) in (list, tuple)
                and len(pair) == 2
                and all(type(s) is bytes for s in pair),
                "INVALID_CAPTURE",
            )
            name, value = pair
            size += len(name) + len(value)
            check(
                size <= 8192
                and re.fullmatch(rb"[A-Za-z0-9-]+", name)
                and all(32 <= c <= 126 for c in value),
                "INVALID_CAPTURE",
            )
            name = name.decode("ascii").lower()
            check(name not in found, "INVALID_CAPTURE")
            found[name] = value.decode("ascii")
        return found
