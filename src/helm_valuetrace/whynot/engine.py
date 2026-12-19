"""Bounded single-Boolean experiments over one captured, reusable baseline."""

from __future__ import annotations

import json
import math
import os
import tempfile
import time
from dataclasses import replace
from pathlib import Path

from helm_valuetrace.exceptions import ValueTraceError
from helm_valuetrace.impact.controlled import resolve_configurations, validate_controls
from helm_valuetrace.impact.graph import ImpactFailure, build_graph
from helm_valuetrace.impact.models import Diagnostic, GraphLimits, ResourceObservation
from helm_valuetrace.rendering.budgets import EvidenceBudget
from helm_valuetrace.rendering.contracts import (
    SCHEMA_VERSION as RENDER_SCHEMA,
)
from helm_valuetrace.rendering.contracts import (
    CheckStatus,
    RenderAdapter,
    RenderFailure,
    RenderStatus,
)
from helm_valuetrace.rendering.execution import execute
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

from .candidates import discover, overlay
from .goal import goal_matches, validate_goal
from .models import (
    ExperimentObservation,
    ExperimentResult,
    ExperimentStatus,
    GoalSpec,
    Reason,
    Status,
    VerifiedWitness,
    WhyNotRequest,
    WhyNotResult,
)


class ExperimentFailure(Exception):
    def __init__(self, reason: Reason):
        self.reason = reason
        super().__init__(reason.value)


class _EvidenceBudget(EvidenceBudget):
    def __init__(self, maximum):
        super().__init__(maximum, lambda: ExperimentFailure(Reason.EVIDENCE))


def _validate(request):
    try:
        validate_goal(request.goal)
    except ValueError:
        raise ExperimentFailure(Reason.REQUEST) from None
    limits = request.limits
    if (
        type(request.helm_major_version) is not int
        or request.helm_major_version not in (3, 4)
        or type(request.samples) is not int
        or not 2 <= request.samples <= 5
        or request.render.overrides
        or len(request.render.values_files) > 32
        or len(request.candidate_paths) > 32
    ):
        raise ExperimentFailure(Reason.REQUEST)
    for value, ceiling in (
        (limits.max_candidates, 32),
        (limits.max_renders, 200),
        (limits.max_evidence_bytes, 64 * 1024 * 1024),
    ):
        if type(value) is not int or not 0 < value <= ceiling:
            raise ExperimentFailure(Reason.REQUEST)
    if (
        type(limits.total_seconds) not in (int, float)
        or not math.isfinite(limits.total_seconds)
        or not 0 < limits.total_seconds <= 300
    ):
        raise ExperimentFailure(Reason.REQUEST)


