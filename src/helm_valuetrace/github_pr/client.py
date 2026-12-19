"""Replaceable metadata/comment protocol and safe REST/offline result models."""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Protocol

from .models import BotIdentity, PRContext

API_ERROR_KINDS = frozenset(
    (
        "permission",
        "not_found",
        "rate_limit",
        "temporary",
        "timeout",
        "unauthorized",
        "conflict",
        "validation",
        "invalid_response",
        "budget",
    )
)


class GitHubAPIError(Exception):
    def __init__(self, kind: str, retry_after: int | None = None):
        # Callers must not pass tokens, URLs, response bodies or native exceptions.
        self.kind = kind if type(kind) is str and kind in API_ERROR_KINDS else "temporary"
        self.retry_after = (
            retry_after if type(retry_after) is int and 0 <= retry_after <= 3600 else None
        )
        super().__init__(self.kind)


@dataclass(frozen=True)
class RunEvidence:
    context: PRContext
    completed: bool
    latest_attempt: bool
    approved_workflow: bool
    isolation_verified: bool
    isolation_profile: str


@dataclass(frozen=True)
class ArtifactEvidence:
    repository_id: int
    run_id: int
    run_attempt: int
    artifact_id: int
    sha256: str
    created_at: int
    expired: bool = False


@dataclass(frozen=True)
class Comment:
    id: int
    repository_id: int
    pull_request: int
    author: BotIdentity
    body: str = field(repr=False)


@dataclass(frozen=True)
class CommentPage:
    comments: tuple[Comment, ...]
    next_page: int | None


class GitHubClient(Protocol):
    """Future authenticated implementation must independently verify all evidence.

    RunEvidence must bind the approved analysis job and exact analyzed PR commits;
    workflow_run.head_sha alone is not sufficient for merge-ref/fork workflows.
    lease() must serialize publishers for this repository/PR, including reruns.
    """

    def authenticated_bot(self) -> BotIdentity: ...
    def can_write_comments(self, context: PRContext) -> bool: ...
    def current_pull_request(self, context: PRContext) -> PRContext: ...
    def verified_run(self, context: PRContext) -> RunEvidence: ...
    def verified_artifact(self, artifact_id: int) -> ArtifactEvidence: ...
    def lease(self, context: PRContext) -> AbstractContextManager[None]: ...
    def list_comments(self, context: PRContext, page: int, per_page: int) -> CommentPage: ...
    def get_comment(self, comment_id: int) -> Comment: ...
    def create_comment(self, context: PRContext, body: str) -> Comment: ...
    def update_comment(self, comment_id: int, body: str) -> Comment: ...
