"""Persistent mocked GitHub transport. No sockets; synthetic auth only."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import sqlite3
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

from helm_valuetrace.github_pr import publish_report
from helm_valuetrace.github_pr.coordination import (
    CoordinationLimits,
    PublicationCoordination,
    SQLiteCoordinationBackend,
)
from helm_valuetrace.github_pr.rest_models import RESTLimits
from tests.rest_fixtures import INSTALL_TOKEN, Clock, MockGitHub, build_client, reply
from tests.test_github_pr import BOT


class PersistentMockGitHub(MockGitHub):
    """Offline server state separate from coordinator state, shared across processes."""

    def __init__(self, path, context, clock, *, fault=None, hook=None):
        super().__init__(context, clock)
        self.path, self.fault, self.hook = str(path), fault, hook
        with sqlite3.connect(self.path, timeout=5) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS comments "
                "(id INTEGER PRIMARY KEY, rid INTEGER, pr INTEGER, document TEXT)"
            )
            db.execute("CREATE TABLE IF NOT EXISTS calls (method TEXT, rid INTEGER, pr INTEGER)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS current_pr "
                "(rid INTEGER, pr INTEGER, base TEXT, head TEXT, PRIMARY KEY(rid,pr))"
            )
            db.execute(
                "INSERT OR IGNORE INTO current_pr VALUES (?,?,?,?)",
                (context.repository_id, context.pull_request, context.base_sha, context.head_sha),
            )

    def set_context(self, context):
        with sqlite3.connect(self.path) as db:
            db.execute(
                "UPDATE current_pr SET base=?,head=? WHERE rid=? AND pr=?",
                (context.base_sha, context.head_sha, context.repository_id, context.pull_request),
            )

    def documents_now(self):
        with sqlite3.connect(self.path) as db:
            return [
                json.loads(r[0]) for r in db.execute("SELECT document FROM comments ORDER BY id")
            ]

    def mutations(self):
        with sqlite3.connect(self.path) as db:
            return db.execute(
                "SELECT COUNT(*) FROM calls WHERE method IN ('POST','PATCH')"
            ).fetchone()[0]

    def send(self, request):
        route = urlsplit(request.url).path
        ctx = self.context
        is_comments = route.endswith("/comments") or "/issues/comments/" in route
        if not is_comments:
            if route.endswith(f"/pulls/{ctx.pull_request}"):
                with sqlite3.connect(self.path) as db:
                    base, head = db.execute(
                        "SELECT base,head FROM current_pr WHERE rid=? AND pr=?",
                        (ctx.repository_id, ctx.pull_request),
                    ).fetchone()
                self.documents[route]["base"]["sha"] = base
                self.documents[route]["head"]["sha"] = head
            return super().send(request)
        assert dict(request.headers)["Authorization"] == "Bearer " + INSTALL_TOKEN
        self.calls.append(request)
        if self.hook is not None:
            self.hook(request)
        if self.fault == "timeout_before" and request.method != "GET":
            raise TimeoutError("SYNTHETIC_TIMEOUT_SECRET")
        with sqlite3.connect(self.path, timeout=5) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO calls VALUES (?,?,?)",
                (request.method, ctx.repository_id, ctx.pull_request),
            )
            if request.method == "GET":
                if route.endswith("/comments"):
                    query = parse_qs(urlsplit(request.url).query)
                    page, size = int(query["page"][0]), int(query["per_page"][0])
                    rows = db.execute(
                        "SELECT document FROM comments WHERE rid=? AND pr=? "
                        "ORDER BY id LIMIT ? OFFSET ?",
                        (ctx.repository_id, ctx.pull_request, size, (page - 1) * size),
                    ).fetchall()
                    return reply([json.loads(r[0]) for r in rows])
                row = db.execute(
                    "SELECT document FROM comments WHERE id=?", (int(route.rsplit("/", 1)[1]),)
                ).fetchone()
                return reply(json.loads(row[0])) if row else reply({}, 404)
            body = json.loads(request.body)["body"]
            if request.method == "POST":
                cid = db.execute("SELECT COALESCE(MAX(id),0)+1 FROM comments").fetchone()[0]
                document = self.comment(cid, body)
                db.execute(
                    "INSERT INTO comments VALUES (?,?,?,?)",
                    (cid, ctx.repository_id, ctx.pull_request, json.dumps(document)),
                )
            else:
                cid = int(route.rsplit("/", 1)[1])
                row = db.execute("SELECT document FROM comments WHERE id=?", (cid,)).fetchone()
                if row is None:
                    return reply({}, 404)
                document = json.loads(row[0])
                document["body"] = body
                db.execute("UPDATE comments SET document=? WHERE id=?", (json.dumps(document), cid))
        if self.fault == "crash_after":
            os._exit(86)
        if self.fault == "timeout_after":
            self.fault = None
            raise TimeoutError("SYNTHETIC_TIMEOUT_SECRET")
        return reply(copy.deepcopy(document), 201 if request.method == "POST" else 200)


def persistent_client(
    db_path,
    api_path,
    context,
    artifact,
    *,
    fault=None,
    limits=None,
    hook=None,
    approved_analysis=None,
):
    # Bounded headroom for a ten-process fsync/transaction contention burst.
    backend = SQLiteCoordinationBackend(
        db_path, limits or CoordinationLimits(acquisition_seconds=20, backend_seconds=5)
    )
    coordinator = PublicationCoordination(backend, publisher_id="trusted-publisher-service")
    clock = Clock()
    api = PersistentMockGitHub(api_path, context, clock, fault=fault, hook=hook)
    client, _, approval, _, _ = build_client(
        context,
        artifact,
        transport=api,
        clock=clock,
        coordinator=coordinator,
        limits=RESTLimits(max_requests=200),
    )
    credentials = client.http.credentials
    if approved_analysis is not None:
        approval.approval = approved_analysis
        api.documents[api.root + "/actions/artifacts/51"]["digest"] = (
            "sha256:" + approved_analysis.archive_sha256
        )
    client.http.credentials = replace(
        credentials,
        binding=replace(
            credentials.binding, publication=replace(client.policy, writes_enabled=False)
        ),
    )
    return client, api, backend, approval, clock


def publish_persistent(client, artifact, clock):
    return publish_report(
        artifact,
        expected_context=client.policy.context,
        bot=BOT,
        artifact_id=51,
        client=client,
        enabled=True,
        now=clock.wall(),
    )


def publisher_process(
    db_path,
    api_path,
    context,
    artifact,
    barrier,
    outcomes,
    fault=None,
    approved_analysis=None,
):
    client, _, _, _, clock = persistent_client(
        db_path, api_path, context, artifact, fault=fault, approved_analysis=approved_analysis
    )
    if barrier is not None:
        barrier.wait(20)
    result = publish_persistent(client, artifact, clock)
    outcomes.put((result.status, result.diagnostic, result.comment_id))


def expire_leases(path):
    """Deterministic storage-side expiry injection, never a production API."""
    with sqlite3.connect(path) as db:
        db.execute("UPDATE leases SET expires=0")


def attempt_rows(path):
    with sqlite3.connect(path) as db:
        return db.execute(
            "SELECT attempt_id,state,generation FROM attempts ORDER BY attempt_id"
        ).fetchall()


def body_digest(body):
    return hashlib.sha256(body.encode()).hexdigest()
