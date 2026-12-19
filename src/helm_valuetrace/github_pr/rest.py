"""Production-oriented REST contract adapter; no default HTTP transport or write enablement."""

from __future__ import annotations

import hashlib
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime
from functools import wraps
from urllib.parse import quote

from helm_valuetrace.pr_reporting import MarkdownLimits, render_pr_report

from .artifact import decode_artifact
from .client import ArtifactEvidence, Comment, CommentPage, GitHubAPIError, RunEvidence
from .coordination import (
    AttemptBinding,
    CoordinationError,
    CoordinationKey,
    PublicationCoordination,
)
from .models import BotIdentity, PRContext
from .rest_http import RESTHTTP, next_page
from .rest_models import (
    AnalysisApproval,
    LeaseEvidence,
    PublishingCredentials,
    RESTPolicy,
    number,
    require,
    sha,
)


def safe(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        failed = False
        try:
            return function(*args, **kwargs)
        except GitHubAPIError:
            raise
        except CoordinationError:
            raise
        except Exception:
            failed = True
        if failed:
            args = kwargs = None
            raise GitHubAPIError("invalid_response")

    return wrapped


def mapping(value):
    require(type(value) is dict)
    return value


def stamp(value):
    require(
        type(value) is str
        and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z", value) is not None
    )
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def repository(value, *, expected_id=None):
    data = mapping(value)
    rid = number(data["id"])
    owner = mapping(data["owner"])["login"]
    name = data["name"]
    for text in (owner, name):
        require(
            type(text) is str
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", text)
            and ".." not in text
        )
    require(data["full_name"] == owner + "/" + name and (expected_id is None or rid == expected_id))
    return rid, owner, name


@safe
def validate_approval(approval, policy):
    """Shared independently trusted receipt checks; artifact claims cannot supply this receipt."""
    policy.validate()
    ctx = policy.context
    require(type(approval) is AnalysisApproval and type(approval.context) is PRContext)
    approval.context.validate()
    require(
        approval.context == ctx
        and number(approval.artifact_id) == policy.artifact_id
        and sha(approval.workflow_revision) == policy.workflow_revision
        and approval.isolation_profile == "bubblewrap-v1"
    )
    for value in (approval.archive_sha256, approval.report_sha256):
        require(type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value))
    for value in (approval.artifact_name, approval.job_name):
        require(type(value) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_. -]{0,127}", value))
    number(approval.job_id)
    sha(approval.trigger_sha)
    require(
        all(
            getattr(approval, name) is True
            for name in (
                "network_denied",
                "credential_separation",
                "read_only_mounts",
                "ephemeral_storage",
                "aggregate_cgroups",
                "seccomp",
                "host_isolation",
                "artifact_retention",
            )
        )
    )
    return approval