class WhyNotEngine:
    """Injected adapters must honor RenderRequest limits; the CLI has deadline-clipped execution."""

    def __init__(self, renderer: RenderAdapter | None = None, *, clock=time.monotonic):
        self.renderer = renderer
        self.clock = clock

    def analyze(self, request: WhyNotRequest) -> WhyNotResult:
        goal = (
            request.goal
            if isinstance(request, WhyNotRequest) and isinstance(request.goal, GoalSpec)
            else GoalSpec("Withheld")
        )
        baseline_validated = False
        considered = eligible = calls = 0
        candidates = experiments = exclusions = ()
        observations, witnesses, render_diagnostics = [], [], []
        budget_exhausted = False
        active = None
        active_refs = []
        try:
            request = replace(
                request,
                candidate_paths=tuple(tuple(p) for p in request.candidate_paths),
                render=replace(
                    request.render,
                    values_files=tuple(request.render.values_files),
                    overrides=tuple(request.render.overrides),
                    api_versions=tuple(request.render.api_versions),
                ),
            )
            _validate(request)
            deadline = self.clock() + request.limits.total_seconds
            evidence = _EvidenceBudget(request.limits.max_evidence_bytes)

            def guard():
                if self.clock() >= deadline:
                    raise ExperimentFailure(Reason.TIME)

            def deadline_executor(spec, limits):
                guard()
                remaining = deadline - self.clock()
                if remaining <= 0:
                    raise ExperimentFailure(Reason.TIME)
                return execute(
                    spec, replace(limits, timeout_seconds=min(limits.timeout_seconds, remaining))
                )

            renderer = (
                self.renderer if self.renderer is not None else HelmCliRenderer(deadline_executor)
            )
            semantics = SemanticEngine()
            with capture_inputs(
                request.render.chart, (request.render.values_files,), request.render.limits
            ) as inputs:
                guard()
                captured = inputs.configurations[0]
                (trace,) = resolve_configurations(
                    inputs.chart,
                    (captured,),
                    (request.render.values_files,),
                    request.helm_major_version,
                    str(request.render.chart / "values.yaml"),
                )
                baseline_request = replace(
                    request.render, chart=inputs.chart, values_files=captured
                )
                chart_token = semantics.token(
                    "impact-chart-v1", inputs.reader.signature((inputs.chart,))
                )

                def take(
                    session,
                    render_request,
                    phase,
                    candidate=None,
                    baseline=None,
                    extra_roots=(),
                    signature=None,
                ):
                    nonlocal calls
                    guard()
                    if calls >= request.limits.max_renders:
                        raise ExperimentFailure(Reason.RENDERS)
                    inputs.verify()
                    if extra_roots and inputs.reader.signature(extra_roots) != signature:
                        raise ExperimentFailure(Reason.INPUT_CHANGED)
                    calls += 1
                    result = capture_observation(session.render(), render_request)
                    guard()
                    inputs.verify()
                    if extra_roots and inputs.reader.signature(extra_roots) != signature:
                        raise ExperimentFailure(Reason.INPUT_CHANGED)
                    render_diagnostics.extend(result.diagnostics)
                    if (
                        result.status != RenderStatus.SUCCESS
                        or not result.complete
                        or result.schema_version != RENDER_SCHEMA
                        or not result.fingerprint
                    ):
                        raise ExperimentFailure(Reason.RENDER)
                    validate_resource_identities(
                        result.resources, render_request.namespace, render_request.limits
                    )
                    try:
                        validate_controls(
                            render_request, request.helm_major_version, baseline or result, result
                        )
                    except ImpactFailure:
                        raise ExperimentFailure(Reason.CONTROL) from None
                    try:
                        matches = goal_matches(request.goal, result.resources)
                    except ValueError:
                        raise ExperimentFailure(Reason.IDENTITY) from None
                    observation = ExperimentObservation(
                        f"observation-{len(observations) + 1:06d}",
                        phase,
                        candidate.id if candidate else None,
                        matches,
                        tuple(
                            ResourceObservation(r.identity, canonical(r.manifest))
                            for r in result.resources
                        ),
                        result.helm_version,
                        canonical(result.context),
                    )
                    evidence.charge(observation)
                    observations.append(observation)
                    return result, observation.id

                def stable(render_request, samples, reason):
                    check = check_observations(render_request, tuple(samples), request.samples)
                    if not check.complete or check.status != CheckStatus.NO_DIFFERENCES_OBSERVED:
                        render_diagnostics.extend(check.diagnostics)
                        raise ExperimentFailure(reason)

                with renderer.prepare(baseline_request) as baseline_session:
                    baseline_samples, baseline_refs = [], []
                    for _index in range(request.samples):
                        sample, ref = take(
                            baseline_session,
                            baseline_request,
                            "baseline",
                            baseline=baseline_samples[0] if baseline_samples else None,
                        )
                        baseline_samples.append(sample)
                        baseline_refs.append(ref)
                    stable(baseline_request, baseline_samples, Reason.UNSTABLE_BASELINE)
                    baseline = baseline_samples[0]
                    baseline_validated = True
                    already_satisfied = bool(goal_matches(goal, baseline.resources))
                    if not already_satisfied:
                        try:
                            considered, eligible, candidates, exclusions = discover(
                                inputs.chart,
                                trace,
                                request.candidate_paths,
                                request.limits.max_candidates,
                                evidence.charge,
                            )
                        except ValueError:
                            raise ExperimentFailure(Reason.SELECTION) from None
                    budget_exhausted = eligible > len(candidates)
                    for candidate in candidates:
                        guard()
                        if request.limits.max_renders - calls < request.samples + 1:
                            raise ExperimentFailure(Reason.RENDERS)
                        active, active_refs = candidate, []
                        # The overlay is outside the chart so .Files sees identical content.
                        with tempfile.TemporaryDirectory(prefix="valuetrace-whynot-") as temporary:
                            overlay_path = Path(temporary) / "candidate.values.json"
                            payload = canonical(overlay(candidate))
                            fd = os.open(
                                overlay_path,
                                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                0o600,
                            )
                            with os.fdopen(fd, "wb") as output:
                                output.write(payload)
                            roots = (overlay_path,)
                            signature = inputs.reader.signature(roots)
                            (candidate_trace,) = resolve_configurations(
                                inputs.chart,
                                ((*captured, overlay_path),),
                                ((*request.render.values_files, overlay_path),),
                                request.helm_major_version,
                                str(request.render.chart / "values.yaml"),
                            )
                            try:
                                value_changes = compare_fields(
                                    trace.values, candidate_trace.values, 2
                                )
                            except RenderFailure:
                                raise ExperimentFailure(Reason.MUTATION) from None
                            if (
                                len(value_changes) != 1
                                or value_changes[0].path != candidate.path
                                or value_changes[0].operation != "modified"
                                or type(value_changes[0].before) is not bool
                                or type(value_changes[0].after) is not bool
                                or (value_changes[0].before, value_changes[0].after)
                                != (candidate.before, candidate.after)
                            ):
                                raise ExperimentFailure(Reason.MUTATION)
                            candidate_request = replace(
                                baseline_request, values_files=(*captured, overlay_path)
                            )
                            samples = []
                            with renderer.prepare(candidate_request) as session:
                                for _index in range(request.samples):
                                    sample, ref = take(
                                        session,
                                        candidate_request,
                                        "candidate",
                                        candidate,
                                        baseline,
                                        roots,
                                        signature,
                                    )
                                    samples.append(sample)
                                    active_refs.append(ref)
                            if inputs.reader.signature(roots) != signature:
                                raise ExperimentFailure(Reason.INPUT_CHANGED)
                            stable(candidate_request, samples, Reason.UNSTABLE_CANDIDATE)
                            # One fresh baseline control reuses the prepared baseline session.
                            control, control_ref = take(
                                baseline_session,
                                baseline_request,
                                "baseline_control",
                                candidate,
                                baseline,
                            )
                            if control.fingerprint != baseline.fingerprint or compare_resources(
                                baseline.resources,
                                control.resources,
                                request.render.limits.max_changes,
                            ):
                                raise ExperimentFailure(Reason.CONTROL)
                            changes = compare_resources(
                                baseline.resources,
                                samples[0].resources,
                                request.render.limits.max_changes,
                            )
                            if bool(changes) != (baseline.fingerprint != samples[0].fingerprint):
                                raise ExperimentFailure(Reason.CONTROL)
                            succeeded = bool(goal_matches(goal, samples[0].resources))
                            experiments = (
                                *experiments,
                                ExperimentResult(
                                    f"experiment-{len(experiments) + 1:06d}",
                                    candidate.id,
                                    ExperimentStatus.GOAL_OBSERVED
                                    if succeeded
                                    else ExperimentStatus.GOAL_NOT_OBSERVED,
                                    tuple(active_refs),
                                    control_ref,
                                    len(changes),
                                ),
                            )
                            if succeeded:
                                graph = build_graph(
                                    value_changes,
                                    changes,
                                    trace,
                                    candidate_trace,
                                    baseline,
                                    samples[0],
                                    GraphLimits(),
                                    True,
                                    request.samples,
                                    chart_token,
                                )
                                evidence.charge(graph)
                                witnesses.append(
                                    VerifiedWitness(
                                        f"witness-{len(witnesses) + 1:06d}",
                                        candidate.id,
                                        tuple(active_refs),
                                        tuple(baseline_refs),
                                        control_ref,
                                        graph,
                                    )
                                )
                        active = None
                    guard()
                    inputs.verify()
                guard()
                inputs.verify()
            result = WhyNotResult(
                Status.GOAL_ALREADY_SATISFIED
                if already_satisfied
                else Status.WITNESS_FOUND
                if witnesses
                else Status.NO_WITNESS_OBSERVED,
                baseline_validated,
                goal,
                considered,
                eligible,
                candidates,
                experiments,
                tuple(witnesses),
                tuple(observations),
                calls,
                budget_exhausted,
                not budget_exhausted,
                exclusions,
            )
            from .report import safe_report

            if (
                len(json.dumps(safe_report(result), indent=2, sort_keys=True, ensure_ascii=True))
                > 1024 * 1024 - 256
            ):
                raise ExperimentFailure(Reason.EVIDENCE)
            return result
        except Exception as error:
            if isinstance(error, ExperimentFailure):
                reason = error.reason
            elif isinstance(error, RenderFailure):
                render_diagnostics.append(RenderFailure.safe_code(str(error)))
                reason = (
                    Reason.INPUT_CHANGED
                    if str(error) == "PREPARED_INPUT_CHANGED"
                    else Reason.CONTROL
                    if str(error) in ("RENDER_CONTEXT_CHANGED", "HELM_VERSION_MISMATCH")
                    else Reason.RENDER
                )
            elif isinstance(error, ImpactFailure):
                reason = (
                    Reason.DEPENDENCIES
                    if error.diagnostic == Diagnostic.DEPENDENCY_MODE_REQUIRED
                    else Reason.INPUT
                    if error.diagnostic == Diagnostic.UNSUPPORTED_CHART
                    else Reason.EVIDENCE
                )
            elif isinstance(error, (OSError, ValueTraceError)):
                reason = Reason.INPUT
            else:
                reason = Reason.FAILED
            if "deadline" in locals() and self.clock() >= deadline:
                reason = Reason.TIME
            if active is not None and (
                not experiments or experiments[-1].candidate_ref != active.id
            ):
                experiments = (
                    *experiments,
                    ExperimentResult(
                        f"experiment-{len(experiments) + 1:06d}",
                        active.id,
                        ExperimentStatus.INCONCLUSIVE,
                        tuple(active_refs),
                        diagnostics=(reason,),
                    ),
                )
            return WhyNotResult(
                Status.INCONCLUSIVE,
                baseline_validated,
                goal,
                considered,
                eligible,
                candidates,
                experiments,
                (),
                tuple(observations),
                calls,
                budget_exhausted or reason in (Reason.RENDERS, Reason.TIME, Reason.EVIDENCE),
                False,
                exclusions,
                (reason,),
                tuple(dict.fromkeys(render_diagnostics)),
            )
