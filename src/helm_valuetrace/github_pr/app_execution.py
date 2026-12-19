"""Private offline App adapter using the existing bounded namespace worker transport.

Local report integrity is not producer authentication or publication approval.
There is no Actions context, token issuer, publisher, or same-process fallback.
"""

from __future__ import annotations

import hashlib
import sys
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from helm_valuetrace.git_analysis import GitPreparationLimits, GitSnapshotConfig
from helm_valuetrace.git_analysis.report import failure
from helm_valuetrace.git_analysis.runner import _side
from helm_valuetrace.pr_reporting import MarkdownLimits, render_pr_report
from helm_valuetrace.snapshot_analysis import AnalysisLimits, AnalysisOutcome, AnalysisPolicy
from helm_valuetrace.snapshot_analysis.models import decode_report
from helm_valuetrace.snapshot_analysis.runner import _exchange

from .app_ingress import AppIngressPolicy
from .app_preparation import PROFILE, AppWorkerRequest, PreparedInputStore, canonical
from .producer_identity.errors import IdentityVerificationError


@dataclass(frozen=True)
class AppExecutionProfile:
    enrollment: AppIngressPolicy
    chart: str = "chart"
    values: tuple[str, ...] = ()
    helm_major_version: int = 3
    policy: AnalysisPolicy = field(default_factory=AnalysisPolicy)
    limits: AnalysisLimits = field(default_factory=AnalysisLimits)
    git_limits: GitPreparationLimits = field(default_factory=GitPreparationLimits)
    markdown_limits: MarkdownLimits = field(default_factory=MarkdownLimits)

    def validate(self, request):
        if type(request) is not AppWorkerRequest or type(self.enrollment) is not AppIngressPolicy:
            raise ValueError
        request.validate()
        self.enrollment.validate()
        if (
            request.app_id,
            request.installation_id,
            request.repository_id,
            request.owner_id,
            request.analysis_policy_version,
        ) != (
            self.enrollment.app_id,
            self.enrollment.installation_id,
            self.enrollment.repository_id,
            self.enrollment.owner_id,
            self.enrollment.analysis_policy_version,
        ):
            raise ValueError
        if (
            type(self.limits) is not AnalysisLimits
            or type(self.git_limits) is not GitPreparationLimits
            or type(self.markdown_limits) is not MarkdownLimits
            or type(self.policy) is not AnalysisPolicy
            or type(self.values) is not tuple
        ):
            raise ValueError
        self.limits.validate()
        self.git_limits.validate()
        self.markdown_limits.validate()
        if not self.limits.require_memory_enforcement:
            raise ValueError
        policies = asdict(self.policy)
        if any(type(v) is not bool for k, v in policies.items() if k != "deny_sources"):
            raise ValueError
        if type(self.policy.deny_sources) is not tuple or any(
            type(v) is not str for v in self.policy.deny_sources
        ):
            raise ValueError
        for revision in (request.base_sha, request.head_sha):
            _side(
                GitSnapshotConfig(revision, self.chart, self.values),
                self.helm_major_version,
                "sha1",
                self.limits,
            )


@dataclass(frozen=True)
class AppLocalResult:
    analysis_json: str = field(repr=False)
    markdown: str = field(repr=False)
    json_sha256: str
    markdown_sha256: str
    request_sha256: str
    content_sha256: str
    analysis_completed: bool
    integrity_verified: bool
    isolation_profile: str
    diagnostic: str | None
    publication_approved: bool = False


def request_digest(request):
    return hashlib.sha256(canonical(asdict(request))).hexdigest()


def verify_local_result(result, request, profile):
    """Verify exact bytes and canonical rendering; grants no publication capability."""
    try:
        profile.validate(request)
        if type(result) is not AppLocalResult or result.publication_approved is not False:
            return False
        if (
            result.request_sha256 != request_digest(request)
            or result.content_sha256 != request.content_sha256
            or hashlib.sha256(result.analysis_json.encode("ascii")).hexdigest()
            != result.json_sha256
            or hashlib.sha256(result.markdown.encode("utf-8")).hexdigest() != result.markdown_sha256
            or len(result.analysis_json) > profile.limits.max_report_bytes
        ):
            return False
        report = decode_report(result.analysis_json)
        markdown = render_pr_report(result.analysis_json, limits=profile.markdown_limits)
        if (
            markdown.markdown != result.markdown
            or report.report.comparison_complete != result.analysis_completed
        ):
            return False
        if result.analysis_completed:
            data = report.report.to_dict()
            git = data["metadata"]["git"]
            enforcement = data["metadata"]["enforcement"]
            if (
                git["base_commit"] != request.base_sha
                or git["head_commit"] != request.head_sha
                or git["object_format"] != "sha1"
                or result.isolation_profile != PROFILE
                or not all(
                    enforcement.get(k) is True
                    for k in (
                        "process",
                        "wall_time",
                        "memory",
                        "descriptor_filesystem",
                        "os_filesystem_sandbox",
                        "os_network_sandbox",
                    )
                )
            ):
                return False
        return True
    except Exception:
        return False


