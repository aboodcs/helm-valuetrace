"""Synthetic GitHub REST responses and independently mocked trusted services, no sockets."""

from __future__ import annotations

import copy
import hashlib
import json
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

from helm_valuetrace.github_pr.rest import GitHubRESTClient
from helm_valuetrace.github_pr.rest_http import RESTHTTP
from helm_valuetrace.github_pr.rest_models import (
    AnalysisApproval,
    CredentialBinding,
    HTTPResponse,
    LeaseEvidence,
    PublishingCredentials,
    RESTLimits,
    RESTPolicy,
)
from tests.test_github_pr import BOT, TOKEN

INSTALL_TOKEN = "SYNTHETIC_INSTALLATION_TOKEN_d1ef"
APP_JWT = "SYNTHETIC_APP_JWT_b8a0"


def timestamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")


def reply(value, status=200, headers=()):
    return HTTPResponse(status, headers, json.dumps(value).encode())


def repo_data(rid=1, owner="approved-owner", name="app"):
    return {"id": rid, "owner": {"login": owner}, "name": name, "full_name": owner + "/" + name}


class Clock:
    now = 1_800_000_000
    elapsed = 0.0

    def wall(self):
        return self.now + self.elapsed

    def monotonic(self):
        return self.elapsed

    def sleep(self, amount):
        self.elapsed += amount


class ApprovalService:
    def __init__(self, context, artifact):
        self.approval = AnalysisApproval(
            context,
            51,
            "valuetrace-report",
            "a" * 64,
            hashlib.sha256(artifact.encode()).hexdigest(),
            61,
            "isolated-analysis",
            context.head_sha,
            "c" * 40,
            "bubblewrap-v1",
            True,
            True,
            True,
            True,
            True,
            True,
            True,
            True,
        )

    def verified_analysis(self, context, artifact_id):
        return self.approval


class Coordinator:
    """Models a verified distributed lease contract with a shared local test lock.

    This is NOT evidence of actual cross-process coordination.
    """

    def __init__(self, clock):
        self.clock = clock
        self.lock = threading.RLock()
        self.owned = True
        self.scope = "distributed"

    @contextmanager
    def acquire(self, context, timeout):
        with self.lock:
            yield LeaseEvidence(
                context.repository_id, context.pull_request, self.scope, int(self.clock.wall()) + 60
            )

    def still_owned(self, evidence):
        return self.owned


