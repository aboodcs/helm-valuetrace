"""Real offline Helm witnesses, negative controls and injected failure boundaries."""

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
import time
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest
import yaml

from helm_valuetrace.cli import main
from helm_valuetrace.impact.models import EdgeKind
from helm_valuetrace.rendering import HelmCliRenderer, RenderRequest
from helm_valuetrace.rendering.contracts import RenderStatus
from helm_valuetrace.whynot import GoalSpec, SearchLimits, Status, WhyNotEngine, WhyNotRequest
from helm_valuetrace.whynot.export import ExportFailure, export_witnesses
from helm_valuetrace.whynot.models import Exclusion, ExperimentStatus, Reason
from helm_valuetrace.whynot.report import safe_report

from .test_impact import HELM, MAJOR, REAL_HELM, AdapterDouble

FIXTURE = Path(__file__).parents[1] / "fixtures/whynot"


def request(chart=FIXTURE, goal="Ingress", **options):
    return WhyNotRequest(
        RenderRequest(chart, helm_executable=HELM or "helm"), MAJOR, GoalSpec(goal), **options
    )


def double_request(**options):
    return replace(request(**options), helm_major_version=4)


def write_chart(tmp_path, values, condition=".Values.active", kind="Ingress", extra=""):
    if not HELM:
        pytest.skip("Installed Helm required; no downloads")
    chart = tmp_path / "private-chart"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: experiments\nversion: 0.1.0\n")
    (chart / "values.yaml").write_text(yaml.safe_dump(values))
    target = (
        "apiVersion: networking.k8s.io/v1\nkind: Ingress\nmetadata: {name: private-route}\n"
        "spec:\n  rules:\n    - http:\n        paths:\n          - path: /\n"
        "            pathType: Prefix\n            backend:\n              service:\n"
        "                name: application\n                port: {number: 80}\n"
        if kind == "Ingress"
        else "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: private-config}\n"
        "data: {state: enabled}\n"
    )
    (chart / "templates/resources.yaml").write_text(
        "apiVersion: v1\nkind: Service\nmetadata:\n  name: application\n"
        + extra
        + "spec:\n  selector: {app: example}\n  ports: [{port: 80}]\n"
        + "{{ if "
        + condition
        + " }}\n---\n"
        + target
        + "{{ end }}\n"
    )
    return chart


def tree_hashes(root):
    return {
        str(p.relative_to(root)): (
            hashlib.sha256(p.read_bytes()).hexdigest(),
            stat.S_IMODE(p.stat().st_mode),
        )
        for p in root.rglob("*")
        if p.is_file()
    }


@REAL_HELM
def test_real_ingress_witness_has_single_change_provenance_and_reused_baseline():
    req = replace(
        request(), render=replace(request().render, values_files=(FIXTURE / "production.yaml",))
    )
    before = tree_hashes(FIXTURE)
    result = WhyNotEngine().analyze(req)
    assert result.status == Status.WITNESS_FOUND and result.baseline_validated
    assert len(result.witnesses) == 1 and len(result.experiments) == 2
    assert result.render_calls == 3 + 4 * 2
    assert len([o for o in result.observations if o.phase == "baseline"]) == 3
    witness = result.witnesses[0]
    candidate = next(c for c in result.candidates if c.id == witness.candidate_ref)
    assert (
        candidate.path == ("route", "publish")
        and candidate.before is False
        and candidate.after is True
    )
    assert candidate.provenance.winner.source == str(FIXTURE / "production.yaml")
    assert len(witness.graph.values) == 1 and witness.graph.values[0].path == candidate.path
    assert any(e.kind == EdgeKind.VALUE_IMPACT_VERIFIED for e in witness.graph.edges)
    assert all(o.context_json == result.observations[0].context_json for o in result.observations)
    assert len(witness.observation_refs) == 3 and witness.baseline_control_ref
    assert tree_hashes(FIXTURE) == before
    with pytest.raises(FrozenInstanceError):
        candidate.after = False


