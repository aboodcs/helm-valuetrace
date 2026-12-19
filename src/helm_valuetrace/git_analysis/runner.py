"""Public local Git interface using the existing bounded worker transport and reports."""

from __future__ import annotations

import os
import shutil
import time
from dataclasses import asdict
from pathlib import Path

from helm_valuetrace.snapshot_analysis import (
    AnalysisLimits,
    AnalysisOutcome,
    AnalysisPolicy,
    SetterInputs,
    SnapshotAnalysisResult,
)
from helm_valuetrace.snapshot_analysis.models import decode_report
from helm_valuetrace.snapshot_analysis.report import encode_bounded
from helm_valuetrace.snapshot_analysis.runner import _exchange, _strings

from .models import (
    GitAnalysisError,
    GitComparisonConfig,
    GitPreparationLimits,
    GitSnapshotConfig,
    git_path,
    revision_valid,
)
from .report import failure


def _side(config, major, object_format, limits):
    if not isinstance(config, GitSnapshotConfig) or not isinstance(config.setters, SetterInputs):
        raise GitAnalysisError("INVALID_GIT_CONFIGURATION")
    if not revision_valid(config.revision, object_format):
        raise GitAnalysisError("INVALID_GIT_REVISION_SELECTOR")
    chart = "/".join(git_path(config.chart, root=True)) or "."
    values = _strings(config.values)
    if len(values) > limits.max_input_files:
        raise GitAnalysisError("GIT_SELECTED_FILES_LIMIT", AnalysisOutcome.RESOURCE_LIMIT)
    for value in values:
        git_path(value)
    if config.reference_values is not None:
        git_path(config.reference_values)
    selected = config.helm_major_version if config.helm_major_version is not None else major
    if type(selected) is not int or selected not in (3, 4):
        raise GitAnalysisError("INVALID_GIT_CONFIGURATION")
    setters = {key: _strings(value) for key, value in asdict(config.setters).items()}
    if sum(len(value) for value in setters.values()) > limits.max_assignment_events:
        raise GitAnalysisError("GIT_SETTER_COUNT_LIMIT", AnalysisOutcome.RESOURCE_LIMIT)
    return {
        "revision": config.revision,
        "chart": chart,
        "values": values,
        "setters": setters,
        "reference_values": config.reference_values,
        "helm_major_version": selected,
    }


def compare_git_revisions(
    config: GitComparisonConfig,
    *,
    helm_major_version: int = 3,
    paths: tuple[str, ...] = (),
    redact_patterns: tuple[str, ...] = (),
    redact_paths: tuple[str, ...] = (),
    policy: AnalysisPolicy = AnalysisPolicy(),
    limits: AnalysisLimits = AnalysisLimits(),
    git_limits: GitPreparationLimits = GitPreparationLimits(),
    experimental_subcharts: bool = False,
) -> SnapshotAnalysisResult:
    """Compare committed local configuration only; never checkout, fetch or read Git config."""
    maximum = 2048
    try:
        if not isinstance(limits, AnalysisLimits) or not isinstance(
            git_limits, GitPreparationLimits
        ):
            raise GitAnalysisError("INVALID_GIT_CONFIGURATION")
        limits.validate()
        git_limits.validate()
        maximum = limits.max_report_bytes
        deadline = time.monotonic() + limits.execution_seconds
        if (
            not isinstance(config, GitComparisonConfig)
            or config.object_format not in ("sha1", "sha256")
            or not isinstance(config.repository, (str, Path))
            or type(helm_major_version) is not int
            or helm_major_version not in (3, 4)
            or type(experimental_subcharts) is not bool
            or not isinstance(policy, AnalysisPolicy)
        ):
            raise GitAnalysisError("INVALID_GIT_CONFIGURATION")
        policies = asdict(policy)
        if any(type(value) is not bool for key, value in policies.items() if key != "deny_sources"):
            raise GitAnalysisError("INVALID_GIT_CONFIGURATION")
        policies["deny_sources"] = _strings(policy.deny_sources)
        root = Path(config.repository).absolute()
        runtime = shutil.which("git", path=os.defpath)
        if runtime is None:
            return failure(AnalysisOutcome.INTERNAL_ERROR, "GIT_RUNTIME_UNAVAILABLE", maximum)
        binary = Path(runtime).resolve()
        if binary.is_relative_to(root.resolve()):
            raise GitAnalysisError("UNTRUSTED_GIT_RUNTIME")
        control = {"analysis": asdict(limits), "git": asdict(git_limits), "binary": str(binary)}
        request = {
            "repository": str(root),
            "object_format": config.object_format,
            "base": _side(config.base, helm_major_version, config.object_format, limits),
            "head": _side(config.head, helm_major_version, config.object_format, limits),
            "paths": _strings(paths),
            "redact_patterns": _strings(redact_patterns),
            "redact_paths": _strings(redact_paths),
            "policy": policies,
            "experimental_subcharts": experimental_subcharts,
            "control": control,
        }
        encoded = encode_bounded(request, limits.max_total_input_bytes + 65536)
        if encoded is None:
            return failure(AnalysisOutcome.RESOURCE_LIMIT, "GIT_REQUEST_BYTES_LIMIT", maximum)
    except GitAnalysisError as error:
        return failure(error.outcome, error.code, maximum)
    except Exception:
        return failure(AnalysisOutcome.INVALID_INPUT, "INVALID_GIT_CONFIGURATION", maximum)
    try:
        document, error = _exchange(
            encoded.encode("ascii"),
            limits,
            deadline,
            worker_module="helm_valuetrace.git_analysis.worker",
            worker_options=control,
        )
        if error:
            return failure(AnalysisOutcome.RESOURCE_LIMIT, error, maximum)
        return decode_report(document)
    except Exception:
        return failure(AnalysisOutcome.INTERNAL_ERROR, "GIT_ANALYSIS_WORKER_FAILED", maximum)
