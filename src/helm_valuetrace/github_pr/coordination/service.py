"""Trusted publisher lease sessions and conservative external-write recovery."""

from __future__ import annotations

import hashlib
import time
from contextlib import contextmanager

from helm_valuetrace.github_pr.client import Comment
from helm_valuetrace.pr_reporting import REPORT_MARKER

from .models import AttemptBinding, AttemptState, CoordinationError, check


class PublicationSession:
    def __init__(self, backend, lease, binding):
        self.backend, self.lease, self.binding = backend, lease, binding
        self.unresolved = backend.recover(lease)
        self._renewed = time.monotonic()
        self.started = False
        if not self.unresolved:
            backend.transition(lease, binding.attempt_id, AttemptState.LEASED)
            self.started = True

    @property
    def attempt_id(self):
        return self.binding.attempt_id

    def guard(self, *, mutation=False, prepared=False):
        if time.monotonic() - self._renewed >= self.backend.limits.renewal_seconds:
            self.lease = self.backend.renew(self.lease)
            self._renewed = time.monotonic()
        self.backend.check_fence(self.lease)
        if mutation or prepared:
            record = self.backend.inspect_attempt(self.attempt_id)
            check(
                record is not None
                and record.state
                == (AttemptState.MUTATION_IN_PROGRESS if mutation else AttemptState.PREPARED)
                and record.generation == self.lease.generation,
                "INVALID_ATTEMPT_TRANSITION",
            )

    def reconcile(self, comment):
        """Absence never proves an ambiguous POST failed. Require an exact owned report.

        GitHub has no transaction/fence: an observation cannot establish that an old
        request is quiescent. Operators must retain this external race limitation.
        """
        self.guard()
        for record in self.unresolved:
            binding = record.binding
            check(
                type(comment) is Comment
                and comment.repository_id == binding.key.repository_id
                and comment.pull_request == binding.key.pull_request
                and comment.author.kind == "Bot"
                and comment.author.user_id == binding.bot_user_id
                and comment.author.app_id == binding.app_id
                and comment.body.startswith(REPORT_MARKER + "\n")
                and hashlib.sha256(comment.body.encode()).hexdigest() == binding.report_sha256
                and (record.operation != "update" or record.comment_id == comment.id),
                "PUBLICATION_UNCERTAIN",
            )
            self.backend.transition(
                self.lease, record.attempt_id, AttemptState.SUCCEEDED, comment_id=comment.id
            )
        self.unresolved = ()
        current = self.backend.inspect_attempt(self.attempt_id)
        check(
            current is not None and current.state != AttemptState.SUPERSEDED,
            "INVALID_ATTEMPT_TRANSITION",
        )
        if current.state != AttemptState.LEASED:
            self.backend.transition(self.lease, self.attempt_id, AttemptState.LEASED)
        self.started = True

    def prepare(self, operation, comment_id=None):
        check(self.started and not self.unresolved, "PUBLICATION_UNCERTAIN")
        self.guard()
        self.backend.transition(
            self.lease,
            self.attempt_id,
            AttemptState.PREPARED,
            operation=operation,
            comment_id=comment_id,
        )

    def mutation_started(self, operation, comment_id=None):
        self.guard()
        self.backend.transition(
            self.lease,
            self.attempt_id,
            AttemptState.MUTATION_IN_PROGRESS,
            operation=operation,
            comment_id=comment_id,
        )

    def succeed(self, comment_id, operation):
        self.guard()
        return self.backend.transition(
            self.lease,
            self.attempt_id,
            AttemptState.SUCCEEDED,
            operation=operation,
            comment_id=comment_id,
        )

    def fail(self, *, definite=False, superseded=False):
        """Losing storage/ownership leaves durable intent for takeover recovery."""
        try:
            record = self.backend.inspect_attempt(self.attempt_id)
            if record is None or (
                record.generation != self.lease.generation and record.state != AttemptState.PENDING
            ):
                return
            if record.state == AttemptState.MUTATION_IN_PROGRESS:
                state = AttemptState.FAILED if definite else AttemptState.UNCERTAIN
            elif record.state in (AttemptState.PENDING, AttemptState.LEASED, AttemptState.PREPARED):
                state = AttemptState.SUPERSEDED if superseded else AttemptState.FAILED
            else:
                return
            self.backend.transition(self.lease, self.attempt_id, state)
        except CoordinationError:
            pass


class PublicationCoordination:
    """Configured only by the trusted publisher; never deserialize from an artifact.

    Backends are injectable. The SQLite backend explicitly has single-host scope.
    A stable publisher service identity is distinct from an ephemeral lease owner.
    """

    def __init__(self, backend, *, publisher_id):
        self.backend, self.publisher_id = backend, publisher_id
        backend.limits.validate()
        # Validate trusted identity without depending on any artifact.
        import re

        check(type(publisher_id) is str and re.fullmatch(r"[a-zA-Z0-9:_-]{1,100}", publisher_id))

    @contextmanager
    def publication(self, binding: AttemptBinding):
        binding.validate()
        check(binding.publisher_id == self.publisher_id)
        record = self.backend.record_attempt(binding)
        check(record.state != AttemptState.SUPERSEDED, "PUBLICATION_SUPERSEDED")
        lease = self.backend.acquire(binding.key)
        session = None
        try:
            session = PublicationSession(self.backend, lease, binding)
            yield session
        except BaseException as error:
            if session is not None:
                session.fail(superseded=error.args == ("STALE_OR_MISMATCHED_CONTEXT",))
            raise
        finally:
            self.backend.release(session.lease if session is not None else lease)