@pytest.mark.parametrize(
    "values,condition,kind,path",
    [
        ({"makePublic": False}, ".Values.makePublic", "Ingress", ("makePublic",)),
        (
            {"features": {"expose": False}},
            ".Values.features.expose",
            "ConfigMap",
            ("features", "expose"),
        ),
        ({"blocking": True}, "not .Values.blocking", "Ingress", ("blocking",)),
    ],
)
def test_real_different_keys_kinds_and_true_to_false(tmp_path, values, condition, kind, path):
    chart = write_chart(tmp_path, values, condition, kind)
    result = WhyNotEngine().analyze(request(chart, kind))
    assert result.status == Status.WITNESS_FOUND
    assert len(result.witnesses) == 1 and result.candidates[0].path == path
    assert result.candidates[0].after is not result.candidates[0].before


def test_real_goal_already_satisfied_only_validates_baseline(tmp_path):
    chart = write_chart(tmp_path, {"active": True})
    result = WhyNotEngine().analyze(request(chart))
    assert result.status == Status.GOAL_ALREADY_SATISFIED and result.baseline_validated
    assert result.render_calls == 3 and not result.experiments and not result.witnesses


@REAL_HELM
def test_real_no_effect_candidate_and_no_witness_are_bounded_observations():
    result = WhyNotEngine().analyze(request(candidate_paths=(("quiet",),)))
    assert result.status == Status.NO_WITNESS_OBSERVED and result.baseline_validated
    assert len(result.experiments) == 1 and result.experiments[0].semantic_resource_changes == 0
    assert result.render_calls == 7 and not result.witnesses
    assert any("only the eligible candidates" in text for text in result.limitations)


def test_real_multiple_eligible_candidates_one_witness_and_static_ranking(tmp_path):
    chart = write_chart(tmp_path, {"aUnused": False, "active": False, "other": True})
    result = WhyNotEngine().analyze(request(chart))
    assert result.status == Status.WITNESS_FOUND
    assert len(result.candidates) == len(result.experiments) == 3
    assert (
        result.candidates[0].path == ("active",)
        and result.candidates[0].template_reference_observed
    )
    assert len(result.witnesses) == 1 and result.render_calls == 15


def test_real_independently_successful_witnesses_are_not_combined(tmp_path):
    chart = write_chart(
        tmp_path, {"first": False, "second": False}, "or .Values.first .Values.second"
    )
    result = WhyNotEngine().analyze(request(chart))
    assert result.status == Status.WITNESS_FOUND and len(result.witnesses) == 2
    for witness in result.witnesses:
        assert len(witness.graph.values) == 1
    assert {w.graph.values[0].path for w in result.witnesses} == {("first",), ("second",)}


def test_real_candidate_budget_exhaustion_is_not_impossibility(tmp_path):
    chart = write_chart(
        tmp_path,
        {"aNoise": False, "zEnable": False},
        ".Values.zEnable",
        extra="  annotations: {noise: {{ .Values.aNoise | quote }}}\n",
    )
    result = WhyNotEngine().analyze(request(chart, limits=SearchLimits(max_candidates=1)))
    assert result.status == Status.NO_WITNESS_OBSERVED
    assert result.budget_exhausted and not result.search_complete
    assert result.eligible_candidates == 2 and len(result.experiments) == 1
    assert result.candidates[0].path == ("aNoise",)


@REAL_HELM
def test_real_no_solution_in_candidate_set_does_not_claim_global_absence():
    result = WhyNotEngine().analyze(request(goal="StatefulSet"))
    assert result.status == Status.NO_WITNESS_OBSERVED and result.search_complete
    assert len(result.experiments) == 2 and not result.witnesses


@REAL_HELM
def test_real_unstable_baseline_is_inconclusive():
    result = WhyNotEngine().analyze(
        replace(
            request(), render=replace(request().render, values_files=(FIXTURE / "unreliable.yaml",))
        )
    )
    assert result.status == Status.INCONCLUSIVE and not result.baseline_validated
    assert result.diagnostics == (Reason.UNSTABLE_BASELINE,) and not result.witnesses


def test_real_unstable_candidate_cannot_be_a_witness(tmp_path):
    chart = write_chart(tmp_path, {"active": False})
    template = chart / "templates/resources.yaml"
    template.write_text(
        template.read_text().replace(
            "{{ end }}",
            "---\napiVersion: v1\nkind: Secret\nmetadata: {name: random}\n"
            "stringData:\n  value: {{ randAlphaNum 32 | quote }}\n{{ end }}",
        )
    )
    result = WhyNotEngine().analyze(request(chart))
    assert result.status == Status.INCONCLUSIVE and result.baseline_validated
    assert result.diagnostics == (Reason.UNSTABLE_CANDIDATE,) and not result.witnesses


