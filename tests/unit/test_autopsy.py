"""Real Helm reductions and controlled failure cases; no mocked integration proof."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from collections import Counter
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest
import yaml

from helm_valuetrace.autopsy import AutopsyEngine, AutopsyLimits, AutopsyRequest, Outcome, Status
from helm_valuetrace.autopsy.delta import ddmin
from helm_valuetrace.autopsy.models import Phase, Reason
from helm_valuetrace.autopsy.report import report_json, safe_report
from helm_valuetrace.cli import main
from helm_valuetrace.diagnostics.identity import identified_findings
from helm_valuetrace.diagnostics.models import RuleId
from helm_valuetrace.impact import ImpactRequest
from helm_valuetrace.rendering import HelmCliRenderer, RenderRequest
from helm_valuetrace.rendering.contracts import RenderStatus
from helm_valuetrace.rendering.semantic import compare_fields

from .test_impact import HELM, MAJOR, REAL_HELM

FIXTURE = Path(__file__).parents[1] / "fixtures/autopsy"
SERVICE = RuleId.SERVICE_SELECTOR


def request(
    before="before.yaml", after="after-single.yaml", *, chart=FIXTURE, rule=SERVICE, limits=None
):
    return AutopsyRequest(
        ImpactRequest(
            RenderRequest(chart, helm_executable=HELM or "helm"),
            MAJOR,
            (FIXTURE / before,),
            (FIXTURE / after,),
        ),
        rule,
        limits or AutopsyLimits(),
    )


def configured(
    tmp_path,
    before,
    after,
    *,
    rule=SERVICE,
    expression=None,
    extra_defaults=None,
    extra_template="",
):
    if not HELM:
        pytest.skip("Installed Helm required; no downloads")
    chart = tmp_path / "private-chart"
    shutil.copytree(FIXTURE, chart)
    if extra_defaults:
        p = chart / "values.yaml"
        p.write_text(yaml.safe_dump(dict(yaml.safe_load(p.read_text()), **extra_defaults)))
    p = chart / "templates/resources.yaml"
    text = p.read_text()
    if expression:
        text = text.replace(
            "app: {{ .Values.serviceTarget | quote }}",
            "app: {{ if " + expression + " }}missing{{ else }}stable{{ end }}",
        )
    p.write_text(text + extra_template)
    paths = []
    for side, values in (("before", before), ("after", after)):
        p = tmp_path / f"private-{side}-values.yaml"
        p.write_text(yaml.safe_dump(values))
        paths.append(p)
    return AutopsyRequest(
        ImpactRequest(RenderRequest(chart, helm_executable=HELM), MAJOR, (paths[0],), (paths[1],)),
        rule,
    )


def retained_paths(result):
    return {c.path for c in result.changes if c.id in result.retained_change_refs}


class TransformRenderer:
    """Real Helm plus controlled failure injection, never integration success proof."""

    def __init__(self, transform=None):
        self.delegate = HelmCliRenderer()
        self.transform = transform or (lambda _index, _call, _request, result: result)
        self.requests = []
        self.calls = 0

    @contextlib.contextmanager
    def prepare(self, request):
        index = len(self.requests)
        self.requests.append(request)
        with self.delegate.prepare(request) as session:
            owner = self

            class Wrapped:
                calls = 0

                def render(self):
                    owner.calls += 1
                    call = self.calls
                    self.calls += 1
                    return owner.transform(index, call, request, session.render())

            yield Wrapped()


@REAL_HELM
def test_real_single_responsible_scalar_among_unrelated_changes():
    result = AutopsyEngine().analyze(request())
    assert result.status == Status.MINIMIZED_1MINIMAL and result.one_minimal
    assert result.baseline_validated and result.after_validated and result.full_set_reproduced
    assert result.independently_validated and result.original_change_count == 4
    assert retained_paths(result) == {("serviceTarget",)}
    assert result.render_calls == 30 and len(result.evaluations) == 7
    verification = next(e for e in result.evaluations if e.id == result.independent_evaluation_ref)
    assert verification.phase == Phase.VERIFY and verification.outcome == Outcome.REPRODUCES
    assert all(
        next(e for e in result.evaluations if e.id == ref).outcome == Outcome.DOES_NOT_REPRODUCE
        for ref in result.removal_evaluation_refs
    )
    with pytest.raises(FrozenInstanceError):
        result.one_minimal = False


@REAL_HELM
def test_real_two_interacting_changes_and_actual_removal_checks():
    result = AutopsyEngine().analyze(request("before-interacting.yaml", "after-interacting.yaml"))
    assert result.status == Status.MINIMIZED_1MINIMAL
    assert retained_paths(result) == {("flags", "first"), ("flags", "second")}
    assert len(result.removal_evaluation_refs) == 2
    for ref in result.removal_evaluation_refs:
        evaluation = next(e for e in result.evaluations if e.id == ref)
        assert (
            evaluation.phase == Phase.REMOVAL and evaluation.outcome == Outcome.DOES_NOT_REPRODUCE
        )
        assert len(evaluation.change_refs) == 1 and evaluation.baseline_control_ref


def test_real_no_regression_in_complete_after(tmp_path):
    req = configured(tmp_path, {}, {"replicas": 2, "image": "nginx:1.28"})
    result = AutopsyEngine().analyze(req)
    assert result.status == Status.NO_REGRESSION_TO_ISOLATE and not result.one_minimal
    assert result.render_calls == 6 and not result.evaluations


@REAL_HELM
def test_full_change_replay_missing_target_is_not_reproduced():
    adapter = TransformRenderer()

    def transform(index, _call, _req, result):
        if index < 2:
            return result
        resources = tuple(
            replace(
                r,
                manifest=dict(
                    r.manifest, spec=dict(r.manifest["spec"], selector={"app": "stable"})
                ),
            )
            if r.identity.kind == "Service"
            else r
            for r in result.resources
        )
        return replace(
            result,
            resources=resources,
            fingerprint=adapter.delegate.semantics.fingerprint(resources),
        )

    adapter.transform = transform
    result = AutopsyEngine(adapter).analyze(request())
    assert result.status == Status.NOT_REPRODUCED and not result.one_minimal
    assert result.initial_diagnostic.findings and not result.full_set_reproduced
    assert result.evaluations[-1].outcome == Outcome.DOES_NOT_REPRODUCE


def test_real_multiple_same_rule_findings_are_ambiguous(tmp_path):
    extra = """---
