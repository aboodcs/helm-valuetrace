"""Fail-closed publication algorithm with explicit, independently verified REST gates."""

from __future__ import annotations

import hashlib
import math
import re
import time

from helm_valuetrace.pr_reporting import REPORT_MARKER, MarkdownLimits, render_pr_report

from .artifact import decode_artifact
from .client import (
    API_ERROR_KINDS,
    ArtifactEvidence,
    Comment,
    CommentPage,
    GitHubAPIError,
    RunEvidence,
)
from .coordination import CoordinationError, PublicationCoordination
from .models import BotIdentity, IntegrationError, PRContext, PublicationResult, PublisherLimits
from .offline import OfflineGitHubClient
from .rest import GitHubRESTClient

_VERIFICATION_CODES = frozenset(
    (
        "UNVERIFIED_CONTEXT",
        "STALE_OR_MISMATCHED_CONTEXT",
        "INVALID_COMMENT_METADATA",
        "INVALID_COMMENT_ASSOCIATION",
        "AMBIGUOUS_COMMENTS",
        "AMBIGUOUS_REPORT_OWNERSHIP",
        "INVALID_COMMENT_PAGE",
        "COMMENT_PAGINATION_LIMIT",
        "UNVERIFIED_BOT",
        "INVALID_BOT",
        "UNAUTHORIZED_BOT",
        "MISSING_WRITE_PERMISSION",
        "UNVERIFIED_RUN",
        "UNVERIFIED_ISOLATION",
        "UNVERIFIED_ARTIFACT",
        "ARTIFACT_SUBSTITUTION",
        "EXPIRED_ARTIFACT",
        "ARTIFACT_DIGEST_MISMATCH",
        "INVALID_PUBLISHER_CONTEXT",
        "INVALID_ARTIFACT_ID",
        "INVALID_CLOCK",
        "INVALID_ARTIFACT",
        "INCOMPLETE_ANALYSIS",
        "COMMENT_OWNERSHIP_CHANGED",
        "INVALID_COMMENT_RESPONSE",
        "INVALID_CONTEXT",
        "INVALID_PUBLISHER_LIMITS",
        "COMMENT_BODY_LIMIT",
    )
)


def _require(condition, code):
    if not condition:
        raise IntegrationError(code)


def _context_equal(actual, expected):
    _require(type(actual) is PRContext, "UNVERIFIED_CONTEXT")
    actual.validate()
    _require(actual == expected, "STALE_OR_MISMATCHED_CONTEXT")


def _comment(comment, context):
    _require(
        type(comment) is Comment and type(comment.id) is int and 0 < comment.id < 2**63,
        "INVALID_COMMENT_METADATA",
    )
    _require(
        type(comment.author) is BotIdentity and type(comment.body) is str,
        "INVALID_COMMENT_METADATA",
    )
    # Humans and other bots are valid metadata but are never update candidates.
    _require(
        type(comment.author.user_id) is int
        and type(comment.author.app_id) is int
        and 0 < comment.author.user_id < 2**63
        and 0 <= comment.author.app_id < 2**63
        and type(comment.author.kind) is str
        and comment.author.kind in ("User", "Bot")
        and len(comment.body) <= 65536,
        "INVALID_COMMENT_METADATA",
    )
    _require(
        type(comment.repository_id) is int
        and type(comment.pull_request) is int
        and comment.repository_id == context.repository_id
        and comment.pull_request == context.pull_request,
        "INVALID_COMMENT_ASSOCIATION",
    )


def _owned(comment, bot):
    return comment.author == bot and comment.body.startswith(REPORT_MARKER + "\n")


def _candidate(client, context, bot, limits):
    page = 1
    seen = set()
    selected = None
    for _ in range(limits.max_pages):
        response = client.list_comments(context, page, limits.page_size)
        _require(
            type(response) is CommentPage
            and type(response.comments) is tuple
            and len(response.comments) <= limits.page_size,
            "INVALID_COMMENT_PAGE",
        )
        for comment in response.comments:
            _comment(comment, context)
            _require(comment.id not in seen, "AMBIGUOUS_COMMENTS")
            seen.add(comment.id)
            if _owned(comment, bot):
                _require(selected is None, "AMBIGUOUS_REPORT_OWNERSHIP")
                selected = comment
        if response.next_page is None:
            return selected
        _require(
            type(response.next_page) is int and response.next_page == page + 1,
            "INVALID_COMMENT_PAGE",
        )
        page = response.next_page
    raise IntegrationError("COMMENT_PAGINATION_LIMIT")