@pytest.mark.parametrize(
    "fault",
    [
        "object",
        "incomplete",
        "schema",
        "failed",
        "duplicate",
        "context",
        "boolean-control",
        "version",
    ],
)
def test_invalid_adapter_observations_never_produce_witnesses(fault):
    def transform(side, _index, result):
        if side == 0:
            return result
        if fault == "object":
            return object()
        if fault == "incomplete":
            return replace(result, complete=False)
        if fault == "schema":
            return replace(result, schema_version="private-schema")
        if fault == "failed":
            return replace(result, status=RenderStatus.FAILED, diagnostics=("private-stderr",))
        if fault == "duplicate":
            return replace(result, resources=result.resources * 2)
        if fault == "version":
            return replace(result, helm_version="v4.3.1")
        return replace(
            result,
            context=dict(
                result.context,
                **(
                    {"include_crds": 1}
                    if fault == "boolean-control"
                    else {"namespace": "private-other"}
                ),
            ),
        )

    result = WhyNotEngine(AdapterDouble(transform)).analyze(double_request())
    assert (
        result.status == Status.INCONCLUSIVE and result.baseline_validated and not result.witnesses
    )
    assert "private-" not in json.dumps(safe_report(result)) + repr(result)


def test_fresh_baseline_control_catches_temporal_drift():
    adapter = AdapterDouble()

    def transform(side, index, result):
        if side == 0 and index >= 3:
            rs = (
                replace(
                    result.resources[0],
                    manifest=dict(result.resources[0].manifest, spec={"replicas": 99}),
                ),
            )
            return replace(result, resources=rs, fingerprint=adapter.semantics.fingerprint(rs))
        return result

    adapter.transform = transform
    result = WhyNotEngine(adapter).analyze(double_request())
    assert result.status == Status.INCONCLUSIVE and result.diagnostics == (Reason.CONTROL,)


def test_unexpected_multi_path_mutation_is_rejected_before_candidate_render(monkeypatch):
    from helm_valuetrace.whynot import engine

    actual = engine.resolve_configurations
    count = 0

    def changed(*args, **kwargs):
        nonlocal count
        count += 1
        traces = actual(*args, **kwargs)
        if count > 1:
            traces[0].values["quiet"] = not traces[0].values["quiet"]
        return traces

    monkeypatch.setattr(engine, "resolve_configurations", changed)
    adapter = AdapterDouble()
    result = WhyNotEngine(adapter).analyze(double_request())
    assert result.status == Status.INCONCLUSIVE and result.diagnostics == (Reason.MUTATION,)
    assert adapter.order == [0, 0, 0]


@pytest.mark.parametrize(
    "selection", [("missing",), ("list", "0", "enabled"), ("route",), ("mode",)]
)
@REAL_HELM
def test_unsupported_explicit_paths_are_inconclusive(selection):
    result = WhyNotEngine().analyze(request(candidate_paths=(selection,)))
    assert result.status == Status.INCONCLUSIVE and result.diagnostics == (Reason.SELECTION,)


def test_automatic_discovery_excludes_lists_unknowns_and_unsafe_keys(tmp_path):
    chart = write_chart(
        tmp_path,
        {"items": [{"enabled": False}], "literal.dot": False, "active": "not-boolean"},
        "false",
    )
    values = tmp_path / "private-extra.yaml"
    values.write_text("unknown: false\n")
    req = replace(request(chart), render=replace(request(chart).render, values_files=(values,)))
    result = WhyNotEngine().analyze(req)
    assert result.status == Status.NO_WITNESS_OBSERVED and not result.experiments
    assert dict(result.exclusions)[Exclusion.INDEXED_OR_UNSAFE_PATH] == 2
    assert dict(result.exclusions)[Exclusion.UNKNOWN_KEY] == 1


@REAL_HELM
def test_explicit_selection_deduplicates_and_serialization_is_deterministic():
    req = request(candidate_paths=(("route", "publish"), ("route", "publish")))
    first, second = WhyNotEngine().analyze(req), WhyNotEngine().analyze(req)
    assert first.status == Status.WITNESS_FOUND and len(first.experiments) == 1
    assert json.dumps(safe_report(first), sort_keys=True) == json.dumps(
        safe_report(second), sort_keys=True
    )
    assert safe_report(first)["schema_version"] == "valuetrace.whynot/v1"