def _local_result(report, request, profile, isolation, diagnostic):
    encoded = report.report.to_json()
    markdown = render_pr_report(encoded, limits=profile.markdown_limits).markdown
    result = AppLocalResult(
        encoded,
        markdown,
        hashlib.sha256(encoded.encode("ascii")).hexdigest(),
        hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        request_digest(request),
        request.content_sha256,
        report.report.comparison_complete,
        False,
        isolation,
        diagnostic,
    )
    return replace(result, integrity_verified=verify_local_result(result, request, profile))


def execute_prepared(request, *, store, profile):
    """Resolve through the trusted store and create objects only inside private tmpfs.

    SDK, runtime, /usr and libraries must be trusted and credential-free. Resource
    limits and process-group termination reuse the existing transport. No live
    provider or source-fetch adapter is present. Host aggregate quotas remain a gate.
    """
    isolation, diagnostic = "unavailable", None
    started = time.monotonic()
    try:
        if type(profile) is not AppExecutionProfile or type(store) is not PreparedInputStore:
            raise ValueError
        profile.validate(request)
        now = int(time.time())
        content = store.resolve(request, now)
        remaining = request.expires_at - time.time()
        if not 0 < remaining <= 120:
            raise IdentityVerificationError("STALE_CONTEXT")
        limits = replace(
            profile.limits, execution_seconds=min(profile.limits.execution_seconds, remaining)
        )
        control = {
            "profile": PROFILE,
            "analysis": asdict(limits),
            "git": asdict(profile.git_limits),
            "request": asdict(request),
            "chart": profile.chart,
            "values": list(profile.values),
            "helm_major_version": profile.helm_major_version,
            "policy": asdict(profile.policy),
            "host_network_ns": str(Path("/proc/self/ns/net").readlink()),
            "host_mount_ns": str(Path("/proc/self/ns/mnt").readlink()),
        }
        maximum = 2 * limits.max_total_input_bytes + profile.git_limits.max_objects * 256 + 65536
        payload = canonical({"request": asdict(request), "content": content.decode("ascii")})
        if len(payload) > maximum:
            raise ValueError
        options = {
            "package": str(Path(__file__).resolve().parents[2]),
            "runtime": str(Path(sys.prefix).resolve()),
            "base_runtime": str(Path(sys.base_prefix).resolve()),
            "control": control,
            "temporary_bytes": profile.git_limits.max_temporary_bytes,
        }
        document, error = _exchange(
            payload,
            limits,
            started + limits.execution_seconds,
            worker_module="helm_valuetrace.github_pr.isolation_worker",
            worker_options=options,
        )
        if error:
            diagnostic = error
            report = failure(AnalysisOutcome.RESOURCE_LIMIT, error, limits.max_report_bytes)
        else:
            report = decode_report(document)
            # Validate the full safe schema via the existing Markdown renderer.
            render_pr_report(document, limits=profile.markdown_limits)
            flags = report.report.to_dict()["metadata"]["enforcement"]
            if (
                flags.get("os_filesystem_sandbox") is True
                and flags.get("os_network_sandbox") is True
            ):
                isolation = PROFILE
            diagnostic = (
                report.report.to_dict()["diagnostics"][0]["code"]
                if not report.report.comparison_complete
                else None
            )
    except IdentityVerificationError as error:
        diagnostic = error.code
        report = failure(AnalysisOutcome.INVALID_INPUT, error.code, profile.limits.max_report_bytes)
    except (ValueError, TypeError, AttributeError):
        diagnostic = "INVALID_APP_EXECUTION_REQUEST"
        report = failure(AnalysisOutcome.INVALID_INPUT, diagnostic, profile.limits.max_report_bytes)
    except Exception:
        diagnostic = "APP_ISOLATION_UNAVAILABLE"
        report = failure(
            AnalysisOutcome.INTERNAL_ERROR, diagnostic, profile.limits.max_report_bytes
        )
    return _local_result(report, request, profile, isolation, diagnostic)
