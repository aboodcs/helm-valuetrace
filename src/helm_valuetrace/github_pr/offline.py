"""Explicit in-memory simulator, not a live GitHub authorization implementation."""

from __future__ import annotations

import hashlib
import threading
from contextlib import contextmanager
from dataclasses import replace

from .client import ArtifactEvidence, Comment, CommentPage, GitHubAPIError, RunEvidence


class OfflineGitHubClient:
    def __init__(self, *, context, bot, now=1_800_000_000, write_permission=True):
        self.context = context
        self.bot = bot
        self.now = now
        self.write_permission = write_permission
        self.run = RunEvidence(context, True, True, True, True, "offline-fixture-v1")
        self.artifacts = {}
        self.comments = {}
        self.calls = []
        self.faults = {}
        self._lock = threading.RLock()

    def register_artifact(self, artifact, artifact_id=1):
        self.artifacts[artifact_id] = ArtifactEvidence(
            self.context.repository_id,
            self.context.run_id,
            self.context.run_attempt,
            artifact_id,
            hashlib.sha256(artifact.encode("utf-8")).hexdigest(),
            self.now,
        )
        return artifact_id

    def _call(self, name):
        self.calls.append(name)
        queued = self.faults.get(name, [])
        if queued:
            value = queued.pop(0)
            if value is not None:
                raise value

    def authenticated_bot(self):
        self._call("authenticated_bot")
        return self.bot

    def can_write_comments(self, context):
        self._call("permissions")
        return self.write_permission

    def current_pull_request(self, context):
        self._call("pull_request")
        return self.context

    def verified_run(self, context):
        self._call("run")
        return self.run

    def verified_artifact(self, artifact_id):
        self._call("artifact")
        if artifact_id not in self.artifacts:
            raise GitHubAPIError("not_found")
        return self.artifacts[artifact_id]

    @contextmanager
    def lease(self, context):
        self._call("lease")
        with self._lock:
            yield

    def list_comments(self, context, page, per_page):
        self._call("list_comments")
        selected = sorted(
            (
                c
                for c in self.comments.values()
                if c.repository_id == context.repository_id
                and c.pull_request == context.pull_request
            ),
            key=lambda c: c.id,
        )
        start = (page - 1) * per_page
        return CommentPage(
            tuple(selected[start : start + per_page]),
            page + 1 if start + per_page < len(selected) else None,
        )

    def get_comment(self, comment_id):
        self._call("get_comment")
        if comment_id not in self.comments:
            raise GitHubAPIError("not_found")
        return self.comments[comment_id]

    def create_comment(self, context, body):
        self._call("create_comment")
        comment = Comment(
            max(self.comments, default=0) + 1,
            context.repository_id,
            context.pull_request,
            self.bot,
            body,
        )
        self.comments[comment.id] = comment
        # Models an ambiguous timeout AFTER the server accepted a create.
        self._call("after_create")
        return comment

    def update_comment(self, comment_id, body):
        self._call("update_comment")
        if comment_id not in self.comments:
            raise GitHubAPIError("not_found")
        comment = replace(self.comments[comment_id], body=body)
        self.comments[comment_id] = comment
        return comment
