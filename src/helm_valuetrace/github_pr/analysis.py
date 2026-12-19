"""Credential-free adapter. Hostile analysis has no unsandboxed fallback."""

from __future__ import annotations

import json
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from helm_valuetrace.git_analysis import GitComparisonConfig, GitPreparationLimits
from helm_valuetrace.git_analysis.models import GitAnalysisError
from helm_valuetrace.git_analysis.report import failure
from helm_valuetrace.git_analysis.runner import _side
from helm_valuetrace.pr_reporting import MarkdownLimits
from helm_valuetrace.snapshot_analysis import AnalysisLimits, AnalysisOutcome, AnalysisPolicy
from helm_valuetrace.snapshot_analysis.models import decode_report
from helm_valuetrace.snapshot_analysis.report import encode_bounded
from helm_valuetrace.snapshot_analysis.runner import _exchange, _strings

from .artifact import bundle_result
from .models import PRContext


@dataclass(frozen=True)
class PRAnalysisConfig:
    context: PRContext
    comparison: GitComparisonConfig = field(repr=False)
    helm_major_version: int = 3
    paths: tuple[str, ...] = ()
    redact_patterns: tuple[str, ...] = field(default=(), repr=False)
    redact_paths: tuple[str, ...] = field(default=(), repr=False)
    policy: AnalysisPolicy = field(default_factory=AnalysisPolicy)
    limits: AnalysisLimits = field(default_factory=AnalysisLimits)
    git_limits: GitPreparationLimits = field(default_factory=GitPreparationLimits)
    markdown_limits: MarkdownLimits = field(default_factory=MarkdownLimits)
    fail_on_changes: bool = False


def analyze_pull_request(config: PRAnalysisConfig):
    """Read raw objects inside mandatory Linux namespaces; never accepts credentials.

    The SDK, Python environment, /usr and library mounts must be operator-trusted
    and credential-free. Aggregate cgroup quotas remain a runner responsibility.
    """
    profile = "unavailable"
    try:
        if type(config) is not PRAnalysisConfig or type(config.context) is not PRContext:
            raise ValueError
        config.context.validate()
        comparison = config.comparison
        if (
            type(comparison) is not GitComparisonConfig
            or comparison.object_format != "sha1"
            or comparison.base.revision != config.context.base_sha
            or comparison.head.revision != config.context.head_sha
            or type(config.fail_on_changes) is not bool
        ):
            raise ValueError
        config.limits.validate()
        config.git_limits.validate()
        config.markdown_limits.validate()
        if not config.limits.require_memory_enforcement:
            raise ValueError
        root = Path(comparison.repository).resolve(strict=True)
        package = Path(__file__).resolve().parents[2]
        runtime = Path(sys.prefix).resolve()
        if not root.is_dir() or package.is_relative_to(root) or runtime.is_relative_to(root):
            raise ValueError
        policy = asdict(config.policy)
        if any(type(v) is not bool for k, v in policy.items() if k != "deny_sources"):
            raise ValueError
        policy["deny_sources"] = _strings(policy["deny_sources"])
        control = {
            "analysis": asdict(config.limits),
            "git": asdict(config.git_limits),
            "binary": "/usr/bin/git",
        }
        request = {
            "repository": "/repo",
            "object_format": "sha1",
            "base": _side(comparison.base, config.helm_major_version, "sha1", config.limits),
            "head": _side(comparison.head, config.helm_major_version, "sha1", config.limits),
            "paths": _strings(config.paths),
            "redact_patterns": _strings(config.redact_patterns),
            "redact_paths": _strings(config.redact_paths),
            "policy": policy,
            "experimental_subcharts": False,
            "control": control,
        }
        payload = encode_bounded(request, config.limits.max_total_input_bytes + 65536)
        if payload is None:
            result = failure(AnalysisOutcome.RESOURCE_LIMIT, "PR_REQUEST_BYTES_LIMIT")
        else:
            options = {
                "repository": str(root),
                "package": str(package),
                "runtime": str(runtime),
                "base_runtime": str(Path(sys.base_prefix).resolve()),
                "control": control,
                "temporary_bytes": config.git_limits.max_temporary_bytes,
            }
            document, error = _exchange(
                payload.encode("ascii"),
                config.limits,
                time.monotonic() + config.limits.execution_seconds,
                worker_module="helm_valuetrace.github_pr.isolation_worker",
                worker_options=options,
            )
            if error:
                result = failure(AnalysisOutcome.RESOURCE_LIMIT, error)
            else:
                data = json.loads(document)
                data["metadata"]["enforcement"].update(
                    os_filesystem_sandbox=True, os_network_sandbox=True
                )
                encoded = encode_bounded(data, config.limits.max_report_bytes)
                if encoded is None:
                    raise RuntimeError
                result = decode_report(encoded)
                profile = "bubblewrap-v1"
    except GitAnalysisError as error:
        result = failure(error.outcome, error.code)
    except (ValueError, TypeError, AttributeError, FileNotFoundError):
        result = failure(AnalysisOutcome.INVALID_INPUT, "INVALID_PR_ANALYSIS_CONFIGURATION")
    except Exception:
        result = failure(AnalysisOutcome.INTERNAL_ERROR, "PR_ISOLATION_UNAVAILABLE")
    return bundle_result(
        result,
        config.context,
        profile=profile,
        fail_on_changes=config.fail_on_changes,
        markdown_limits=config.markdown_limits,
    )