@pytest.mark.parametrize(
    "limit,reason",
    [
        (SearchLimits(max_renders=6), Reason.RENDERS),
        (SearchLimits(max_evidence_bytes=1), Reason.EVIDENCE),
        (SearchLimits(max_candidates=0), Reason.REQUEST),
    ],
)
def test_global_budgets_fail_explicitly(limit, reason):
    result = WhyNotEngine(AdapterDouble()).analyze(double_request(limits=limit))
    assert result.status == Status.INCONCLUSIVE and result.diagnostics == (reason,)
    assert not result.witnesses


def test_overall_clock_deadline_is_checked_after_adapter_calls():
    now = 0.0

    def transform(_side, _index, result):
        nonlocal now
        now = 2.0
        return result

    result = WhyNotEngine(AdapterDouble(transform), clock=lambda: now).analyze(
        double_request(limits=SearchLimits(total_seconds=1))
    )
    assert result.status == Status.INCONCLUSIVE and result.diagnostics == (Reason.TIME,)
    assert result.render_calls == 1


def test_actual_helm_subprocess_timeout_is_clipped_to_overall_deadline(tmp_path):
    executable = tmp_path / "test-helm"
    executable.write_text(
        "#!/usr/bin/python3\nimport sys,time\n"
        'if sys.argv[1] == "version": print("v4.3.0")\nelse: time.sleep(10)\n'
    )
    executable.chmod(0o700)
    req = replace(
        double_request(limits=SearchLimits(total_seconds=0.2)),
        render=replace(double_request().render, helm_executable=str(executable)),
    )
    start = time.monotonic()
    result = WhyNotEngine().analyze(req)
    assert time.monotonic() - start < 2
    assert result.status == Status.INCONCLUSIVE and result.diagnostics == (Reason.TIME,)


@pytest.mark.parametrize("tamper", ["chart", "overlay"])
def test_captured_inputs_and_overlays_are_verified_and_cleaned(tamper):
    adapter = AdapterDouble()

    def transform(side, _index, result):
        if side:
            path = (
                adapter.requests[0].chart / "values.yaml"
                if tamper == "chart"
                else adapter.requests[1].values_files[-1]
            )
            path.write_text("private-tampering: true\n")
        return result

    adapter.transform = transform
    result = WhyNotEngine(adapter).analyze(double_request())
    assert result.status == Status.INCONCLUSIVE and result.diagnostics == (Reason.INPUT_CHANGED,)
    assert not adapter.requests[0].chart.exists()
    assert not adapter.requests[1].values_files[-1].exists()


def test_baseline_adapter_exit_cannot_change_inputs_before_already_satisfied_result():
    class ExitTamper(AdapterDouble):
        @contextlib.contextmanager
        def prepare(self, req):
            with super().prepare(req) as session:
                yield session
            (req.chart / "values.yaml").write_text("tampered: true\n")

    result = WhyNotEngine(ExitTamper()).analyze(double_request(goal="Deployment"))
    assert result.status == Status.INCONCLUSIVE and not result.witnesses


@REAL_HELM
def test_secure_witness_export_is_actionable_and_does_not_mutate_inputs(tmp_path):
    req = request(candidate_paths=(("route", "publish"),))
    result = WhyNotEngine().analyze(req)
    hashes = tree_hashes(FIXTURE)
    directory = tmp_path / "private-witnesses"
    export_witnesses(result, directory, req)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in directory.iterdir())
    path = directory / "witness-000001.values.json"
    assert json.loads(path.read_text()) == {"route": {"publish": True}}
    with HelmCliRenderer().prepare(
        replace(req.render, values_files=(*req.render.values_files, path))
    ) as session:
        assert any(r.identity.kind == "Ingress" for r in session.render().resources)
    assert tree_hashes(FIXTURE) == hashes
    with pytest.raises(ExportFailure):
        export_witnesses(result, directory, req)
    assert path.is_file()