apiVersion: v1
kind: Service
metadata: {name: second-service}
spec:
  selector: {app: {{ .Values.serviceTarget | quote }}}
  ports: [{port: 80}]
"""
    req = configured(tmp_path, {}, {"serviceTarget": "missing"}, extra_template=extra)
    result = AutopsyEngine().analyze(req)
    assert result.status == Status.INCONCLUSIVE and result.diagnostics == (Reason.TARGET,)
    assert result.target is None and not result.evaluations


def test_real_different_finding_on_same_rule_cannot_satisfy_target(tmp_path):
    extra = """---
apiVersion: v1
kind: Service
metadata: {name: other-service}
spec:
  selector:
    app: {{ if and .Values.flags.first (not .Values.flags.second) }}missing{{ else }}stable{{ end }}
  ports: [{port: 80}]
"""
    req = configured(
        tmp_path,
        {},
        {"flags": {"first": True, "second": True}},
        expression="and .Values.flags.first .Values.flags.second",
        extra_template=extra,
    )
    result = AutopsyEngine().analyze(req)
    assert result.status == Status.MINIMIZED_1MINIMAL and len(result.retained_change_refs) == 2
    different = [
        e
        for e in result.evaluations
        if e.diagnostic
        and any(
            k != result.target and k.rule_id == SERVICE
            for k, _f in identified_findings(e.diagnostic)
        )
    ]
    assert different and all(e.outcome == Outcome.DOES_NOT_REPRODUCE for e in different)


@REAL_HELM
def test_different_rule_warning_cannot_satisfy_service_target():
    result = AutopsyEngine().analyze(request())
    assert result.status == Status.MINIMIZED_1MINIMAL
    for evaluation in result.evaluations:
        if evaluation.diagnostic and all(
            f.rule_id != SERVICE for f in evaluation.diagnostic.findings
        ):
            assert evaluation.outcome == Outcome.DOES_NOT_REPRODUCE


def test_ddmin_uses_subsets_and_complements_with_no_monotonic_assumption():
    calls = []

    def evaluate(subset, phase):
        score = Outcome.REPRODUCES if 0 in subset and 2 in subset else Outcome.DOES_NOT_REPRODUCE
        calls.append((subset, phase, score))
        return score

    assert ddmin((0, 1, 2, 3), evaluate) == (0, 2)
    assert any(
        phase == Phase.COMPLEMENT and score == Outcome.REPRODUCES for _subset, phase, score in calls
    )


def test_real_non_monotonic_changes_do_not_require_one_cause(tmp_path):
    expression = (
        "or (and .Values.flags.first .Values.flags.second .Values.third) "
        "(and .Values.flags.first (not .Values.flags.second) (not .Values.third))"
    )
    req = configured(
        tmp_path,
        {},
        {"flags": {"first": True, "second": True}, "third": True},
        expression=expression,
        extra_defaults={"third": False},
    )
    result = AutopsyEngine().analyze(req)
    assert result.status == Status.MINIMIZED_1MINIMAL and retained_paths(result) == {
        ("flags", "first")
    }
    after = req.impact.after_values[0]
    after.write_text("flags: {first: true, second: true}\nthird: false\n")
    second = AutopsyEngine().analyze(req)
    assert second.status == Status.NO_REGRESSION_TO_ISOLATE


@pytest.mark.parametrize("maximum,retained", [(2, 4), (6, 1)])
@REAL_HELM
def test_evaluation_budget_preserves_best_verified_reduction(maximum, retained):
    result = AutopsyEngine().analyze(request(limits=AutopsyLimits(max_evaluations=maximum)))
    assert result.status == Status.REDUCED_NOT_PROVEN_MINIMAL and result.full_set_reproduced
    assert len(result.retained_change_refs) == retained and not result.one_minimal
    assert result.budget_exhausted and result.best_evaluation_ref


def test_budget_during_removal_cannot_claim_minimality(tmp_path):
    req = configured(
        tmp_path,
        {"scenario": "interacting"},
        {"scenario": "interacting", "flags": {"first": True, "second": True}},
    )
    req = replace(req, limits=AutopsyLimits(max_evaluations=6))
    result = AutopsyEngine().analyze(req)
    assert result.status == Status.REDUCED_NOT_PROVEN_MINIMAL and result.independently_validated
    assert not result.one_minimal and len(result.removal_evaluation_refs) == 1


def test_inconclusive_removal_render_is_never_regression_proof(tmp_path):
    req = configured(
        tmp_path,
        {"scenario": "interacting"},
        {"scenario": "interacting", "flags": {"first": True, "second": True}},
    )

    def transform(index, _call, render, result):
        if index >= 2 and len(json.loads(render.values_files[-1].read_text())["flags"]) == 1:
            return replace(result, status=RenderStatus.FAILED, diagnostics=("private-stderr",))
        return result

    result = AutopsyEngine(TransformRenderer(transform)).analyze(req)
    assert result.status == Status.REDUCED_NOT_PROVEN_MINIMAL and not result.one_minimal
    assert any(e.outcome == Outcome.INCONCLUSIVE for e in result.evaluations)
    assert "private-stderr" not in report_json(result).decode()


@pytest.mark.parametrize("side", ["before", "after"])
def test_real_nondeterministic_endpoints_are_inconclusive(tmp_path, side):
    before = {"scenario": "unreliable"} if side == "before" else {}
    after = {"serviceTarget": "missing", "scenario": "unreliable"}
    result = AutopsyEngine().analyze(configured(tmp_path, before, after))
    assert result.status == Status.INCONCLUSIVE and not result.one_minimal
    assert not result.after_validated
    if side == "before":
        assert not result.baseline_validated


@pytest.mark.parametrize(
    "before,after,defaults",
    [
        ({}, {"serviceTarget": None}, None),
        ({}, {"replicas": [1, 2]}, None),
        ({"items": [1]}, {"items": [2]}, {"items": [1]}),
        ({"unknown": "old"}, {"unknown": "new"}, None),
        ({}, {"newLeaf": "added"}, None),
        ({"literal.dot": "old"}, {"literal.dot": "new"}, {"literal.dot": "old"}),
    ],
)
def test_unsupported_effective_transitions_are_not_silently_dropped(
    tmp_path, before, after, defaults
):
    result = AutopsyEngine().analyze(configured(tmp_path, before, after, extra_defaults=defaults))
    assert result.status == Status.INCONCLUSIVE and result.diagnostics == (Reason.UNSUPPORTED,)
    assert result.original_change_count and not result.full_set_reproduced


def test_real_scalar_types_precedence_and_unrelated_values_are_preserved(tmp_path):
    req = configured(
        tmp_path,
        {},
        {
            "serviceTarget": "missing",
            "replicas": 2,
            "weight": 2.5,
            "note": "new",
            "unrelated": True,
        },
        extra_defaults={"weight": 1.25, "note": "old", "unrelated": False},
    )
    base = tmp_path / "base.yaml"
    base.write_text("replicas: 9\nserviceTarget: stable\n")
    req.impact.before_values[0].write_text("replicas: 1\n")
    req = replace(req, impact=replace(req.impact, before_values=(base, *req.impact.before_values)))
    result = AutopsyEngine().analyze(req)
    assert result.status == Status.MINIMIZED_1MINIMAL
    assert retained_paths(result) == {("serviceTarget",)}
    values = {c.path: json.loads(c.after_json) for c in result.changes}
    assert type(values[("replicas",)]) is int and type(values[("weight",)]) is float
    assert type(values[("unrelated",)]) is bool and type(values[("note",)]) is str
    paths = {c.id: c.path for c in result.changes}
    for evaluation in result.evaluations:
        if evaluation.impact and evaluation.outcome != Outcome.INCONCLUSIVE:
            left = json.loads(evaluation.impact.before_values_json)
            right = json.loads(evaluation.impact.after_values_json)
            assert {f.path for f in compare_fields(left, right)} == {
                paths[ref] for ref in evaluation.change_refs
            }


@REAL_HELM
def test_deterministic_ordering_cache_reuse_and_single_prepared_baseline():
    adapter = TransformRenderer()
    first = AutopsyEngine(adapter).analyze(request())
    second = AutopsyEngine().analyze(request())
    assert first.status == Status.MINIMIZED_1MINIMAL
    assert report_json(first) == report_json(second) and first.cache_hits > 0
    assert adapter.calls == first.render_calls
    assert len(adapter.requests) == 2 + sum(bool(e.change_refs) for e in first.evaluations)
    assert first.render_calls == 6 + 4 * sum(bool(e.change_refs) for e in first.evaluations)


def test_real_secret_rule_and_confidentiality_in_json_terminal_and_errors(tmp_path, capsys):
    before = {"useSecret": True, "configText": "private-before-value"}
    after = {"useSecret": True, "configText": "private-after-value", "replicas": 3}
    req = configured(tmp_path, before, after, rule=RuleId.ENV_REFRESH)
    result = AutopsyEngine().analyze(req)
    assert result.status == Status.MINIMIZED_1MINIMAL and retained_paths(result) == {
        ("configText",)
    }
    public = report_json(result).decode() + repr(result)
    for sensitive in (
        "private-before-value",
        "private-after-value",
        str(tmp_path),
        "application-config",
        base64.b64encode(b"private-after-value").decode(),
    ):
        assert sensitive not in public
    args = [
        "autopsy",
        str(req.impact.render.chart),
        "--before-values",
        str(req.impact.before_values[0]),
        "--after-values",
        str(req.impact.after_values[0]),
        "--rule",
        req.rule.value,
        "--helm-major-version",
        str(MAJOR),
    ]
    assert main(args) == 0
    assert "private-" not in capsys.readouterr().out
    (req.impact.render.chart / "templates/resources.yaml").write_text(
        '{{ fail "private-helm-credential" }}'
    )
    assert main([*args, "-o", "json"]) == 3
    assert "private-" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "limits,reason",
    [
        (AutopsyLimits(max_changes=1), Reason.CHANGES),
        (AutopsyLimits(max_renders=5), Reason.RENDERS),
        (AutopsyLimits(max_evidence_bytes=1), Reason.EVIDENCE),
    ],
)
@REAL_HELM
def test_change_render_and_memory_budgets(limits, reason):
    result = AutopsyEngine().analyze(request(limits=limits))
    assert result.status == Status.INCONCLUSIVE and not result.one_minimal
    assert result.diagnostics == (reason,)


@REAL_HELM
def test_budget_after_full_reproduction_keeps_best_without_minimality():
    result = AutopsyEngine().analyze(request(limits=AutopsyLimits(max_renders=10)))
    assert result.status == Status.REDUCED_NOT_PROVEN_MINIMAL and result.full_set_reproduced
    assert result.retained_change_refs and not result.one_minimal and result.render_calls == 10


@REAL_HELM
def test_invalid_or_changed_controls_are_inconclusive():
    def transform(index, _call, _request, result):
        return (
            replace(result, context=dict(result.context, namespace="private-other"))
            if index == 1
            else result
        )

    result = AutopsyEngine(TransformRenderer(transform)).analyze(request())
    assert result.status == Status.INCONCLUSIVE and result.diagnostics == (Reason.CONTROL,)
    assert "private-other" not in report_json(result).decode()


@REAL_HELM
def test_contradictory_fresh_subset_outcome_invalidates_minimality():
    adapter = TransformRenderer()
    seen = Counter()
    indices = {}

    def transform(index, _call, render, result):
        if index < 2:
            return result
        if index not in indices:
            payload = render.values_files[-1].read_bytes()
            seen[payload] += 1
            indices[index] = (payload, seen[payload])
        payload, count = indices[index]
        if json.loads(payload) == {"serviceTarget": "missing"} and count >= 2:
            resources = tuple(
                replace(
                    r,
                    manifest=dict(
                        r.manifest, spec=dict(r.manifest["spec"], selector={"app": "stable"})
                    ),
                )
                if r.identity.kind == "Service"
                else r
                for r in result.resources
            )
            return replace(
                result,
                resources=resources,
                fingerprint=adapter.delegate.semantics.fingerprint(resources),
            )
        return result

    adapter.transform = transform
    result = AutopsyEngine(adapter).analyze(request())
    assert result.status == Status.INCONCLUSIVE and not result.one_minimal
    assert result.diagnostics == (Reason.INCONSISTENT,)


def test_api_imports_without_cli():
    code = (
        "import sys; from helm_valuetrace.autopsy import AutopsyEngine; "
        "assert 'helm_valuetrace.cli' not in sys.modules"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=dict(os.environ, PYTHONPATH="src"),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


@REAL_HELM
def test_cli_json_exit_codes_and_real_plugin_dispatch(tmp_path, capsys):
    args = [
        "autopsy",
        str(FIXTURE),
        "--before-values",
        str(FIXTURE / "before.yaml"),
        "--after-values",
        str(FIXTURE / "after-single.yaml"),
        "--rule",
        SERVICE.value,
        "--helm-major-version",
        str(MAJOR),
    ]
    assert main([*args, "-o", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["one_minimal"] is True
    assert main([*args, "--max-evaluations", "2", "-o", "json"]) == 2
    assert json.loads(capsys.readouterr().out)["one_minimal"] is False
    assert main([*args, "--rule", "private-invalid-rule"]) == 1
    assert "private-" not in capsys.readouterr().err
    plugin = tmp_path / "plugins/valuetrace"
    (plugin / "bin").mkdir(parents=True)
    repo = Path(__file__).parents[2]
    shutil.copyfile(repo / "plugin.yaml", plugin / "plugin.yaml")
    shutil.copyfile(repo / "bin/valuetrace", plugin / "bin/valuetrace")
    (plugin / "bin/valuetrace").chmod(0o700)
    (plugin / "src").symlink_to(repo / "src", target_is_directory=True)
    proc = subprocess.run(
        [HELM, "valuetrace", *args, "-o", "json"],
        env=dict(os.environ, HELM_PLUGINS=str(plugin.parent)),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["status"] == "MINIMIZED_1MINIMAL"


@REAL_HELM
def test_deadline_during_subset_retains_an_inconclusive_attempt_in_ledger():
    now = 0.0

    def transform(index, _call, _request, result):
        nonlocal now
        if index >= 2:
            now = 2.0
        return result

    result = AutopsyEngine(TransformRenderer(transform), clock=lambda: now).analyze(
        request(limits=AutopsyLimits(total_seconds=1))
    )
    assert result.status == Status.INCONCLUSIVE and result.diagnostics == (Reason.TIME,)
    assert result.render_calls == 7
    assert len(result.evaluations) == 2
    assert result.evaluations[-1].outcome == Outcome.INCONCLUSIVE
    assert result.evaluations[-1].phase == Phase.FULL_REPLAY


@pytest.mark.parametrize("tamper", ["chart", "overlay"])
@REAL_HELM
def test_tampered_captured_inputs_are_global_failures_and_cleanup_runs(tamper):
    def transform(index, _call, render, result):
        if index >= 2:
            path = render.chart / "values.yaml" if tamper == "chart" else render.values_files[-1]
            path.write_text("private-tampering: true\n")
        return result

    adapter = TransformRenderer(transform)
    result = AutopsyEngine(adapter).analyze(request())
    assert result.status == Status.INCONCLUSIVE and not result.one_minimal
    assert result.diagnostics == (Reason.INPUT_CHANGED,)
    assert not adapter.requests[0].chart.exists()
    assert not adapter.requests[2].values_files[-1].exists()


@pytest.mark.parametrize("fault", ["object", "schema", "incomplete", "duplicate"])
@REAL_HELM
def test_invalid_subset_adapter_results_do_not_count_as_selected_failure(fault):
    def transform(index, _call, _render, result):
        if index < 2:
            return result
        if fault == "object":
            return object()
        if fault == "schema":
            return replace(result, schema_version="private-schema")
        if fault == "incomplete":
            return replace(result, complete=False)
        return replace(result, resources=result.resources * 2)

    result = AutopsyEngine(TransformRenderer(transform)).analyze(request())
    assert result.status == Status.INCONCLUSIVE and not result.full_set_reproduced
    assert result.evaluations[-1].outcome == Outcome.INCONCLUSIVE
    assert "private-schema" not in report_json(result).decode()


def test_private_overlays_and_source_hashes_preserved_on_failure(tmp_path):
    req = configured(tmp_path, {}, {"serviceTarget": "missing"})
    paths = [
        *req.impact.render.chart.rglob("*"),
        *req.impact.before_values,
        *req.impact.after_values,
    ]
    before = {
        str(p): (hashlib.sha256(p.read_bytes()).hexdigest(), stat.S_IMODE(p.stat().st_mode))
        for p in paths
        if p.is_file()
    }
    checked = []

    def transform(index, _call, render, result):
        if index >= 2:
            path = render.values_files[-1]
            checked.append(path)
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
            assert not path.is_relative_to(render.chart)
            return replace(result, status=RenderStatus.FAILED)
        return result

    result = AutopsyEngine(TransformRenderer(transform)).analyze(req)
    assert result.status == Status.INCONCLUSIVE and checked
    assert all(not p.exists() for p in checked)
    assert before == {
        str(p): (hashlib.sha256(p.read_bytes()).hexdigest(), stat.S_IMODE(p.stat().st_mode))
        for p in paths
        if p.is_file()
    }


@REAL_HELM
def test_ambiguous_scalar_provenance_is_not_omitted(monkeypatch):
    from helm_valuetrace.autopsy import engine

    original = engine.resolve_configurations

    def altered(*args, **kwargs):
        traces = original(*args, **kwargs)
        contributors = traces[0].history.contributors[("serviceTarget",)]
        contributors.append(replace(contributors[0], source="private-ambiguous-source"))
        return traces

    monkeypatch.setattr(engine, "resolve_configurations", altered)
    result = AutopsyEngine().analyze(request())
    assert result.status == Status.INCONCLUSIVE and result.diagnostics == (Reason.PROVENANCE,)
    assert result.original_change_count == 4 and not result.full_set_reproduced


def test_many_manifest_fields_keep_private_evidence_and_bound_public_reference_display(tmp_path):
    req = configured(tmp_path, {}, {"configText": "private-updated"}, rule=RuleId.ENV_REFRESH)
    p = req.impact.render.chart / "templates/resources.yaml"
    additional = "\n".join(
        f"  dynamic-key-{i}: {{{{ .Values.configText | quote }}}}" for i in range(100)
    )
    p.write_text(
        p.read_text().replace(
            "\n---\napiVersion: apps/v1", "\n" + additional + "\n---\napiVersion: apps/v1", 1
        )
    )
    result = AutopsyEngine().analyze(req)
    assert result.status == Status.MINIMIZED_1MINIMAL
    public = safe_report(result)
    displayed = next(e for e in public["evaluations"] if e["phase"] == Phase.FULL_REPLAY.value)
    assert displayed["semantic_field_change_count"] == 101
    assert len(displayed["semantic_field_change_refs"]) == 64
    assert displayed["field_reference_display_complete"] is False
    assert "dynamic-key-" not in report_json(result).decode()