def _verify(client, context, bot, artifact_id, artifact, profile, now, limits):
    identity = client.authenticated_bot()
    _require(type(identity) is BotIdentity, "UNVERIFIED_BOT")
    identity.validate()
    _require(identity == bot, "UNAUTHORIZED_BOT")
    _require(client.can_write_comments(context) is True, "MISSING_WRITE_PERMISSION")
    _context_equal(client.current_pull_request(context), context)
    run = client.verified_run(context)
    _require(type(run) is RunEvidence, "UNVERIFIED_RUN")
    _context_equal(run.context, context)
    _require(
        all(
            flag is True
            for flag in (
                run.completed,
                run.latest_attempt,
                run.approved_workflow,
                run.isolation_verified,
            )
        ),
        "UNVERIFIED_RUN",
    )
    _require(
        type(run.isolation_profile) is str
        and run.isolation_profile == profile
        and profile
        == ("bubblewrap-v1" if type(client) is GitHubRESTClient else "offline-fixture-v1"),
        "UNVERIFIED_ISOLATION",
    )
    receipt = client.verified_artifact(artifact_id)
    _require(type(receipt) is ArtifactEvidence, "UNVERIFIED_ARTIFACT")
    for value in (
        receipt.repository_id,
        receipt.run_id,
        receipt.run_attempt,
        receipt.artifact_id,
        receipt.created_at,
    ):
        _require(type(value) is int and 0 < value < 2**63, "UNVERIFIED_ARTIFACT")
    _require(
        (receipt.repository_id, receipt.run_id, receipt.run_attempt, receipt.artifact_id)
        == (context.repository_id, context.run_id, context.run_attempt, artifact_id),
        "ARTIFACT_SUBSTITUTION",
    )
    _require(
        receipt.expired is False
        and now - limits.max_age_seconds <= receipt.created_at <= now + limits.clock_skew_seconds,
        "EXPIRED_ARTIFACT",
    )
    _require(
        type(receipt.sha256) is str
        and re.fullmatch(r"[0-9a-f]{64}", receipt.sha256)
        and receipt.sha256 == hashlib.sha256(artifact.encode("utf-8")).hexdigest(),
        "ARTIFACT_DIGEST_MISMATCH",
    )