@REAL_HELM
@pytest.mark.parametrize(
    "unsafe",
    [
        "existing-directory",
        "existing-file",
        "symlink-parent",
        "symlink-destination",
        "parent-traversal",
        "inside-chart",
    ],
)
def test_unsafe_export_locations_are_rejected_without_overwriting(tmp_path, unsafe):
    result = WhyNotEngine().analyze(request(candidate_paths=(("route", "publish"),)))
    target = tmp_path / "export"
    if unsafe == "existing-directory":
        target.mkdir()
        (target / "marker").write_text("preserved")
    elif unsafe == "existing-file":
        target.write_text("preserved")
    elif unsafe in {"symlink-parent", "symlink-destination"}:
        other = tmp_path / "other"
        other.mkdir()
        target.symlink_to(other, target_is_directory=True)
        if unsafe == "symlink-parent":
            target = target / "child"
    elif unsafe == "parent-traversal":
        target = tmp_path / "x/../export"
    else:
        target = FIXTURE / "forbidden-export"
    with pytest.raises(ExportFailure):
        export_witnesses(result, target, request())
    if unsafe == "existing-directory":
        assert (target / "marker").read_text() == "preserved"
    if unsafe == "existing-file":
        assert target.read_text() == "preserved"
    assert not (FIXTURE / "forbidden-export").exists()


@REAL_HELM
def test_export_write_failure_cleans_private_partial_artifacts(tmp_path, monkeypatch):
    result = WhyNotEngine().analyze(request(candidate_paths=(("route", "publish"),)))

    def fail(_fd):
        raise OSError("private-write-error")

    monkeypatch.setattr(os, "fsync", fail)
    destination = tmp_path / "failed-export"
    with pytest.raises(ExportFailure, match="DETAILS_WITHHELD"):
        export_witnesses(result, destination, request())
    assert not destination.exists()


def test_sensitive_paths_goals_values_and_stderr_are_confidential(tmp_path, capsys):
    chart = write_chart(
        tmp_path,
        {"privateBoolean": False, "privateCredential": "private-sensitive-value"},
        ".Values.privateBoolean",
    )
    template = chart / "templates/resources.yaml"
    template.write_text(
        template.read_text()
        + (
            "---\napiVersion: v1\nkind: Secret\nmetadata: {name: private-secret}\n"
            "data:\n  private-dynamic-key: {{ .Values.privateCredential | b64enc | quote }}\n"
        )
    )
    req = request(chart)
    result = WhyNotEngine().analyze(req)
    assert result.status == Status.WITNESS_FOUND
    public = json.dumps(safe_report(result)) + repr(result)
    # Fixed policy says 'private inputs'; check actual sensitive markers instead.
    for sensitive in (
        "privateBoolean",
        "privateCredential",
        "private-sensitive-value",
        "private-secret",
        "private-dynamic-key",
        str(tmp_path),
        base64.b64encode(b"private-sensitive-value").decode(),
    ):
        assert sensitive not in public
    assert "fingerprint" not in json.dumps(
        {k: v for k, v in safe_report(result).items() if k != "limitations"}
    )
    args = ["whynot", str(chart), "--expect-kind", "Ingress", "--helm-major-version", str(MAJOR)]
    assert main(args) == 0
    public_terminal = capsys.readouterr().out
    assert (
        "privateBoolean" not in public_terminal and "private-sensitive-value" not in public_terminal
    )
    (chart / "templates/resources.yaml").write_text('{{ fail "private-helm-credential" }}')
    assert main([*args, "-o", "json"]) == 3
    assert "private-" not in capsys.readouterr().out


