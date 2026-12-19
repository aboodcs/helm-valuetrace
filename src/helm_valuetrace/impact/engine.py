"""Controlled before/after observation, independent of CLI presentation."""

from __future__ import annotations

from dataclasses import astuple, replace
from pathlib import Path

from helm_valuetrace.exceptions import ValueTraceError
from helm_valuetrace.models import TraceResult
from helm_valuetrace.rendering.contracts import (
    SCHEMA_VERSION as RENDER_SCHEMA,
)
from helm_valuetrace.rendering.contracts import (
    CheckStatus,
    RenderAdapter,
    RenderFailure,
    RenderResult,
    RenderStatus,
)
from helm_valuetrace.rendering.helm_cli import HelmCliRenderer
from helm_valuetrace.rendering.inputs import capture_inputs
from helm_valuetrace.rendering.reproducibility import capture_observation, check_observations
from helm_valuetrace.rendering.semantic import (
    SemanticEngine,
    canonical,
    compare_fields,
    compare_resources,
    validate_resource_identities,
)

from .controlled import resolve_configurations, validate_controls
from .graph import ImpactFailure, build_graph
from .models import (
    Classification,
    Diagnostic,
    ImpactRequest,
    ImpactResult,
    Observation,
    ResourceObservation,
    Side,
)


def _validate(request: ImpactRequest):
    if (
        type(request.helm_major_version) is not int
        or request.helm_major_version not in (3, 4)
        or type(request.samples) is not int
        or not 2 <= request.samples <= 10
        or request.render.values_files
        or request.render.overrides
        or len(request.before_values) + len(request.after_values) > 32
        or type(request.local_dependencies) is not bool
    ):
        raise ImpactFailure(Diagnostic.INVALID_REQUEST)
    for limit in (
        request.limits.max_nodes,
        request.limits.max_edges,
        request.limits.max_value_changes,
    ):
        if type(limit) is not int or not 0 < limit <= 10000:
            raise ImpactFailure(Diagnostic.INVALID_REQUEST)


def _load(chart: Path, request: ImpactRequest, files: tuple[tuple[Path, ...], ...]):
    return resolve_configurations(
        chart,
        files,
        (request.before_values, request.after_values),
        request.helm_major_version,
        str(request.render.chart / "values.yaml"),
        local_dependencies=request.local_dependencies,
    )


def _observation(result: RenderResult, side: Side, sample: int) -> Observation:
    return Observation(
        f"{side.value}-{sample + 1:06d}",
        side,
        sample + 1,
        result.helm_version,
        canonical(result.context),
        result.fingerprint,
        tuple(ResourceObservation(r.identity, canonical(r.manifest)) for r in result.resources),
        result.status,
        result.complete,
        result.diagnostics,
    )


def _controls(request: ImpactRequest, before: RenderResult, after: RenderResult):
    validate_controls(request.render, request.helm_major_version, before, after)


def _paired_changes(request, before, after):
    first = None
    signature = None
    for left, right in zip(before, after, strict=True):
        changes = compare_resources(
            left.resources, right.resources, request.render.limits.max_changes
        )
        if bool(changes) != (left.fingerprint != right.fingerprint):
            raise ImpactFailure(Diagnostic.INCONSISTENT_OBSERVATION)
        current = canonical(
            [
                [
                    astuple(c.identity),
                    c.operation,
                    [[f.path, f.operation, f.before, f.after] for f in c.fields],
                ]
                for c in changes
            ]
        )
        if first is None:
            first, signature = changes, current
        elif signature != current:
            raise ImpactFailure(Diagnostic.INCONSISTENT_OBSERVATION)
    return first


def compare_observations(
    request: ImpactRequest,
    before_trace: TraceResult,
    after_trace: TraceResult,
    before_samples: tuple[RenderResult, ...],
    after_samples: tuple[RenderResult, ...],
    chart_token: str,
) -> ImpactResult:
    """Build existing impact evidence from captured samples without invoking a renderer.

    Trusted callers must attest the common captured chart/input controls. Observation
    compatibility, semantics and repeatability remain checked here.
    """
    _validate(request)
    for samples, render_request in (
        (before_samples, request.render),
        (after_samples, request.render),
    ):
        check = check_observations(render_request, samples, request.samples)
        if not check.complete or check.status == CheckStatus.INCONCLUSIVE:
            raise RenderFailure(
                check.diagnostics[0] if check.diagnostics else "RENDER_COMPARISON_INCOMPLETE"
            )
        if check.status != CheckStatus.NO_DIFFERENCES_OBSERVED:
            raise ImpactFailure(Diagnostic.NON_REPRODUCIBLE)
        for sample in samples:
            validate_resource_identities(
                sample.resources, request.render.namespace, request.render.limits
            )
            _controls(request, before_samples[0], sample)
    try:
        value_changes = compare_fields(
            before_trace.values, after_trace.values, request.limits.max_value_changes
        )
    except RenderFailure:
        raise ImpactFailure(Diagnostic.VALUE_LIMIT) from None
    resource_changes = _paired_changes(request, before_samples, after_samples)
    if resource_changes and not value_changes:
        raise ImpactFailure(Diagnostic.UNEXPLAINED_CHANGE)
    if len(value_changes) == 1 and any(
        isinstance(value, (dict, list))
        for value in (value_changes[0].before, value_changes[0].after)
    ):
        raise ImpactFailure(Diagnostic.UNSUPPORTED_CHANGE)
    verified = len(value_changes) == 1 and bool(resource_changes)
    graph = build_graph(
        value_changes,
        resource_changes,
        before_trace,
        after_trace,
        before_samples[0],
        after_samples[0],
        request.limits,
        verified,
        request.samples,
        chart_token,
    )
    observations = tuple(
        observation
        for index, (before, after) in enumerate(zip(before_samples, after_samples, strict=True))
        for observation in (
            _observation(before, Side.BEFORE, index),
            _observation(after, Side.AFTER, index),
        )
    )
    return ImpactResult(
        Classification.VERIFIED if verified else Classification.ASSOCIATED,
        True,
        graph,
        observations,
        canonical(before_trace.values),
        canonical(after_trace.values),
        bool(resource_changes),
        request.samples,
    )