def publish_report(
    artifact: str,
    *,
    expected_context: PRContext,
    bot: BotIdentity,
    artifact_id: int,
    client,
    enabled: bool = False,
    limits=PublisherLimits(),
    markdown_limits=MarkdownLimits(),
    now=None,
):
    """Disabled by default; REST writes additionally require opt-in and verified evidence.

    No default network transport exists. REST contracts are tested with mocks only.
    """
    if enabled is False:
        return PublicationResult("disabled")
    if (
        type(enabled) is not bool
        or type(client) not in (OfflineGitHubClient, GitHubRESTClient)
        or (type(client) is GitHubRESTClient and not client.publication_enabled)
    ):
        return PublicationResult("rejected", diagnostic="LIVE_PUBLICATION_DISABLED")
    try:
        _require(
            type(limits) is PublisherLimits and type(markdown_limits) is MarkdownLimits,
            "INVALID_PUBLISHER_LIMITS",
        )
        limits.validate()
        markdown_limits.validate()
        if type(client) is GitHubRESTClient and isinstance(
            client.coordinator, PublicationCoordination
        ):
            _require(
                client.coordinator.backend.limits.retention_seconds
                >= limits.max_age_seconds + limits.clock_skew_seconds,
                "INVALID_PUBLISHER_LIMITS",
            )
        _require(
            type(expected_context) is PRContext and type(bot) is BotIdentity,
            "INVALID_PUBLISHER_CONTEXT",
        )
        expected_context.validate()
        bot.validate()
        _require(type(artifact_id) is int and 0 < artifact_id < 2**63, "INVALID_ARTIFACT_ID")
        now = time.time() if now is None else now
        _require(type(now) in (int, float) and math.isfinite(now), "INVALID_CLOCK")
        context, report_json, profile, _code = decode_artifact(
            artifact, maximum=limits.max_artifact_bytes, markdown_limits=markdown_limits
        )
        _context_equal(context, expected_context)
        markdown = render_pr_report(report_json, limits=markdown_limits)
        _require(markdown.comparison_complete, "INCOMPLETE_ANALYSIS")
        _require(markdown.byte_count <= limits.max_comment_bytes, "COMMENT_BODY_LIMIT")
        lease_options = (
            {"artifact": artifact, "body": markdown.markdown, "markdown_limits": markdown_limits}
            if type(client) is GitHubRESTClient
            else {}
        )
        with client.lease(context, **lease_options) as session:
            _verify(client, context, bot, artifact_id, artifact, profile, now, limits)
            if type(client) is GitHubRESTClient:
                client.authorize_publication(artifact, markdown.markdown, markdown_limits)
            # Bounded re-scans permit a deleted comment without blindly recreating.
            scans = session.backend.limits.reconciliation_attempts if session is not None else 2
            for attempt in range(scans):
                existing = _candidate(client, context, bot, limits)
                if existing is not None:
                    try:
                        expected_id = existing.id
                        existing = client.get_comment(existing.id)
                        _comment(existing, context)
                        _require(existing.id == expected_id, "INVALID_COMMENT_RESPONSE")
                        _require(_owned(existing, bot), "COMMENT_OWNERSHIP_CHANGED")
                    except GitHubAPIError as error:
                        if error.kind == "not_found" and attempt < scans - 1:
                            continue
                        raise
                _context_equal(client.current_pull_request(context), context)
                if session is not None:
                    session.reconcile(existing)
                if existing is None:
                    comment = _mutate(client, context, bot, markdown.markdown, session, "create")
                    status = "created"
                elif existing.body == markdown.markdown:
                    if session is not None:
                        session.succeed(existing.id, "unchanged")
                    return PublicationResult("unchanged", existing.id)
                else:
                    try:
                        comment = _mutate(
                            client, context, bot, markdown.markdown, session, "update", existing.id
                        )
                    except GitHubAPIError as error:
                        if error.kind == "not_found" and attempt < scans - 1:
                            continue
                        raise
                    status = "updated"
                _comment(comment, context)
                _require(
                    _owned(comment, bot) and comment.body == markdown.markdown,
                    "INVALID_COMMENT_RESPONSE",
                )
                return PublicationResult(status, comment.id)
    except CoordinationError as error:
        return PublicationResult("failed", diagnostic=error.args[0])
    except IntegrationError as error:
        code = error.args[0] if error.args and type(error.args[0]) is str else None
        return PublicationResult(
            "rejected",
            diagnostic=(code if code in _VERIFICATION_CODES else "PUBLISHER_VERIFICATION_FAILED"),
        )
    except GitHubAPIError as error:
        kind = (
            error.kind if type(error.kind) is str and error.kind in API_ERROR_KINDS else "temporary"
        )
        retry = error.retry_after
        return PublicationResult(
            "failed",
            diagnostic="GITHUB_" + kind.upper(),
            retry_after_seconds=retry if type(retry) is int and 0 <= retry <= 3600 else None,
        )
    except Exception:
        return PublicationResult("failed", diagnostic="GITHUB_OPERATION_FAILED")
    return PublicationResult("failed", diagnostic="COMMENT_RETRY_EXHAUSTED")


def _mutate(client, context, bot, body, session, operation, comment_id=None):
    if session is not None:
        session.prepare(operation, comment_id)
    try:
        comment = (
            client.create_comment(context, body)
            if operation == "create"
            else client.update_comment(comment_id, body)
        )
        _comment(comment, context)
        _require(_owned(comment, bot) and comment.body == body, "INVALID_COMMENT_RESPONSE")
        if session is not None:
            session.succeed(comment.id, operation)
        return comment
    except GitHubAPIError as error:
        if session is not None:
            session.fail(
                definite=error.kind
                in (
                    "permission",
                    "unauthorized",
                    "not_found",
                    "validation",
                    "conflict",
                    "rate_limit",
                )
            )
        raise
