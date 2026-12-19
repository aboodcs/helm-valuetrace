"""Evidence-backed reduction over one captured BEFORE configuration and diagnostic target."""

from __future__ import annotations

import math
import os
import tempfile
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from helm_valuetrace.diagnostics.engine import DiagnosticEngine
from helm_valuetrace.diagnostics.identity import identified_findings
from helm_valuetrace.diagnostics.models import RuleId
from helm_valuetrace.exceptions import ValueTraceError
from helm_valuetrace.impact.controlled import resolve_configurations, validate_controls
from helm_valuetrace.impact.engine import compare_observations
from helm_valuetrace.impact.graph import ImpactFailure
from helm_valuetrace.impact.models import Diagnostic, ResourceObservation
from helm_valuetrace.rendering.budgets import EvidenceBudget
from helm_valuetrace.rendering.contracts import SCHEMA_VERSION as RENDER_SCHEMA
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

from .changes import AutopsyFailure, capture_changes, overlay, verify_subset
from .delta import ddmin
from .models import (
    AutopsyRequest,
    AutopsyResult,
    CapturedObservation,
    Outcome,
    Phase,
    Reason,
    Status,
    SubsetEvaluation,
)

BUDGET_REASONS = {Reason.EVALUATIONS, Reason.RENDERS, Reason.TIME, Reason.EVIDENCE}
FATAL_REASONS = BUDGET_REASONS | {Reason.CONTROL, Reason.INPUT_CHANGED, Reason.INCONSISTENT}


def _validate(request):
    impact, limits = request.impact, request.limits
    if impact.local_dependencies:
        raise AutopsyFailure(Reason.DEPENDENCIES)
    if (
        not isinstance(request.rule, RuleId)
        or type(impact.helm_major_version) is not int
        or impact.helm_major_version not in (3, 4)
        or type(impact.samples) is not int
        or not 2 <= impact.samples <= 5
        or impact.render.overrides
        or impact.render.values_files
        or len(impact.before_values) + len(impact.after_values) > 32
    ):
        raise AutopsyFailure(Reason.REQUEST)
    for value, maximum in (
        (limits.max_changes, 16),
        (limits.max_evaluations, 128),
        (limits.max_renders, 512),
        (limits.max_evidence_bytes, 64 * 1024 * 1024),
    ):
        if type(value) is not int or not 0 < value <= maximum:
            raise AutopsyFailure(Reason.REQUEST)
    if (
        type(limits.total_seconds) not in (int, float)
        or not math.isfinite(limits.total_seconds)
        or not 0 < limits.total_seconds <= 300
    ):
        raise AutopsyFailure(Reason.REQUEST)