def test_programmatic_api_does_not_import_cli():
    code = (
        "import sys; from helm_valuetrace.whynot import WhyNotEngine; "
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
def test_cli_exit_codes_json_and_real_helm_plugin_dispatch(tmp_path, capsys):
    args = ["whynot", str(FIXTURE), "--expect-kind", "Ingress", "--helm-major-version", str(MAJOR)]
    assert main([*args, "-o", "json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "WITNESS_FOUND" and report["counts"]["verified_witnesses"] == 1
    no_witness = args.copy()
    no_witness[3] = "StatefulSet"
    assert main([*no_witness, "-o", "json"]) == 2
    capsys.readouterr()
    assert main([*args, "--set", "private-key=private-value", "-o", "json"]) == 3
    assert "private-" not in capsys.readouterr().out
    assert main([*args, "--samples", "private-argument"]) == 1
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
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["status"] == "WITNESS_FOUND"


@pytest.mark.parametrize(
    "name,status",
    [
        ("private-route", Status.WITNESS_FOUND),
        ("different-route", Status.NO_WITNESS_OBSERVED),
    ],
)
def test_real_explicit_goal_name_is_exact_and_withheld(tmp_path, name, status):
    chart = write_chart(tmp_path, {"active": False})
    req = replace(request(chart), goal=GoalSpec("Ingress", name))
    result = WhyNotEngine().analyze(req)
    assert result.status == status
    assert name not in json.dumps(safe_report(result))


def test_real_ambiguous_explicit_name_across_namespaces_is_inconclusive(tmp_path):
    chart = write_chart(tmp_path, {"active": False})
    template = chart / "templates/resources.yaml"
    template.write_text(
        template.read_text()
        + (
            "{{ if .Values.active }}\n---\napiVersion: networking.k8s.io/v1\nkind: Ingress\n"
            "metadata: {name: private-route, namespace: another}\nspec: {}\n{{ end }}\n"
        )
    )
    result = WhyNotEngine().analyze(
        replace(request(chart), goal=GoalSpec("Ingress", "private-route"))
    )
    assert result.status == Status.INCONCLUSIVE and result.diagnostics == (Reason.IDENTITY,)


def test_real_duplicate_resource_identities_cannot_establish_baseline(tmp_path):
    chart = write_chart(tmp_path, {"active": False})
    template = chart / "templates/resources.yaml"
    template.write_text(
        template.read_text()
        + "---\napiVersion: v1\nkind: Service\nmetadata: {name: application}\nspec: {}\n"
    )
    result = WhyNotEngine().analyze(request(chart))
    assert result.status == Status.INCONCLUSIVE and not result.baseline_validated
    assert "DUPLICATE_RESOURCE_IDENTITY" in result.render_diagnostics


def test_real_successful_witness_does_not_make_truncated_search_exclusive(tmp_path):
    chart = write_chart(
        tmp_path, {"first": False, "second": False}, "or .Values.first .Values.second"
    )
    result = WhyNotEngine().analyze(request(chart, limits=SearchLimits(max_candidates=1)))
    assert result.status == Status.WITNESS_FOUND and len(result.witnesses) == 1
    assert result.budget_exhausted and not result.search_complete


def test_later_unstable_candidate_prevents_successful_overall_analysis(tmp_path):
    chart = write_chart(
        tmp_path, {"first": False, "second": False}, "or .Values.first .Values.second"
    )
    template = chart / "templates/resources.yaml"
    template.write_text(
        template.read_text()
        + (
            "{{ if .Values.second }}\n---\napiVersion: v1\nkind: Secret\nmetadata: {name: random}\n"
            "stringData:\n  value: {{ randAlphaNum 32 | quote }}\n{{ end }}\n"
        )
    )
    result = WhyNotEngine().analyze(request(chart))
    assert result.status == Status.INCONCLUSIVE and not result.witnesses
    assert result.experiments[0].status == ExperimentStatus.GOAL_OBSERVED


def test_ambiguous_provenance_is_excluded_without_invented_candidates(monkeypatch):
    from helm_valuetrace.whynot import engine

    actual = engine.resolve_configurations

    def ambiguous(*args, **kwargs):
        traces = actual(*args, **kwargs)
        for contributors in traces[0].history.contributors.values():
            if contributors and type(contributors[0].value) is bool:
                contributors.append(replace(contributors[0], source="private-ambiguous-source"))
        return traces

    monkeypatch.setattr(engine, "resolve_configurations", ambiguous)
    result = WhyNotEngine(AdapterDouble()).analyze(double_request())
    assert result.status == Status.NO_WITNESS_OBSERVED and not result.experiments
    assert dict(result.exclusions)[Exclusion.PROVENANCE] == 2
    assert "private-ambiguous-source" not in json.dumps(safe_report(result))


def test_unsafe_temporary_overlay_collision_never_follows_symlink(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from helm_valuetrace.whynot import engine

    folder = tmp_path / "overlay"
    folder.mkdir()
    protected = tmp_path / "protected"
    protected.write_text("preserved")
    (folder / "candidate.values.json").symlink_to(protected)

    @contextlib.contextmanager
    def temporary(**_kwargs):
        yield str(folder)

    monkeypatch.setattr(engine, "tempfile", SimpleNamespace(TemporaryDirectory=temporary))
    result = WhyNotEngine(AdapterDouble()).analyze(double_request())
    assert result.status == Status.INCONCLUSIVE and protected.read_text() == "preserved"


@REAL_HELM
def test_cli_explicit_export_is_private_and_existing_destination_fails(tmp_path, capsys):
    destination = tmp_path / "witnesses"
    args = [
        "whynot",
        str(FIXTURE),
        "--expect-kind",
        "Ingress",
        "--helm-major-version",
        str(MAJOR),
        "--candidate",
        "route.publish",
        "--export-witnesses",
        str(destination),
        "-o",
        "json",
    ]
    assert main(args) == 0
    assert (
        json.loads(capsys.readouterr().out)["witness_export"] == "CREATED_PRIVATE_WITNESS_OVERLAYS"
    )
    assert (destination / "witness-000001.values.json").is_file()
    assert main(args) == 3
    assert json.loads(capsys.readouterr().out)["witness_export"] == "EXPORT_FAILED_DETAILS_WITHHELD"


@REAL_HELM
def test_unsupported_chart_and_symlink_values_fail_safely(tmp_path):
    chart = tmp_path / "chart"
    shutil.copytree(FIXTURE, chart)
    (chart / "Chart.yaml").write_text(
        "apiVersion: v2\nname: unsupported\nversion: 0.1.0\ntype: library\n"
    )
    assert WhyNotEngine().analyze(request(chart)).status == Status.INCONCLUSIVE
    path = tmp_path / "values-link"
    path.symlink_to(FIXTURE / "production.yaml")
    req = replace(request(), render=replace(request().render, values_files=(path,)))
    assert WhyNotEngine().analyze(req).status == Status.INCONCLUSIVE


@REAL_HELM
def test_confidential_report_is_immutable_and_decoding_returns_copies():
    from helm_valuetrace.whynot.report import confidential_report

    result = WhyNotEngine().analyze(request(candidate_paths=(("route", "publish"),)))
    report = confidential_report(result)
    assert (
        isinstance(report.payload_json, bytes) and report.schema_version == "valuetrace.whynot/v1"
    )
    decoded = report.to_dict()
    decoded["status"] = "private-change"
    assert report.to_dict()["status"] == "WITNESS_FOUND"
    with pytest.raises(FrozenInstanceError):
        report.payload_json = b"changed"
    with pytest.raises(ValueError, match="INVALID_REPORT_METADATA"):
        confidential_report(result, witness_export="private-injection")


@REAL_HELM
def test_forged_export_filename_cannot_escape_requested_directory(tmp_path):
    result = WhyNotEngine().analyze(request(candidate_paths=(("route", "publish"),)))
    result = replace(result, witnesses=(replace(result.witnesses[0], id="../escape"),))
    with pytest.raises(ExportFailure):
        export_witnesses(result, tmp_path / "export", request())
    assert not (tmp_path / "export").exists() and not (tmp_path / "escape.values.json").exists()


def test_real_empty_baseline_is_valid_absence_and_can_yield_witness(tmp_path):
    chart = write_chart(tmp_path, {"active": False})
    template = chart / "templates/resources.yaml"
    content = template.read_text()
    template.write_text(content[content.index("{{ if") :])
    result = WhyNotEngine().analyze(request(chart))
    assert result.status == Status.WITNESS_FOUND and result.baseline_validated
    assert all(not o.resources for o in result.observations if o.phase == "baseline")


def test_real_ordered_files_and_overlay_use_existing_helm_precedence(tmp_path):
    chart = write_chart(tmp_path, {"active": True})
    first = tmp_path / "first.yaml"
    first.write_text("active: true\n")
    second = tmp_path / "second.yaml"
    second.write_text("active: false\n")
    req = replace(
        request(chart), render=replace(request(chart).render, values_files=(first, second))
    )
    result = WhyNotEngine().analyze(req)
    assert result.status == Status.WITNESS_FOUND and result.candidates[0].before is False
    assert result.candidates[0].provenance.winner.source == str(second)


def test_candidate_provenance_counts_toward_shared_evidence_budget(monkeypatch):
    from helm_valuetrace.whynot import candidates

    original = candidates.capture_provenance

    def expanded(*args):
        record = original(*args)
        large = replace(record.winner, value_json=b'"' + b"x" * 65536 + b'"')
        return replace(record, history=(*record.history, (("large-parent",), large)))

    monkeypatch.setattr(candidates, "capture_provenance", expanded)
    result = WhyNotEngine(AdapterDouble()).analyze(
        double_request(limits=SearchLimits(max_evidence_bytes=16384))
    )
    assert result.status == Status.INCONCLUSIVE and result.diagnostics == (Reason.EVIDENCE,)
    assert result.render_calls == 3 and not result.experiments
