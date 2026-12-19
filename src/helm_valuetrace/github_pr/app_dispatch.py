"""Single-host trusted dispatch; SQLite administration never crosses into the worker.

One call claims at most one item. A scheduler may call again after the durable
available_at timestamp. There are no threads, daemon, queue service or publisher.
Crash recovery belongs to the inbox lease, not this process's memory.
"""

from dataclasses import dataclass

from .app_execution import AppExecutionProfile, execute_prepared
from .app_inbox import InboxError, SQLiteAppInbox, profile_digest
from .app_preparation import AppSourcePreparer, PreparedInputStore
from .producer_identity.errors import IdentityVerificationError

_RETRYABLE = frozenset(
    (
        "PROVIDER_UNAVAILABLE",
        "PROVIDER_TIMEOUT",
        "APP_ISOLATION_UNAVAILABLE",
        "EXECUTION_TIME_LIMIT",
        "WORKER_RESOURCE_LIMIT",
    )
)
_CANCELLED = frozenset(("INVALID_SCOPE", "STALE_CONTEXT"))


@dataclass(frozen=True)
class DispatchResult:
    status: str
    work_id: str | None = None
    diagnostic: str | None = None


def _analysis_failure(result):
    if result.diagnostic in _RETRYABLE | _CANCELLED:
        return result.diagnostic
    # Never persist arbitrary worker diagnostics, paths, source excerpts or tracebacks.
    from helm_valuetrace.snapshot_analysis.models import decode_report

    try:
        outcome = decode_report(result.analysis_json).report.to_dict()["status"]
        return {
            "invalid_input": "ANALYSIS_INVALID_INPUT",
            "resource_limit": "ANALYSIS_RESOURCE_LIMIT",
            "chart_error": "ANALYSIS_CHART_ERROR",
        }.get(outcome, "ANALYSIS_INTERNAL_ERROR")
    except Exception:
        return "REPORT_INTEGRITY_FAILED"


def dispatch_once(*, inbox, contexts, source, principal, profile):
    """Reauthorize the immutable admission before preparation and before report commit.

    An expired ingress request cannot be newly admitted. Durable work already
    admitted may receive a fresh attempt TTL only after independent revalidation
    of its exact original context and while its fenced lease remains current.
    """
    claim, store = None, None
    code = "DISPATCH_FAILED"
    try:
        if (
            type(inbox) is not SQLiteAppInbox
            or type(profile) is not AppExecutionProfile
            or profile.enrollment != inbox.policy
            or profile_digest(profile) != inbox.profile_sha256
        ):
            return DispatchResult("unavailable", diagnostic="INBOX_POLICY_MISMATCH")
        claim = inbox.claim()
        if claim is None:
            return DispatchResult("idle")
        store = PreparedInputStore(capacity=1)
        preparer = AppSourcePreparer(
            policy=inbox.policy,
            contexts=contexts,
            source=source,
            principal=principal,
            store=store,
            limits=profile.limits,
            git_limits=profile.git_limits,
        )
        request = preparer._renew_admitted(claim.request, lease_expires_at=claim.expires_at)
        inbox.check_claim(claim)
        worker = preparer.prepare(request)
        inbox.check_claim(claim)
        result = execute_prepared(worker, store=store, profile=profile)
        if result.analysis_completed and result.integrity_verified:
            # A force-push, closed PR, revoked installation or changed policy must
            # prevent a report from becoming the durable authorized result.
            preparer._renew_admitted(claim.request, lease_expires_at=claim.expires_at)
            inbox.check_claim(claim)
            status = inbox.complete(claim, result=result, worker=worker, profile=profile)
            return DispatchResult(status, claim.work_id)
        code = _analysis_failure(result)
    except IdentityVerificationError as error:
        code = error.code
    except InboxError as error:
        # These complete() validations happen before opening its transaction.
        # They are deterministic. Persist their fixed reason with the same lease
        # fencing as any failure. Database/deadline/commit uncertainty still leaves
        # work recoverable; it must never be converted into a definite failure.
        if error.code in ("REPORT_INTEGRITY_FAILED", "RESULT_BYTES_LIMIT"):
            code = error.code
        else:
            return DispatchResult(
                "lost" if error.code == "LEASE_LOST" else "unavailable",
                claim.work_id if claim else None,
                error.code,
            )
    except Exception:
        code = "DISPATCH_FAILED"
    finally:
        if store is not None:
            store.close()
    if claim is None:
        return DispatchResult("unavailable", diagnostic=code)
    try:
        state = inbox.fail(
            claim,
            diagnostic=code,
            retryable=code in _RETRYABLE or code == "DISPATCH_FAILED",
            cancelled=code in _CANCELLED,
        )
        # Only the inbox's fixed diagnostic vocabulary is observable or stored.
        return DispatchResult(state.lower(), claim.work_id, inbox.inspect(claim.work_id).diagnostic)
    except InboxError as error:
        return DispatchResult(
            "lost" if error.code == "LEASE_LOST" else "unavailable", claim.work_id, error.code
        )
