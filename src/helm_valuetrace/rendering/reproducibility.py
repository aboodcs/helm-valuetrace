"""Repeated observation, independent of the mechanism used to render charts."""

from __future__ import annotations

import re
from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace

from .contracts import (
    RENDER_LIMITATIONS,
    RENDER_WARNINGS,
    SCHEMA_VERSION,
    CheckStatus,
    RenderAdapter,
    RenderFailure,
    RenderRequest,
    RenderResult,
    RenderStatus,
    ReproducibilityResult,
    SampleComparison,
    render_context,
    safe_limitation,
    validate_execution_limits,
)
from .semantic import _resource_index, canonical, compare_resources, validated_resource_copy

OBSERVATION_LIMIT = RENDER_LIMITATIONS[0]


def validate_observation_controls(result: RenderResult, request: RenderRequest) -> None:
    version = result.helm_version
    match = re.fullmatch(r"v?([34])\.([0-9]+)\.[0-9]+(?:[-+][0-9A-Za-z.+-]+)?", version or "")
    if (
        not match
        or (match.group(1) == "3" and int(match.group(2)) < 16)
        or (
            request.expected_helm_version
            and version.lstrip("v") != request.expected_helm_version.lstrip("v")
        )
    ):
        raise RenderFailure("INVALID_ADAPTER_RESULT")
    expected = render_context(request)
    if any(key not in result.context for key in expected):
        raise RenderFailure("INVALID_ADAPTER_RESULT")
    if any(canonical(result.context[key]) != canonical(value) for key, value in expected.items()):
        raise RenderFailure("RENDER_CONTEXT_CHANGED")
    if len(canonical(result.context)) > 128 * 1024:
        raise RenderFailure("INVALID_ADAPTER_RESULT")


def capture_observation(result: RenderResult, request: RenderRequest) -> RenderResult:
    if (
        not isinstance(result, RenderResult)
        or not isinstance(result.status, RenderStatus)
        or type(result.complete) is not bool
        or not isinstance(result.resources, tuple)
        or not isinstance(result.context, dict)
        or (result.fingerprint is not None and not isinstance(result.fingerprint, str))
        or not isinstance(result.diagnostics, tuple)
        or any(type(code) is not str for code in result.diagnostics)
        or not isinstance(result.limitations, tuple)
        or any(type(message) is not str for message in result.limitations)
    ):
        raise RenderFailure("INVALID_ADAPTER_RESULT")
    if len(result.resources) > request.limits.max_resources:
        raise RenderFailure("RESOURCE_LIMIT")
    validate_execution_limits(request.limits)
    if result.schema_version != SCHEMA_VERSION:
        raise RenderFailure("RENDER_COMPARISON_INCOMPLETE")
    if result.status == RenderStatus.FAILED:
        if result.complete or result.resources or result.fingerprint is not None:
            raise RenderFailure("INVALID_ADAPTER_RESULT")
    else:
        # Unknown producer diagnostics are not assumed informational. Never turn
        # a declared fatal error into success merely by sanitizing its spelling.
        if any(code not in RENDER_WARNINGS for code in result.diagnostics):
            raise RenderFailure("INVALID_ADAPTER_RESULT")
        if not result.complete or not result.fingerprint:
            raise RenderFailure("RENDER_COMPARISON_INCOMPLETE")
        validate_observation_controls(result, request)
        resources = validated_resource_copy(result.resources, request.namespace, request.limits)
        result = replace(result, resources=resources)
    # Frozen dataclasses can still contain mutable manifests/context.
    # Capture each observation before the adapter is called again.
    result = deepcopy(result)
    result = replace(
        result,
        diagnostics=tuple(RenderFailure.safe_code(d) for d in result.diagnostics),
        limitations=tuple(safe_limitation(m) for m in result.limitations),
    )
    return result


def _check_samples(
    request: RenderRequest, render: Callable[[], RenderResult], samples: int
) -> ReproducibilityResult:
    results = []
    comparisons = []
    observed = None
    try:
        if type(samples) is not int or not 2 <= samples <= 20:
            raise RenderFailure("INVALID_SAMPLE_COUNT")
        for index in range(samples):
            result = render()
            result = capture_observation(result, request)
            results.append(result)
            if (
                result.status != RenderStatus.SUCCESS
                or not result.complete
                or not result.fingerprint
                or result.schema_version != SCHEMA_VERSION
            ):
                raise RenderFailure("RENDER_COMPARISON_INCOMPLETE")
            _resource_index(result.resources)
            baseline = results[0]
            if (result.helm_version, result.context) != (
                baseline.helm_version,
                baseline.context,
            ):
                raise RenderFailure("RENDER_CONTEXT_CHANGED")
            if index:
                different = baseline.fingerprint != result.fingerprint
                observed = bool(observed or different)
                changes = compare_resources(
                    baseline.resources, result.resources, request.limits.max_changes
                )
                if different != bool(changes):
                    raise RenderFailure("INCONSISTENT_SEMANTIC_FINGERPRINT")
                comparisons.append(SampleComparison(1, index + 1, changes))
        return ReproducibilityResult(
            status=(
                CheckStatus.DIFFERENCES_OBSERVED
                if observed
                else CheckStatus.NO_DIFFERENCES_OBSERVED
            ),
            requested_samples=samples,
            samples=tuple(results),
            comparisons=tuple(comparisons),
            differences_observed=bool(observed),
            complete=True,
            limitations=tuple(
                dict.fromkeys(
                    [OBSERVATION_LIMIT, *(item for r in results for item in r.limitations)]
                )
            ),
        )
    except Exception as exc:
        # Adapter bugs must not leak exception messages containing args/manifests.
        code = (
            str(exc) if isinstance(exc, RenderFailure) else "RENDER_CHECK_FAILED_DETAILS_WITHHELD"
        )
        return ReproducibilityResult(
            status=CheckStatus.INCONCLUSIVE,
            requested_samples=samples,
            samples=tuple(results),
            comparisons=tuple(comparisons),
            differences_observed=True if observed else None,
            diagnostics=(code,),
            limitations=tuple(
                dict.fromkeys(
                    [OBSERVATION_LIMIT, *(item for r in results for item in r.limitations)]
                )
            ),
        )


def check_observations(
    request: RenderRequest, observations: tuple[RenderResult, ...], samples: int = 3
) -> ReproducibilityResult:
    """Apply the existing reproducibility checks to captured, interleaved observations."""
    if len(observations) != samples:
        return ReproducibilityResult(
            CheckStatus.INCONCLUSIVE,
            samples,
            diagnostics=("RENDER_COMPARISON_INCOMPLETE",),
            limitations=(OBSERVATION_LIMIT,),
        )
    return _check_samples(request, iter(observations).__next__, samples)


def check_reproducibility(
    request: RenderRequest, renderer: RenderAdapter, samples: int = 3
) -> ReproducibilityResult:
    try:
        if type(samples) is not int or not 2 <= samples <= 20:
            raise RenderFailure("INVALID_SAMPLE_COUNT")
        with renderer.prepare(request) as session:
            result = _check_samples(request, session.render, samples)
        return result
    except Exception as exc:
        code = (
            str(exc) if isinstance(exc, RenderFailure) else "RENDER_CHECK_FAILED_DETAILS_WITHHELD"
        )
        return ReproducibilityResult(
            CheckStatus.INCONCLUSIVE,
            samples,
            diagnostics=(code,),
            limitations=(OBSERVATION_LIMIT,),
        )