class GitHubRESTClient:
    """Inject authenticated transport, credential issuer binding, approval verifier and lease.

    Missing provenance/isolation/coordination evidence fails closed. SDK imports
    never create sockets or load tokens from environment variables.
    """

    def __init__(self, *, http: RESTHTTP, policy: RESTPolicy, approvals=None, coordinator=None):
        require(
            type(http) is RESTHTTP
            and type(policy) is RESTPolicy
            and type(http.credentials) is PublishingCredentials
        )
        policy.validate()
        http.credentials.validate(http.clock())
        require(
            http.credentials.binding.bot == policy.bot
            and policy.context.repository_id in http.credentials.binding.repository_ids
        )
        binding = http.credentials.binding.publication
        require(binding is None or binding == replace(policy, writes_enabled=False))
        self.http, self.policy = http, policy
        self.approvals, self.coordinator = approvals, coordinator
        self._state = ContextVar("valuetrace_rest_state", default=None)
        self._budget = ContextVar("valuetrace_rest_budget", default=None)

    @property
    def publication_enabled(self):
        return (
            self.policy.writes_enabled
            and self.approvals is not None
            and self.coordinator is not None
        )

    def _request(self, method, route, **kwargs):
        state = self._state.get()
        session = state.get("session") if state is not None else None
        if session is not None:
            session.guard(mutation=method in ("POST", "PATCH"))
        budget = self._budget.get()
        if budget is None:
            budget = self.http.new_budget()
            self._budget.set(budget)
        response = self.http.request(method, route, budget, **kwargs)
        if session is not None:
            session.guard()
        return response

    def _root(self):
        ctx = self.policy.context
        return f"/repos/{ctx.owner}/{ctx.repository}"

    def _context(self, ctx):
        require(type(ctx) is PRContext)
        ctx.validate()
        require(ctx == self.policy.context)

    @safe
    def _approved(self):
        require(self.approvals is not None)
        approval = self.approvals.verified_analysis(self.policy.context, self.policy.artifact_id)
        return validate_approval(approval, self.policy)

    @safe
    def authenticated_bot(self):
        binding = self.http.credentials.binding
        app, _ = self._request("GET", "/app", app=True)
        require(number(mapping(app)["id"]) == binding.app_id and app["slug"] == binding.app_slug)
        user, _ = self._request("GET", "/users/" + quote(binding.app_slug + "[bot]", safe=""))
        require(
            mapping(user)["type"] == "Bot"
            and number(user["id"]) == binding.bot.user_id
            and user["login"] == binding.app_slug + "[bot]"
        )
        return binding.bot

    @safe
    def can_write_comments(self, context):
        self._context(context)
        binding = self.http.credentials.binding
        installation, _ = self._request(
            "GET", f"/app/installations/{binding.installation_id}", app=True
        )
        require(
            number(mapping(installation)["id"]) == binding.installation_id
            and number(installation["app_id"]) == binding.app_id
            and installation["suspended_at"] is None
        )
        grant = mapping(installation["permissions"])
        issued = dict(binding.permissions)
        needed = {"contents": "read", "actions": "read", "pull_requests": "write"}
        if any(
            issued.get(key) not in ((level, "write") if level == "read" else (level,))
            or grant.get(key) not in ((level, "write") if level == "read" else (level,))
            for key, level in needed.items()
        ):
            return False
        route = "/installation/repositories"
        page, found, seen = 1, False, set()
        for _ in range(self.http.limits.max_pages):
            result, values = self._request("GET", route, page=page)
            require(
                type(mapping(result)["repositories"]) is list and len(result["repositories"]) <= 100
            )
            for item in result["repositories"]:
                rid, owner, name = repository(item)
                require(rid not in seen)
                seen.add(rid)
                if rid == context.repository_id:
                    require((owner, name) == (context.owner, context.repository))
                    found = True
            following = next_page(values, route, page, 100)
            if following is None:
                return found
            page = following
        raise GitHubAPIError("budget")

    @safe
    def current_pull_request(self, context):
        self._context(context)
        repo, _ = self._request("GET", self._root())
        require(
            repository(repo, expected_id=context.repository_id)[1:]
            == (context.owner, context.repository)
        )
        pull, _ = self._request("GET", self._root() + f"/pulls/{context.pull_request}")
        require(number(mapping(pull)["number"]) == context.pull_request and pull["state"] == "open")
        base, head = mapping(pull["base"]), mapping(pull["head"])
        require(
            repository(base["repo"], expected_id=context.repository_id)[1:]
            == (context.owner, context.repository)
        )
        head_repo = repository(head["repo"], expected_id=context.head_repository_id)
        base_sha, head_sha = sha(base["sha"]), sha(head["sha"])
        # Commit identity/type is checked at immutable full Git-object endpoints.
        for owner, name, commit in (
            (context.owner, context.repository, base_sha),
            (head_repo[1], head_repo[2], head_sha),
        ):
            result, _ = self._request("GET", f"/repos/{owner}/{name}/git/commits/{commit}")
            require(sha(mapping(result)["sha"]) == commit)
        return replace(context, base_sha=base_sha, head_sha=head_sha)

    @safe
    def verified_run(self, context):
        self._context(context)
        approval = self._approved()
        workflow, _ = self._request(
            "GET", self._root() + f"/actions/workflows/{context.workflow_id}"
        )
        require(
            number(mapping(workflow)["id"]) == context.workflow_id
            and workflow["path"] == self.policy.workflow_path
            and workflow["state"] == "active"
        )
        run, _ = self._request("GET", self._root() + f"/actions/runs/{context.run_id}")
        require(
            number(mapping(run)["id"]) == context.run_id
            and number(run["workflow_id"]) == context.workflow_id
            and number(run["run_attempt"]) == context.run_attempt
            and repository(run["repository"], expected_id=context.repository_id)[1:]
            == (context.owner, context.repository)
            and repository(run["head_repository"], expected_id=context.head_repository_id)
            and run["event"] == "pull_request"
            and run["status"] == "completed"
            and run["conclusion"] in ("success", "failure")
            and sha(run["head_sha"]) == approval.trigger_sha
        )
        association = run.get("pull_requests")
        require(type(association) is list and len(association) <= 100)
        if association:
            require(
                any(
                    type(p) is dict
                    and type(p.get("number")) is int
                    and p["number"] == context.pull_request
                    for p in association
                )
            )
            require(
                all(
                    type(p) is dict
                    and type(p.get("number")) is int
                    and p["number"] == context.pull_request
                    for p in association
                )
            )
        # Empty fork associations need the independent approval; never infer a PR from head_sha.
        route = self._root() + f"/actions/runs/{context.run_id}/attempts/{context.run_attempt}/jobs"
        page, matched, seen = 1, False, set()
        for _ in range(self.http.limits.max_pages):
            jobs, values = self._request("GET", route, page=page)
            require(type(mapping(jobs)["jobs"]) is list and len(jobs["jobs"]) <= 100)
            for job in jobs["jobs"]:
                jid = number(mapping(job)["id"])
                require(jid not in seen)
                seen.add(jid)
                if jid == approval.job_id:
                    require(
                        number(job["run_id"]) == context.run_id
                        and job["name"] == approval.job_name
                        and job["status"] == "completed"
                        and job["conclusion"] in ("success", "failure")
                        and sha(job["head_sha"]) == approval.trigger_sha
                    )
                    if "run_attempt" in job:
                        require(number(job["run_attempt"]) == context.run_attempt)
                    matched = True
            following = next_page(values, route, page, 100)
            if following is None:
                require(matched)
                if self._state.get() is not None:
                    self._state.get()["run_verified"] = True
                return RunEvidence(context, True, True, True, True, approval.isolation_profile)
            page = following
        raise GitHubAPIError("budget")

    @safe
    def verified_artifact(self, artifact_id):
        require(number(artifact_id) == self.policy.artifact_id)
        approval = self._approved()
        data, _ = self._request("GET", self._root() + f"/actions/artifacts/{artifact_id}")
        ctx = self.policy.context
        require(
            number(mapping(data)["id"]) == artifact_id
            and data["name"] == approval.artifact_name
            and data["expired"] is False
            and type(data["size_in_bytes"]) is int
            and 0 < data["size_in_bytes"] <= 2 * 1024**2
            and data["digest"] == "sha256:" + approval.archive_sha256
            and stamp(data["expires_at"]) > self.http.clock()
        )
        run = mapping(data["workflow_run"])
        require(
            number(run["id"]) == ctx.run_id
            and number(run["repository_id"]) == ctx.repository_id
            and number(run["head_repository_id"]) == ctx.head_repository_id
            and sha(run["head_sha"]) == approval.trigger_sha
        )
        created = stamp(data["created_at"])
        require(created <= self.http.clock() + 60)
        if self._state.get() is not None:
            self._state.get()["artifact_verified"] = True
        # archive digest is verified above; this is the independently verified JSON member digest.
        return ArtifactEvidence(
            ctx.repository_id,
            ctx.run_id,
            ctx.run_attempt,
            artifact_id,
            approval.report_sha256,
            created,
        )

    @contextmanager
    def lease(self, context, *, artifact=None, body=None, markdown_limits=MarkdownLimits()):
        self._context(context)
        if not self.publication_enabled:
            raise GitHubAPIError("permission")
        budget = self._budget.set(self.http.new_budget())
        state = self._state.set({"context": context})
        try:
            if isinstance(self.coordinator, PublicationCoordination):
                # Independent approval and credential binding precede privileged acquisition.
                self.http.credentials.validate(self.http.clock())
                approval = self._approved()
                decoded, document, profile, _ = decode_artifact(artifact)
                rendered = render_pr_report(document, limits=markdown_limits)
                require(
                    decoded == context
                    and profile == approval.isolation_profile
                    and rendered.comparison_complete
                    and rendered.markdown == body
                    and hashlib.sha256(artifact.encode()).hexdigest() == approval.report_sha256
                )
                credentials = self.http.credentials.binding
                require(
                    credentials.publication is not None
                    and credentials.publication == replace(self.policy, writes_enabled=False)
                )
                binding = AttemptBinding(
                    CoordinationKey(context.repository_id, context.pull_request),
                    credentials.installation_id,
                    credentials.app_id,
                    credentials.bot.user_id,
                    context.base_sha,
                    context.head_sha,
                    context.workflow_id,
                    approval.workflow_revision,
                    context.run_id,
                    context.run_attempt,
                    self.policy.artifact_id,
                    approval.report_sha256,
                    approval.archive_sha256,
                    hashlib.sha256(body.encode()).hexdigest(),
                    self.coordinator.publisher_id,
                )
                with self.coordinator.publication(binding) as session:
                    self._state.get()["session"] = session
                    yield session
                return
            with self.coordinator.acquire(context, self.http.limits.operation_seconds) as proof:
                require(
                    type(proof) is LeaseEvidence
                    and type(proof.repository_id) is int
                    and type(proof.pull_request) is int
                    and (proof.repository_id, proof.pull_request)
                    == (context.repository_id, context.pull_request)
                    and proof.scope == "distributed"
                    and number(proof.expires_at) > self.http.clock()
                    and self.coordinator.still_owned(proof) is True
                )
                self._state.get()["lease"] = proof
                yield
        finally:
            self._state.reset(state)
            self._budget.reset(budget)

    @safe
    def authorize_publication(self, artifact, body, markdown_limits=MarkdownLimits()):
        state = self._state.get()
        require(
            state is not None
            and state.get("run_verified") is True
            and state.get("artifact_verified") is True
        )
        approval = self._approved()
        context, document, profile, _ = decode_artifact(artifact)
        require(
            context == self.policy.context
            and profile == approval.isolation_profile
            and hashlib.sha256(artifact.encode("utf-8")).hexdigest() == approval.report_sha256
        )
        rendered = render_pr_report(document, limits=markdown_limits)
        require(
            rendered.comparison_complete
            and type(body) is str
            and rendered.markdown == body
            and rendered.byte_count <= 65536
        )
        state["body_sha"] = hashlib.sha256(body.encode("utf-8")).hexdigest()
        state["approval"] = approval

    @safe
    def _write_guard(self, body):
        state = self._state.get()
        require(
            self.publication_enabled
            and state is not None
            and type(body) is str
            and len(body) <= 65536
            and len(body.encode("utf-8")) <= 65536
            and state.get("body_sha") == hashlib.sha256(body.encode("utf-8")).hexdigest()
        )
        session = state.get("session")
        if session is not None:
            binding = self.http.credentials.binding
            require(
                binding.installation_id == session.binding.installation_id
                and binding.app_id == session.binding.app_id
                and binding.bot.user_id == session.binding.bot_user_id
                and binding.publication == replace(self.policy, writes_enabled=False)
            )
        self._lease_guard(prepared=True)
        require(state["approval"] == self._approved())
        ctx = self.policy.context
        require(
            self.authenticated_bot() == self.policy.bot
            and self.can_write_comments(ctx) is True
            and self.current_pull_request(ctx) == ctx
        )
        self.verified_run(ctx)  # Reruns and job changes are rechecked before each mutation.
        self.verified_artifact(self.policy.artifact_id)
        # Keep current PR verification last; external GitHub writes remain unfenced.
        require(self.current_pull_request(ctx) == ctx)
        self._lease_guard(prepared=True)

    def _lease_guard(self, *, mutation=False, prepared=False):
        state = self._state.get()
        require(state is not None)
        session = state.get("session")
        if session is not None:
            session.guard(mutation=mutation, prepared=prepared)
        else:
            require(
                number(state["lease"].expires_at) > self.http.clock()
                and self.coordinator.still_owned(state["lease"]) is True
            )

    @safe
    def _comment(self, value):
        data = mapping(value)
        user = mapping(data["user"])
        require(
            user["type"] in ("Bot", "User")
            and type(data["body"]) is str
            and len(data["body"]) <= 65536
            and len(data["body"].encode("utf-8")) <= 65536
        )
        app = data.get("performed_via_github_app")
        aid = number(mapping(app)["id"]) if app is not None else 0
        ctx = self.policy.context
        require(
            data["issue_url"]
            == "https://api.github.com" + self._root() + f"/issues/{ctx.pull_request}"
        )
        return Comment(
            number(data["id"]),
            ctx.repository_id,
            ctx.pull_request,
            BotIdentity(number(user["id"]), aid, user["type"]),
            data["body"],
        )

    @safe
    def list_comments(self, context, page, per_page):
        self._context(context)
        route = self._root() + f"/issues/{context.pull_request}/comments"
        data, values = self._request("GET", route, page=page, per_page=per_page)
        require(type(data) is list and len(data) <= per_page)
        return CommentPage(
            tuple(self._comment(c) for c in data), next_page(values, route, page, per_page)
        )

    @safe
    def get_comment(self, comment_id):
        data, _ = self._request("GET", self._root() + f"/issues/comments/{number(comment_id)}")
        comment = self._comment(data)
        require(comment.id == comment_id)
        return comment

    @safe
    def create_comment(self, context, body):
        self._context(context)
        self._write_guard(body)
        self._mutation_intent("create")
        data, _ = self._request(
            "POST", self._root() + f"/issues/{context.pull_request}/comments", body={"body": body}
        )
        return self._comment(data)

    @safe
    def update_comment(self, comment_id, body):
        comment = self.get_comment(comment_id)
        require(
            comment.author == self.policy.bot
            and comment.body.startswith("<!-- helm-valuetrace:pr-report:v1 -->\n")
        )
        self._write_guard(body)
        self._mutation_intent("update", comment_id)
        data, _ = self._request(
            "PATCH", self._root() + f"/issues/comments/{number(comment_id)}", body={"body": body}
        )
        changed = self._comment(data)
        require(changed.id == comment_id)
        return changed

    def _mutation_intent(self, operation, comment_id=None):
        session = self._state.get().get("session")
        if session is not None:
            session.mutation_started(operation, comment_id)