class AutopsyEngine:
    def __init__(self, renderer: RenderAdapter | None = None, *, clock=time.monotonic):
        self.renderer = renderer
        self.clock = clock

    def analyze(self, request: AutopsyRequest) -> AutopsyResult:
        rule = (
            request.rule
            if isinstance(request, AutopsyRequest) and isinstance(request.rule, RuleId)
            else RuleId.SERVICE_SELECTOR
        )
        baseline_validated = after_validated = full_reproduced = independent = False
        changes = best = ()
        original_count = None
        calls = cache_hits = 0
        observations, ledger, render_diagnostics = [], [], []
        target = initial_impact = initial_diagnostic = None
        initial_refs = ()
        best_ref = independent_ref = None
        removal_refs = []

        def result(status, reasons=(), minimal=False):
            return AutopsyResult(
                status=status,
                rule=rule,
                baseline_validated=baseline_validated,
                after_validated=after_validated,
                full_set_reproduced=full_reproduced,
                independently_validated=independent,
                one_minimal=minimal,
                original_change_count=original_count,
                changes=changes,
                retained_change_refs=tuple(changes[i].id for i in best),
                target=target,
                evaluations=tuple(ledger),
                observations=tuple(observations),
                initial_impact=initial_impact,
                initial_diagnostic=initial_diagnostic,
                initial_observation_refs=initial_refs,
                independent_evaluation_ref=independent_ref,
                best_evaluation_ref=best_ref,
                removal_evaluation_refs=tuple(removal_refs),
                render_calls=calls,
                cache_hits=cache_hits,
                budget_exhausted=any(r in BUDGET_REASONS or r == Reason.CHANGES for r in reasons),
                diagnostics=tuple(reasons),
                render_diagnostics=tuple(dict.fromkeys(render_diagnostics)),
            )

        try:
            request = replace(
                request,
                impact=replace(
                    request.impact,
                    before_values=tuple(request.impact.before_values),
                    after_values=tuple(request.impact.after_values),
                    render=replace(
                        request.impact.render,
                        values_files=tuple(request.impact.render.values_files),
                        overrides=tuple(request.impact.render.overrides),
                        api_versions=tuple(request.impact.render.api_versions),
                    ),
                ),
            )
            _validate(request)
            impact_request = request.impact
            deadline = self.clock() + request.limits.total_seconds
            evidence = EvidenceBudget(
                request.limits.max_evidence_bytes, lambda: AutopsyFailure(Reason.EVIDENCE)
            )
            diagnostics = DiagnosticEngine()
            cache = {}

            def guard():
                if self.clock() >= deadline:
                    raise AutopsyFailure(Reason.TIME)

            def deadline_executor(spec, limits):
                guard()
                remaining = deadline - self.clock()
                if remaining <= 0:
                    raise AutopsyFailure(Reason.TIME)
                return execute(
                    spec, replace(limits, timeout_seconds=min(limits.timeout_seconds, remaining))
                )

            adapter = (
                self.renderer if self.renderer is not None else HelmCliRenderer(deadline_executor)
            )
            with capture_inputs(
                impact_request.render.chart,
                (impact_request.before_values, impact_request.after_values),
                impact_request.render.limits,
            ) as inputs:
                guard()
                before_trace, after_trace = resolve_configurations(
                    inputs.chart,
                    inputs.configurations,
                    (impact_request.before_values, impact_request.after_values),
                    impact_request.helm_major_version,
                    str(impact_request.render.chart / "values.yaml"),
                )
                try:
                    fields = compare_fields(before_trace.values, after_trace.values, 256)
                except RenderFailure:
                    raise AutopsyFailure(Reason.CHANGES) from None
                original_count = len(fields)
                changes = capture_changes(
                    inputs.chart,
                    before_trace,
                    after_trace,
                    request.limits.max_changes,
                    evidence.charge,
                    fields,
                )
                before_request = replace(
                    impact_request.render, chart=inputs.chart, values_files=inputs.configurations[0]
                )
                after_request = replace(
                    impact_request.render, chart=inputs.chart, values_files=inputs.configurations[1]
                )
                chart_token = SemanticEngine().token(
                    "impact-chart-v1", inputs.reader.signature((inputs.chart,))
                )

                def take(session, render_request, phase, baseline=None, roots=(), signature=None):
                    nonlocal calls
                    guard()
                    if calls >= request.limits.max_renders:
                        raise AutopsyFailure(Reason.RENDERS)
                    inputs.verify()
                    if roots and inputs.reader.signature(roots) != signature:
                        raise AutopsyFailure(Reason.INPUT_CHANGED)
                    calls += 1
                    try:
                        sample = capture_observation(session.render(), render_request)
                    except RenderFailure as error:
                        if str(error) in ("RENDER_CONTEXT_CHANGED", "HELM_VERSION_MISMATCH"):
                            raise AutopsyFailure(Reason.CONTROL) from None
                        raise
                    guard()
                    inputs.verify()
                    if roots and inputs.reader.signature(roots) != signature:
                        raise AutopsyFailure(Reason.INPUT_CHANGED)
                    render_diagnostics.extend(sample.diagnostics)
                    if (
                        sample.status != RenderStatus.SUCCESS
                        or sample.complete is not True
                        or sample.schema_version != RENDER_SCHEMA
                        or not sample.fingerprint
                    ):
                        raise AutopsyFailure(Reason.RENDER)
                    validate_resource_identities(
                        sample.resources, render_request.namespace, render_request.limits
                    )
                    try:
                        validate_controls(
                            render_request,
                            impact_request.helm_major_version,
                            baseline or sample,
                            sample,
                        )
                    except ImpactFailure:
                        raise AutopsyFailure(Reason.CONTROL) from None
                    observed = CapturedObservation(
                        f"observation-{len(observations) + 1:06d}",
                        phase,
                        tuple(
                            ResourceObservation(r.identity, canonical(r.manifest))
                            for r in sample.resources
                        ),
                        canonical(sample.context),
                        sample.helm_version,
                    )
                    evidence.charge(observed)
                    observations.append(observed)
                    return sample, observed.id

                def stable(render_request, samples):
                    check = check_observations(
                        render_request, tuple(samples), impact_request.samples
                    )
                    render_diagnostics.extend(check.diagnostics)
                    return check.complete and check.status == CheckStatus.NO_DIFFERENCES_OBSERVED

                def compare(candidate_trace, samples):
                    return compare_observations(
                        impact_request,
                        before_trace,
                        candidate_trace,
                        tuple(before_samples),
                        tuple(samples),
                        chart_token,
                    )

                @contextmanager
                def baseline_scope():
                    try:
                        with adapter.prepare(before_request) as session:
                            yield session
                    except Exception:
                        inputs.verify()
                        raise
                    else:
                        guard()
                        inputs.verify()

                with baseline_scope() as baseline_session:
                    before_samples, after_samples, before_refs, after_refs = [], [], [], []
                    with adapter.prepare(after_request) as after_session:
                        for _index in range(impact_request.samples):
                            sample, ref = take(
                                baseline_session,
                                before_request,
                                "before",
                                before_samples[0] if before_samples else None,
                            )
                            before_samples.append(sample)
                            before_refs.append(ref)
                            sample, ref = take(
                                after_session, after_request, "after", before_samples[0]
                            )
                            after_samples.append(sample)
                            after_refs.append(ref)
                    baseline_validated, after_validated = (
                        stable(before_request, before_samples),
                        stable(after_request, after_samples),
                    )
                    if not baseline_validated or not after_validated:
                        raise AutopsyFailure(Reason.RENDER)
                    baseline = before_samples[0]
                    initial_refs = tuple(
                        ref for pair in zip(before_refs, after_refs, strict=True) for ref in pair
                    )
                    initial_impact = compare(after_trace, after_samples)
                    initial_diagnostic = diagnostics.analyze(initial_impact)
                    evidence.charge((initial_impact, initial_diagnostic))
                    if not initial_diagnostic.complete:
                        raise AutopsyFailure(Reason.DIAGNOSTIC)
                    found = [
                        (key, f)
                        for key, f in identified_findings(initial_diagnostic)
                        if key.rule_id == rule
                    ]
                    if not found:
                        return result(Status.NO_REGRESSION_TO_ISOLATE)
                    if len(found) != 1:
                        raise AutopsyFailure(Reason.TARGET)
                    target, _finding = found[0]

                    def evaluate(indices, phase, *, fresh=False):
                        nonlocal calls, cache_hits, best, best_ref
                        indices = tuple(sorted(indices))
                        if not fresh and indices in cache:
                            cache_hits += 1
                            return cache[indices]
                        guard()
                        if len(ledger) >= request.limits.max_evaluations:
                            raise AutopsyFailure(Reason.EVALUATIONS)
                        evaluation_id = f"evaluation-{len(ledger) + 1:06d}"
                        refs, control_ref = [], None
                        compared = diagnosed = None
                        reasons = ()
                        attempted = [False]

                        @contextmanager
                        def evaluation_scope():
                            try:
                                yield
                            except Exception as error:
                                if attempted[0] and not any(e.id == evaluation_id for e in ledger):
                                    reason = (
                                        error.reason
                                        if isinstance(error, AutopsyFailure)
                                        else Reason.RENDER
                                    )
                                    ledger.append(
                                        SubsetEvaluation(
                                            evaluation_id,
                                            phase,
                                            tuple(changes[i].id for i in indices),
                                            Outcome.INCONCLUSIVE,
                                            tuple(refs),
                                            control_ref,
                                            diagnostics=(reason,),
                                        )
                                    )
                                raise

                        with evaluation_scope():
                            try:
                                if not indices:
                                    attempted[0] = True
                                    compared = compare(before_trace, before_samples)
                                    refs = list(before_refs)
                                else:
                                    if (
                                        request.limits.max_renders - calls
                                        < impact_request.samples + 1
                                    ):
                                        raise AutopsyFailure(Reason.RENDERS)
                                    attempted[0] = True
                                    with tempfile.TemporaryDirectory(
                                        prefix="valuetrace-autopsy-"
                                    ) as temporary:
                                        path = Path(temporary) / "subset.values.json"
                                        fd = os.open(
                                            path,
                                            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                            0o600,
                                        )
                                        with os.fdopen(fd, "wb") as output:
                                            output.write(canonical(overlay(changes, indices)))
                                        roots = (path,)
                                        signature = inputs.reader.signature(roots)
                                        (candidate_trace,) = resolve_configurations(
                                            inputs.chart,
                                            ((*inputs.configurations[0], path),),
                                            ((*impact_request.before_values, path),),
                                            impact_request.helm_major_version,
                                            str(impact_request.render.chart / "values.yaml"),
                                        )
                                        verify_subset(
                                            before_trace, candidate_trace, changes, indices
                                        )
                                        candidate_request = replace(
                                            before_request,
                                            values_files=(*inputs.configurations[0], path),
                                        )
                                        samples = []
                                        with adapter.prepare(candidate_request) as session:
                                            for _index in range(impact_request.samples):
                                                sample, ref = take(
                                                    session,
                                                    candidate_request,
                                                    phase.value,
                                                    baseline,
                                                    roots,
                                                    signature,
                                                )
                                                samples.append(sample)
                                                refs.append(ref)
                                        if inputs.reader.signature(roots) != signature:
                                            raise AutopsyFailure(Reason.INPUT_CHANGED)
                                        control, control_ref = take(
                                            baseline_session,
                                            before_request,
                                            "baseline_control",
                                            baseline,
                                        )
                                        if (
                                            control.fingerprint != baseline.fingerprint
                                            or compare_resources(
                                                baseline.resources,
                                                control.resources,
                                                impact_request.render.limits.max_changes,
                                            )
                                        ):
                                            raise AutopsyFailure(Reason.CONTROL)
                                        compared = compare(candidate_trace, samples)
                                diagnosed = diagnostics.analyze(compared)
                                if not diagnosed.complete:
                                    raise AutopsyFailure(Reason.DIAGNOSTIC)
                                keys = {key for key, _f in identified_findings(diagnosed)}
                                score = (
                                    Outcome.REPRODUCES
                                    if target in keys
                                    else Outcome.DOES_NOT_REPRODUCE
                                )
                                if (
                                    phase == Phase.FULL_REPLAY
                                    and score == Outcome.REPRODUCES
                                    and (
                                        canonical(candidate_trace.values)
                                        != canonical(after_trace.values)
                                        or compare_resources(
                                            after_samples[0].resources,
                                            samples[0].resources,
                                            impact_request.render.limits.max_changes,
                                        )
                                    )
                                ):
                                    raise AutopsyFailure(Reason.REPLAY)
                            except AutopsyFailure as failure:
                                if failure.reason in FATAL_REASONS:
                                    raise
                                score, reasons = Outcome.INCONCLUSIVE, (failure.reason,)
                            except (RenderFailure, ImpactFailure, OSError, ValueTraceError):
                                score, reasons = Outcome.INCONCLUSIVE, (Reason.RENDER,)
                            guard()
                            inputs.verify()
                            recorded = SubsetEvaluation(
                                evaluation_id,
                                phase,
                                tuple(changes[i].id for i in indices),
                                score,
                                tuple(refs),
                                control_ref,
                                compared,
                                diagnosed,
                                reasons,
                            )
                            evidence.charge(recorded)
                            ledger.append(recorded)
                            previous = cache.get(indices)
                            if (
                                previous is not None
                                and previous.outcome != Outcome.INCONCLUSIVE
                                and score != Outcome.INCONCLUSIVE
                                and previous.outcome != score
                            ):
                                raise AutopsyFailure(Reason.INCONSISTENT)
                            cache[indices] = recorded
                            if score == Outcome.REPRODUCES and (
                                best_ref is None or len(indices) < len(best)
                            ):
                                best, best_ref = indices, evaluation_id
                            return recorded

                    empty = evaluate((), Phase.EMPTY)
                    if empty.outcome != Outcome.DOES_NOT_REPRODUCE:
                        raise AutopsyFailure(Reason.EMPTY)
                    full = tuple(range(len(changes)))
                    full_result = evaluate(full, Phase.FULL_REPLAY)
                    if full_result.outcome == Outcome.DOES_NOT_REPRODUCE:
                        return result(Status.NOT_REPRODUCED)
                    if full_result.outcome != Outcome.REPRODUCES:
                        raise AutopsyFailure(
                            full_result.diagnostics[0] if full_result.diagnostics else Reason.REPLAY
                        )
                    full_reproduced = True
                    reduced = ddmin(full, lambda subset, phase: evaluate(subset, phase).outcome)
                    while True:
                        verified = evaluate(reduced, Phase.VERIFY, fresh=True)
                        independent_ref = verified.id
                        if verified.outcome != Outcome.REPRODUCES:
                            raise AutopsyFailure(Reason.VERIFY)
                        independent = True
                        removal_refs = []
                        unknown = False
                        smaller = None
                        for index in reduced:
                            subset = tuple(i for i in reduced if i != index)
                            removal = evaluate(subset, Phase.REMOVAL, fresh=bool(subset))
                            removal_refs.append(removal.id)
                            if removal.outcome == Outcome.REPRODUCES:
                                smaller = subset
                                break
                            unknown |= removal.outcome == Outcome.INCONCLUSIVE
                        if smaller is None:
                            final_status = (
                                Status.REDUCED_NOT_PROVEN_MINIMAL
                                if unknown
                                else Status.MINIMIZED_1MINIMAL
                            )
                            break
                        reduced = smaller
                        independent = False
                    guard()
                    inputs.verify()
                guard()
                inputs.verify()
            return result(final_status, minimal=not unknown)
        except Exception as error:
            if isinstance(error, AutopsyFailure):
                reason = error.reason
            elif isinstance(error, (OSError, ValueTraceError)):
                reason = Reason.INPUT
            elif isinstance(error, RenderFailure):
                render_diagnostics.append(RenderFailure.safe_code(str(error)))
                reason = (
                    Reason.INPUT_CHANGED
                    if str(error) == "PREPARED_INPUT_CHANGED"
                    else Reason.RENDER
                )
            elif isinstance(error, ImpactFailure):
                reason = (
                    Reason.DEPENDENCIES
                    if error.diagnostic == Diagnostic.DEPENDENCY_MODE_REQUIRED
                    else Reason.RENDER
                )
            else:
                reason = Reason.FAILED
            if (
                isinstance(error, RenderFailure)
                and str(error) == "EXECUTION_TIMEOUT"
                and "deadline" in locals()
                and self.clock() >= deadline
            ):
                reason = Reason.TIME
            status = (
                Status.REDUCED_NOT_PROVEN_MINIMAL
                if reason in BUDGET_REASONS and full_reproduced
                else Status.INCONCLUSIVE
            )
            return result(status, (reason,))
