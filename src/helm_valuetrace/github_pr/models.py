"""Narrow PR context and safe outcomes; none of these claims authorize publication."""

from __future__ import annotations

import re
from dataclasses import dataclass, field


class IntegrationError(ValueError):
    """Only fixed messages cross either integration boundary."""


@dataclass(frozen=True)
class PRContext:
    repository_id: int
    owner: str
    repository: str
    pull_request: int
    base_sha: str
    head_sha: str
    head_repository_id: int
    workflow_id: int
    run_id: int
    run_attempt: int
    event: str = "pull_request"

    def validate(self):
        numbers = (
            self.repository_id,
            self.pull_request,
            self.head_repository_id,
            self.workflow_id,
            self.run_id,
            self.run_attempt,
        )
        if any(type(n) is not int or not 0 < n < 2**63 for n in numbers):
            raise IntegrationError("INVALID_CONTEXT")
        for value in (self.owner, self.repository):
            if type(value) is not str or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", value
            ):
                raise IntegrationError("INVALID_CONTEXT")
            if ".." in value:
                raise IntegrationError("INVALID_CONTEXT")
        if self.event != "pull_request" or any(
            type(sha) is not str or not re.fullmatch(r"[0-9a-f]{40}", sha)
            for sha in (self.base_sha, self.head_sha)
        ):
            raise IntegrationError("INVALID_CONTEXT")


@dataclass(frozen=True)
class BotIdentity:
    user_id: int
    app_id: int
    kind: str = "Bot"

    def validate(self):
        if self.kind != "Bot" or any(
            type(n) is not int or not 0 < n < 2**63 for n in (self.user_id, self.app_id)
        ):
            raise IntegrationError("INVALID_BOT")


@dataclass(frozen=True)
class AnalysisBundle:
    artifact: str = field(repr=False)
    markdown: str = field(repr=False)
    status: str
    native_exit_code: int


@dataclass(frozen=True)
class PublicationResult:
    status: str
    comment_id: int | None = None
    diagnostic: str | None = None
    retry_after_seconds: int | None = None


@dataclass(frozen=True)
class PublisherLimits:
    max_artifact_bytes: int = 512 * 1024
    max_pages: int = 10
    page_size: int = 100
    max_age_seconds: int = 3600
    clock_skew_seconds: int = 60
    max_comment_bytes: int = 24 * 1024

    def validate(self):
        for name, high in (
            ("max_artifact_bytes", 8 * 1024**2),
            ("max_pages", 100),
            ("page_size", 100),
            ("max_age_seconds", 86400),
            ("clock_skew_seconds", 300),
            ("max_comment_bytes", 65536),
        ):
            value = getattr(self, name)
            if type(value) is not int or not 0 < value <= high:
                raise IntegrationError("INVALID_PUBLISHER_LIMITS")