class ImpactEngine:
    def __init__(self, renderer: RenderAdapter | None = None):
        self.renderer = renderer if renderer is not None else HelmCliRenderer()
        self.semantics = SemanticEngine()

    def analyze(self, request: ImpactRequest) -> ImpactResult:
        before_values = after_values = None
        observations = []
        render_diagnostics = []
        sample_budget = (
            request.samples
            if isinstance(request, ImpactRequest) and type(request.samples) is int
            else 0
        )
        try:
            request = replace(
                request,
                before_values=tuple(request.before_values),
                after_values=tuple(request.after_values),
                render=replace(
                    request.render,
                    values_files=tuple(request.render.values_files),
                    overrides=tuple(request.render.overrides),
                    api_versions=tuple(request.render.api_versions),
                ),
            )
            _validate(request)
            with capture_inputs(
                request.render.chart,
                (tuple(request.before_values), tuple(request.after_values)),
                request.render.limits,
            ) as inputs:
                before_trace, after_trace = _load(inputs.chart, request, inputs.configurations)
                before_values, after_values = (
                    canonical(before_trace.values),
                    canonical(after_trace.values),
                )
                try:
                    compare_fields(
                        before_trace.values, after_trace.values, request.limits.max_value_changes
                    )
                except RenderFailure:
                    raise ImpactFailure(Diagnostic.VALUE_LIMIT) from None
                before_request = replace(
                    request.render, chart=inputs.chart, values_files=inputs.configurations[0]
                )
                after_request = replace(
                    request.render, chart=inputs.chart, values_files=inputs.configurations[1]
                )
                chart_token = self.semantics.token(
                    "impact-chart-v1", inputs.reader.signature((inputs.chart,))
                )
                before_samples, after_samples = [], []
                with (
                    self.renderer.prepare(before_request) as before_session,
                    self.renderer.prepare(after_request) as after_session,
                ):
                    # Interleave sides to avoid treating sequential time drift as a value effect.
                    for sample in range(request.samples):
                        for side, session, render_request, target in (
                            (Side.BEFORE, before_session, before_request, before_samples),
                            (Side.AFTER, after_session, after_request, after_samples),
                        ):
                            inputs.verify()
                            result = capture_observation(session.render(), render_request)
                            validate_resource_identities(
                                result.resources, render_request.namespace, render_request.limits
                            )
                            inputs.verify()
                            target.append(result)
                            render_diagnostics.extend(result.diagnostics)
                            observations.append(_observation(result, side, sample))
                            if (
                                result.status != RenderStatus.SUCCESS
                                or not result.complete
                                or result.schema_version != RENDER_SCHEMA
                                or not result.fingerprint
                            ):
                                raise ImpactFailure(Diagnostic.RENDER_FAILED)
                result = compare_observations(
                    request,
                    before_trace,
                    after_trace,
                    tuple(before_samples),
                    tuple(after_samples),
                    chart_token,
                )
                inputs.verify()
            return result
        except Exception as error:
            if isinstance(error, ImpactFailure):
                diagnostic = error.diagnostic
            elif isinstance(error, RenderFailure):
                render_diagnostics.append(RenderFailure.safe_code(str(error)))
                diagnostic = (
                    Diagnostic.INPUT_CHANGED
                    if str(error) == "PREPARED_INPUT_CHANGED"
                    else Diagnostic.CONTROL_MISMATCH
                    if str(error) in ("RENDER_CONTEXT_CHANGED", "HELM_VERSION_MISMATCH")
                    else Diagnostic.RENDER_FAILED
                )
            elif isinstance(error, (OSError, ValueTraceError)):
                diagnostic = Diagnostic.INPUT_FAILED
            else:
                diagnostic = Diagnostic.FAILED
            return ImpactResult(
                Classification.INCONCLUSIVE,
                False,
                observations=tuple(observations),
                before_values_json=before_values,
                after_values_json=after_values,
                requested_samples=sample_budget,
                diagnostics=(diagnostic,),
                render_diagnostics=tuple(dict.fromkeys(render_diagnostics)),
            )