class MockGitHub:
    def __init__(self, context, clock):
        self.context, self.clock = context, clock
        self.calls, self.comments, self.faults, self.overrides = [], {}, {}, {}
        self.after_create = None
        self.expected_app_jwt = APP_JWT
        self.expected_token = INSTALL_TOKEN
        self.root = f"/repos/{context.owner}/{context.repository}"
        base = repo_data(context.repository_id, context.owner, context.repository)
        head = (
            base
            if context.repository_id == context.head_repository_id
            else repo_data(context.head_repository_id, "fork-owner", "fork-app")
        )
        self.documents = {
            "/app": {"id": BOT.app_id, "slug": "valuetrace"},
            "/users/valuetrace%5Bbot%5D": {
                "id": BOT.user_id,
                "login": "valuetrace[bot]",
                "type": "Bot",
            },
            "/app/installations/41": {
                "id": 41,
                "app_id": BOT.app_id,
                "suspended_at": None,
                "permissions": {"contents": "read", "actions": "read", "pull_requests": "write"},
            },
            "/installation/repositories": {"repositories": [base], "total_count": 1},
            self.root: base,
            self.root + f"/pulls/{context.pull_request}": {
                "number": context.pull_request,
                "state": "open",
                "base": {"sha": context.base_sha, "repo": base},
                "head": {"sha": context.head_sha, "repo": head},
            },
            self.root + f"/actions/workflows/{context.workflow_id}": {
                "id": context.workflow_id,
                "path": ".github/workflows/analysis.yml",
                "state": "active",
            },
            self.root + f"/actions/runs/{context.run_id}": {
                "id": context.run_id,
                "workflow_id": context.workflow_id,
                "run_attempt": context.run_attempt,
                "repository": base,
                "head_repository": head,
                "head_sha": context.head_sha,
                "event": "pull_request",
                "status": "completed",
                "conclusion": "success",
                "pull_requests": [{"number": context.pull_request}],
            },
            self.root + f"/actions/runs/{context.run_id}/attempts/{context.run_attempt}/jobs": {
                "total_count": 1,
                "jobs": [
                    {
                        "id": 61,
                        "run_id": context.run_id,
                        "run_attempt": context.run_attempt,
                        "name": "isolated-analysis",
                        "status": "completed",
                        "conclusion": "success",
                        "head_sha": context.head_sha,
                    }
                ],
            },
            self.root + "/actions/artifacts/51": {
                "id": 51,
                "name": "valuetrace-report",
                "expired": False,
                "size_in_bytes": 4096,
                "digest": "sha256:" + "a" * 64,
                "created_at": timestamp(clock.now),
                "expires_at": timestamp(clock.now + 86400),
                "workflow_run": {
                    "id": context.run_id,
                    "repository_id": context.repository_id,
                    "head_repository_id": context.head_repository_id,
                    "head_sha": context.head_sha,
                },
            },
        }

    def comment(self, cid, body, *, user_id=BOT.user_id, app_id=BOT.app_id, kind="Bot"):
        return {
            "id": cid,
            "body": body,
            "user": {"id": user_id, "type": kind},
            "performed_via_github_app": {"id": app_id} if app_id else None,
            "issue_url": "https://api.github.com"
            + self.root
            + f"/issues/{self.context.pull_request}",
        }

    def send(self, request):
        self.calls.append(request)
        parsed = urlsplit(request.url)
        assert parsed.netloc == "api.github.com" and not request.follow_redirects
        route = parsed.path
        expected = (
            self.expected_app_jwt
            if route in ("/app", "/app/installations/41")
            else self.expected_token
        )
        assert dict(request.headers)["Authorization"] == "Bearer " + expected
        faults = self.faults.get((request.method, route), [])
        if faults:
            result = faults.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        override = self.overrides.get((request.method, route))
        if override is not None:
            return override(request) if callable(override) else override
        if request.method == "GET":
            if route.endswith("/comments"):
                query = parse_qs(parsed.query)
                page, per_page = int(query["page"][0]), int(query["per_page"][0])
                selected = sorted(self.comments.values(), key=lambda c: c["id"])
                start = (page - 1) * per_page
                headers = (
                    ()
                    if start + per_page >= len(selected)
                    else (
                        (
                            "Link",
                            f"<https://api.github.com{route}?per_page={per_page}&page={page + 1}>; "
                            'rel="next"',
                        ),
                    )
                )
                return reply(selected[start : start + per_page], headers=headers)
            if "/issues/comments/" in route:
                comment = self.comments.get(int(route.rsplit("/", 1)[1]))
                return reply(comment, 200) if comment else reply({"message": TOKEN}, 404)
            if "/git/commits/" in route:
                return reply({"sha": route.rsplit("/", 1)[1]})
            return reply(copy.deepcopy(self.documents[route]))
        body = json.loads(request.body)["body"]
        if request.method == "POST":
            cid = max(self.comments, default=0) + 1
            self.comments[cid] = self.comment(cid, body)
            if self.after_create is not None:
                error, self.after_create = self.after_create, None
                raise error
            return reply(self.comments[cid], 201)
        cid = int(route.rsplit("/", 1)[1])
        if cid not in self.comments:
            return reply({"message": TOKEN}, 404)
        self.comments[cid]["body"] = body
        return reply(self.comments[cid])


def build_client(
    context,
    artifact,
    *,
    transport=None,
    clock=None,
    approvals=None,
    coordinator=None,
    enabled=True,
    limits=RESTLimits(),
):
    clock = clock or Clock()
    api = transport or MockGitHub(context, clock)
    binding = CredentialBinding(
        41,
        BOT.app_id,
        "valuetrace",
        BOT,
        (context.repository_id,),
        (("contents", "read"), ("actions", "read"), ("pull_requests", "write")),
        clock.now + 3600,
        hashlib.sha256(INSTALL_TOKEN.encode()).hexdigest(),
    )
    credentials = PublishingCredentials(INSTALL_TOKEN, APP_JWT, binding)
    provider = approvals or ApprovalService(context, artifact)
    coord = coordinator or Coordinator(clock)
    client = GitHubRESTClient(
        http=RESTHTTP(
            api, credentials, limits, clock=clock.wall, monotonic=clock.monotonic, sleep=clock.sleep
        ),
        policy=RESTPolicy(
            context, BOT, 51, ".github/workflows/analysis.yml", "c" * 40, writes_enabled=enabled
        ),
        approvals=provider,
        coordinator=coord,
    )
    return client, api, provider, coord, clock
