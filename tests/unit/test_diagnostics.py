"""Real offline Helm rule observations; injected results test failure boundaries only."""

from __future__ import annotations

import base64
import contextlib
import copy
import json
import os
import shutil
import subprocess
import sys
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest
import yaml

from helm_valuetrace.cli import main
from helm_valuetrace.diagnostics import (
    DiagnosticEngine,
    DiagnosticLimits,
    EvidenceClass,
    RuleId,
    Status,
)
from helm_valuetrace.diagnostics.models import Reason
from helm_valuetrace.diagnostics.report import safe_report
from helm_valuetrace.impact import Classification, ImpactEngine, ImpactRequest, ImpactResult
from helm_valuetrace.impact.observations import validated_observations
from helm_valuetrace.rendering import HelmCliRenderer, RenderRequest

from .test_impact import HELM, MAJOR, REAL_HELM, AdapterDouble, double_request

FIXTURE = Path(__file__).parents[1] / "fixtures/diagnostics"


def resources(kind="ConfigMap", mode="key", init=False):
    config = {
        "apiVersion": "v1",
        "kind": kind,
        "metadata": {"name": "private-configuration", "namespace": "default"},
        "data": {"VALUE": "old", "OTHER": "unchanged"},
    }
    if kind == "Secret":
        config["data"] = {k: encoded(v) for k, v in config["data"].items()}
    field = "configMapKeyRef" if kind == "ConfigMap" else "secretKeyRef"
    origin = {"name": config["metadata"]["name"], "key": "VALUE"}
    container = {
        "name": "application",
        "image": "nginx:1.27",
        "env": [{"name": "APP_VALUE", "valueFrom": {field: origin}}],
    }
    if mode == "from":
        container.pop("env")
        field = "configMapRef" if kind == "ConfigMap" else "secretRef"
        container["envFrom"] = [{field: {"name": config["metadata"]["name"]}}]
    elif mode in {"none", "volume"}:
        container.pop("env")
    pod = {"containers": [container]}
    if mode == "volume":
        pod["volumes"] = [
            {"name": "configuration", "configMap": {"name": config["metadata"]["name"]}}
        ]
        container["volumeMounts"] = [{"name": "configuration", "mountPath": "/etc/application"}]
    if init:
        pod["initContainers"] = [dict(container, name="initialize")]
        pod["containers"] = [{"name": "application", "image": "nginx:1.27"}]
    deployment = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": "private-application",
            "namespace": "default",
            "labels": {"app": "ignored"},
        },
        "spec": {
            "selector": {"matchLabels": {"app": "example"}},
            "template": {"metadata": {"labels": {"app": "example"}}, "spec": pod},
        },
    }
    service = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": "private-service", "namespace": "default"},
        "spec": {"selector": {"app": "example"}, "ports": [{"port": 80}]},
    }
    return [config, deployment, service]


def encoded(value):
    return base64.b64encode(value.encode()).decode()


def container(documents, init=False):
    return documents[1]["spec"]["template"]["spec"]["initContainers" if init else "containers"][0]


def changed(documents, key="VALUE", value="new"):
    result = copy.deepcopy(documents)
    result[0]["data"][key] = encoded(value) if result[0]["kind"] == "Secret" else value
    return result


@pytest.fixture
def analyze(tmp_path):
    if not HELM:
        pytest.skip("Installed Helm required; no downloads")
    chart = tmp_path / "private-chart"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: rule-cases\nversion: 0.1.0\n")
    (chart / "values.yaml").write_text("documents: []\n")
    (chart / "templates/resources.yaml").write_text(
        "{{ range .Values.documents }}\n---\n{{ toYaml . }}\n{{ end }}\n"
    )

    def run(before, after):
        paths = []
        for side, documents in (("before", before), ("after", after)):
            path = tmp_path / f"private-source-{side}.yaml"
            path.write_text(yaml.safe_dump({"documents": documents}, sort_keys=False))
            paths.append(path)
        impact = ImpactEngine().analyze(
            ImpactRequest(
                RenderRequest(chart, helm_executable=HELM), MAJOR, (paths[0],), (paths[1],)
            )
        )
        assert impact.complete, impact.diagnostics
        result = DiagnosticEngine().analyze(impact)
        return result, impact

    return run


def findings(result, rule=RuleId.ENV_REFRESH):
    return tuple(f for f in result.findings if f.rule_id == rule)


def checks(result, rule=RuleId.ENV_REFRESH):
    return tuple(c for r in result.rules if r.rule_id == rule for c in r.inconclusive_checks)


@pytest.mark.parametrize("kind", ["ConfigMap", "Secret"])
@pytest.mark.parametrize("mode", ["key", "from"])
@pytest.mark.parametrize("init", [False, True])
def test_real_environment_refresh_risk_with_traceable_observed_facts(analyze, kind, mode, init):
    before = resources(kind, mode, init)
    result, impact = analyze(before, changed(before))
    assert result.complete and result.status == Status.FINDINGS
    (finding,) = findings(result)
    assert finding.classification == EvidenceClass.INFERRED
    assert len(finding.resource_refs) == 2 and len(finding.observation_refs) == 6
    assert finding.field_change_refs
    assert set(finding.field_change_refs) <= {f.id for f in impact.graph.fields}
    assert set(finding.impact_evidence_refs) <= {e.id for e in result.evidence_records}
    assert len(finding.facts) == 3
    assert all(f.classification == EvidenceClass.OBSERVED for f in finding.facts)
    assert set(finding.resource_refs) <= {r.id for r in result.resources}
    with pytest.raises(FrozenInstanceError):
        finding.classification = EvidenceClass.OBSERVED


@pytest.mark.parametrize("kind", ["ConfigMap", "Secret"])
def test_real_unchanged_explicit_key_does_not_warn(analyze, kind):
    before = resources(kind)
    result, _ = analyze(before, changed(before, key="OTHER"))
    assert result.complete and not findings(result)


def test_real_template_update_suppresses_refresh_rule(analyze):
    before = resources()
    after = changed(before)
    after[1]["spec"]["template"]["metadata"]["annotations"] = {"revision": "new"}
    result, _ = analyze(before, after)
    assert result.complete and not findings(result)


@pytest.mark.parametrize("mode", ["volume", "none"])
def test_real_volume_only_and_unused_configuration_do_not_warn(analyze, mode):
    before = resources(mode=mode)
    result, _ = analyze(before, changed(before))
    assert result.complete and not findings(result)
    assert result.rules[0].status == Status.NOT_APPLICABLE


@pytest.mark.parametrize("ambiguity", ["override", "second-source", "invalid-env-name"])
def test_real_ambiguous_env_from_is_inconclusive(analyze, ambiguity):
    before = resources(mode="from")
    if ambiguity == "override":
        container(before)["env"] = [{"name": "VALUE", "value": "overridden"}]
    elif ambiguity == "second-source":
        container(before)["envFrom"] *= 2
    else:
        before[0]["data"]["invalid.name"] = "old"
    after = changed(before, key="invalid.name" if ambiguity == "invalid-env-name" else "VALUE")
    result, _ = analyze(before, after)
    assert not result.complete and not findings(result)
    assert checks(result)[0].reason == Reason.OVERRIDE


def test_real_env_from_prefix_is_applied_before_name_checks(analyze):
    before = resources(mode="from")
    before[0]["data"] = {"1VALUE": "old"}
    container(before)["envFrom"][0]["prefix"] = "APP_"
    result, _ = analyze(before, changed(before, key="1VALUE"))
    assert result.complete and findings(result)


def test_real_namespace_mismatch_does_not_invent_configuration_dependency(analyze):
    before = resources()
    before[0]["metadata"]["namespace"] = "different"
    result, _ = analyze(before, changed(before))
    assert not result.complete and not findings(result)
    assert checks(result)[0].reason == Reason.TARGET


@pytest.mark.parametrize(
    "representation",
    [
        "stringData",
        "both",
        "invalid-base64",
        "non-string",
        "non-utf8",
        "nul",
        "immutable",
        "transformed-type",
    ],
)
def test_real_unsupported_secret_data_never_produces_definitive_risk(analyze, representation):
    before = resources("Secret")
    after = changed(before)
    if representation in {"stringData", "both"}:
        for documents in (before, after):
            documents[0]["stringData"] = {"VALUE": "private-override"}
            if representation == "stringData":
                documents[0].pop("data")
        after[0]["stringData"]["VALUE"] = "private-updated-override"
    elif representation == "invalid-base64":
        after[0]["data"]["VALUE"] = "private-invalid-encoded-content!"
    elif representation == "non-string":
        after[0]["data"]["VALUE"] = 42
    elif representation == "non-utf8":
        after[0]["data"]["VALUE"] = base64.b64encode(b"\xff").decode()
    elif representation == "nul":
        after[0]["data"]["VALUE"] = encoded("private\x00content")
    elif representation == "immutable":
        before[0]["immutable"] = after[0]["immutable"] = True
    else:
        before[0]["type"] = after[0]["type"] = "kubernetes.io/tls"
    result, _ = analyze(before, after)
    assert not result.complete and not findings(result)
    assert checks(result)[0].reason in {Reason.DATA, Reason.IMMUTABLE}
    assert "private-override" not in json.dumps(safe_report(result))


@pytest.mark.parametrize(
    "unsupported", ["duplicate-env", "missing-key", "mixed-value", "mixed-reference"]
)
def test_real_unsupported_environment_combinations_are_inconclusive(analyze, unsupported):
    before = resources()
    env = container(before)["env"]
    if unsupported == "duplicate-env":
        env.append({"name": "APP_VALUE", "value": "override"})
    elif unsupported == "missing-key":
        env[0]["valueFrom"]["configMapKeyRef"]["key"] = "ABSENT"
    elif unsupported == "mixed-value":
        env[0]["value"] = "invalid"
    else:
        env[0]["valueFrom"]["secretKeyRef"] = {"name": "other", "key": "VALUE"}
    result, _ = analyze(before, changed(before))
    assert not result.complete and not findings(result)


def test_real_service_selector_regression_is_scoped_advisory(analyze):
    before = resources(mode="none")
    after = copy.deepcopy(before)
    after[2]["spec"]["selector"]["app"] = "mismatch"
    result, impact = analyze(before, after)
    (finding,) = findings(result, RuleId.SERVICE_SELECTOR)
    assert result.complete and finding.classification == EvidenceClass.INFERRED
    assert finding.field_change_refs == (impact.graph.fields[0].id,)
    assert "does not establish zero live endpoints" in finding.explanation


@pytest.mark.parametrize(
    "scenario",
    [
        "still-matches",
        "pre-existing",
        "selectorless",
        "external-name",
        "metadata-labels",
        "different-namespace",
        "other-workload-only",
    ],
)
def test_real_service_negative_controls(analyze, scenario):
    before = resources(mode="none")
    if scenario == "pre-existing":
        before[2]["spec"]["selector"]["app"] = "never-matched"
    elif scenario == "selectorless":
        before[2]["spec"].pop("selector")
    elif scenario == "external-name":
        before[2]["spec"].update(type="ExternalName", externalName="example.test")
    elif scenario == "different-namespace":
        before[1]["metadata"]["namespace"] = "different"
    elif scenario == "other-workload-only":
        before[1]["kind"] = "StatefulSet"
    after = changed(before)
    if scenario == "metadata-labels":
        after[1]["metadata"]["labels"]["app"] = "different-metadata-only"
    result, _ = analyze(before, after)
    assert result.complete and not findings(result, RuleId.SERVICE_SELECTOR)


def test_real_other_rendered_workload_does_not_expand_claimed_scope(analyze):
    before = resources(mode="none")
    other = copy.deepcopy(before[1])
    other["kind"] = "StatefulSet"
    before.append(other)
    after = copy.deepcopy(before)
    after[1]["spec"]["template"]["metadata"]["labels"]["app"] = "new"
    result, _ = analyze(before, after)
    (finding,) = findings(result, RuleId.SERVICE_SELECTOR)
    assert result.complete and finding.classification == EvidenceClass.INFERRED
    assert any("Other rendered workload kinds" in limitation for limitation in finding.limitations)


@pytest.mark.parametrize(
    "unsupported", ["selector-expression", "invalid-labels", "invalid-template"]
)
def test_real_unsupported_service_scope_is_inconclusive(analyze, unsupported):
    before = resources(mode="none")
    after = changed(before)
    after[2]["spec"]["selector"]["app"] = "mismatch"
    if unsupported == "selector-expression":
        after[2]["spec"]["selector"] = {"matchExpressions": []}
    elif unsupported == "invalid-labels":
        after[1]["spec"]["template"]["metadata"]["labels"] = {"app": 1}
    else:
        after[1]["spec"]["template"]["spec"]["containers"] = []
    result, _ = analyze(before, after)
    assert not result.complete and not findings(result, RuleId.SERVICE_SELECTOR)
    assert checks(result, RuleId.SERVICE_SELECTOR)


def test_inconclusive_impact_never_yields_confident_findings():
    impact = ImpactResult(Classification.INCONCLUSIVE, False)
    result = DiagnosticEngine().analyze(impact)
    assert result.status == Status.INCONCLUSIVE and not result.findings
    assert all(r.status == Status.INCONCLUSIVE for r in result.rules)
    assert all(
        c.classification == EvidenceClass.INCONCLUSIVE
        for r in result.rules
        for c in r.inconclusive_checks
    )


def test_injected_adapter_failures_remain_inconclusive():
    impact = ImpactEngine(AdapterDouble(lambda *_args: object())).analyze(double_request())
    result = DiagnosticEngine().analyze(impact)
    assert not result.complete and not result.findings


@REAL_HELM
def test_real_nondeterministic_impact_cannot_create_diagnostic_confidence(tmp_path):
    chart = tmp_path / "chart"
    shutil.copytree(FIXTURE, chart)
    (chart / "templates/random.yaml").write_text(
        "apiVersion: v1\nkind: Secret\nmetadata: {name: random}\n"
        "stringData:\n  nonce: {{ randAlphaNum 32 | quote }}\n"
    )
    impact = fixture_impact(chart)
    assert impact.classification == Classification.INCONCLUSIVE
    result = DiagnosticEngine().analyze(impact)
    assert not result.complete and not result.findings


def fixture_impact(chart=FIXTURE, after="after-env.yaml", renderer=None):
    return ImpactEngine(renderer).analyze(
        ImpactRequest(
            RenderRequest(chart, helm_executable=HELM),
            MAJOR,
            (FIXTURE / "before.yaml",),
            (FIXTURE / after,),
        )
    )


@REAL_HELM
def test_programmatic_reuse_is_immutable_and_never_renders_twice():
    class CountingRenderer(HelmCliRenderer):
        calls = 0

        @contextlib.contextmanager
        def prepare(self, request):
            with super().prepare(request) as session:
                render = session.render
                owner = self

                class Counted:
                    def render(self):
                        owner.calls += 1
                        return render()

                yield Counted()

    renderer = CountingRenderer()
    impact = fixture_impact(renderer=renderer)
    assert renderer.calls == 6
    view = validated_observations(impact)
    assert isinstance(view.before[0].manifest_json, bytes)
    first = DiagnosticEngine().analyze(impact)
    second = DiagnosticEngine().analyze(impact)
    assert first.complete and renderer.calls == 6
    assert json.dumps(safe_report(first), sort_keys=True) == json.dumps(
        safe_report(second), sort_keys=True
    )
    assert safe_report(first)["schema_version"] == "valuetrace.diagnostics/v1"


@REAL_HELM
@pytest.mark.parametrize(
    "fault", ["schema", "missing-evidence", "sample", "context", "observation-count"]
)
def test_invalid_captured_results_are_rejected_without_rerendering(fault):
    impact = fixture_impact()
    if fault == "schema":
        impact = replace(impact, schema_version="private-schema")
    elif fault == "missing-evidence":
        impact = replace(impact, graph=replace(impact.graph, evidence=()))
    elif fault == "observation-count":
        impact = replace(impact, observations=impact.observations[:-1])
    else:
        observation = replace(
            impact.observations[-1],
            **(
                {"context_json": b'{"private-context":true}'}
                if fault == "context"
                else {"resources": ()}
            ),
        )
        impact = replace(impact, observations=(*impact.observations[:-1], observation))
    result = DiagnosticEngine().analyze(impact)
    assert not result.complete and not result.findings
    assert "private-" not in json.dumps(safe_report(result))


@REAL_HELM
@pytest.mark.parametrize(
    "limit",
    [
        DiagnosticLimits(max_resources=1),
        DiagnosticLimits(max_references=1),
        DiagnosticLimits(max_comparisons=1),
        DiagnosticLimits(max_findings=0),
    ],
)
def test_limits_never_silently_truncate_into_success(limit):
    result = DiagnosticEngine(limit).analyze(fixture_impact())
    assert result.status == Status.INCONCLUSIVE and not result.findings
    assert checks(result)[0].reason == Reason.LIMIT


def test_real_confidential_reports_do_not_expose_values_keys_metadata_or_paths(
    analyze, capsys, tmp_path
):
    before = resources("Secret")
    before[0]["data"] = {"private-dynamic-key": encoded("private-clear-value")}
    container(before)["env"][0]["valueFrom"]["secretKeyRef"]["key"] = "private-dynamic-key"
    after = copy.deepcopy(before)
    after[0]["data"]["private-dynamic-key"] = encoded("private-after-value")
    result, _ = analyze(before, after)
    assert result.complete and findings(result)
    public = json.dumps(safe_report(result)) + repr(result)
    for private in ("private-", encoded("private-clear-value"), encoded("private-after-value")):
        assert private not in public
    args = [
        "diagnose",
        str(tmp_path / "private-chart"),
        "--before-values",
        str(tmp_path / "private-source-before.yaml"),
        "--after-values",
        str(tmp_path / "private-source-after.yaml"),
        "--helm-major-version",
        str(MAJOR),
    ]
    for output in ("json", "table"):
        assert main([*args, "-o", output]) == 0
        public = capsys.readouterr().out
        assert "private-" not in public and encoded("private-after-value") not in public
    (tmp_path / "private-chart/templates/resources.yaml").write_text(
        '{{ fail "private-helm-error-and-credential" }}'
    )
    assert main([*args, "-o", "json"]) == 3
    assert "private-" not in capsys.readouterr().out
    assert (
        main(["diagnose", "private-missing-chart", "--helm-major-version", "4", "-o", "json"]) == 3
    )
    assert "private-" not in capsys.readouterr().out
    assert main(["diagnose", "private-chart", "--helm-major-version", "private-argument"]) == 1
    assert "private-" not in capsys.readouterr().err


@REAL_HELM
def test_actual_cli_json_terminal_and_helm_plugin_dispatch(tmp_path, capsys):
    args = [
        "diagnose",
        str(FIXTURE),
        "--before-values",
        str(FIXTURE / "before.yaml"),
        "--after-values",
        str(FIXTURE / "after-env.yaml"),
        "--helm-major-version",
        str(MAJOR),
    ]
    assert main([*args, "-o", "json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["findings"][0]["classification"] == "INFERRED"
    assert main(args) == 0
    terminal = capsys.readouterr().out
    assert "INFERRED" in terminal and "application-config" not in terminal
    plugin = tmp_path / "plugins/valuetrace"
    (plugin / "bin").mkdir(parents=True)
    repo = Path(__file__).parents[2]
    shutil.copyfile(repo / "plugin.yaml", plugin / "plugin.yaml")
    shutil.copyfile(repo / "bin/valuetrace", plugin / "bin/valuetrace")
    (plugin / "bin/valuetrace").chmod(0o700)
    (plugin / "src").symlink_to(repo / "src", target_is_directory=True)
    completed = subprocess.run(
        [HELM, "valuetrace", *args, "-o", "json"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=dict(os.environ, HELM_PLUGINS=str(plugin.parent)),
    )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["counts"]["findings"] == 1


def test_programmatic_diagnostic_import_does_not_import_cli():
    code = (
        "import sys; from helm_valuetrace.diagnostics import DiagnosticEngine; "
        "assert 'helm_valuetrace.cli' not in sys.modules"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=10,
        env=dict(os.environ, PYTHONPATH="src"),
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_real_service_remaining_deployment_match_prevents_finding(analyze):
    before = resources(mode="none")
    other = copy.deepcopy(before[1])
    other["metadata"]["name"] = "second-application"
    before.append(other)
    after = copy.deepcopy(before)
    after[1]["spec"]["template"]["metadata"]["labels"]["app"] = "changed"
    result, _ = analyze(before, after)
    assert result.complete and not findings(result, RuleId.SERVICE_SELECTOR)


def test_real_removed_matching_deployment_is_still_a_scoped_mismatch(analyze):
    before = resources(mode="none")
    after = changed(before)
    after.pop(1)
    result, impact = analyze(before, after)
    (finding,) = findings(result, RuleId.SERVICE_SELECTOR)
    assert result.complete
    removed = next(r for r in impact.graph.resources if r.identity.kind == "Deployment")
    assert removed.id in finding.resource_refs and removed.category.value == "removed"


def test_real_stable_pair_has_no_findings(analyze):
    before = resources()
    result, _ = analyze(before, copy.deepcopy(before))
    assert result.complete and result.status == Status.NO_FINDINGS


def test_unchanged_immutable_configuration_does_not_require_change_evaluation(analyze):
    before = resources()
    before[0]["immutable"] = True
    after = copy.deepcopy(before)
    after[2]["spec"]["selector"]["app"] = "mismatch"
    result, _ = analyze(before, after)
    assert result.complete and not findings(result)
    assert findings(result, RuleId.SERVICE_SELECTOR)


@REAL_HELM
def test_resource_document_order_does_not_invalidate_captured_observations():
    impact = fixture_impact()
    impact = replace(
        impact,
        observations=tuple(
            replace(o, resources=tuple(reversed(o.resources))) if index >= 2 else o
            for index, o in enumerate(impact.observations)
        ),
    )
    result = DiagnosticEngine().analyze(impact)
    assert result.complete and findings(result)


def test_partial_evaluation_distinguishes_a_supported_finding_from_unresolved_reference(analyze):
    before = resources()
    other = copy.deepcopy(before[1])
    other["metadata"]["name"] = "unresolved-consumer"
    other["spec"]["template"]["spec"]["containers"][0]["env"][0]["valueFrom"]["configMapKeyRef"][
        "name"
    ] = "missing"
    before.append(other)
    result, _ = analyze(before, changed(before))
    assert result.status == Status.PARTIAL and not result.complete
    assert len(findings(result)) == 1 and checks(result)[0].reason == Reason.TARGET


def test_finding_budget_exhaustion_discards_partial_graph(analyze):
    before = resources()
    second_config = copy.deepcopy(before[0])
    second_config["metadata"]["name"] = "second-config"
    second_consumer = copy.deepcopy(before[1])
    second_consumer["metadata"]["name"] = "second-consumer"
    second_consumer["spec"]["template"]["spec"]["containers"][0]["env"][0]["valueFrom"][
        "configMapKeyRef"
    ]["name"] = "second-config"
    before.extend([second_config, second_consumer])
    after = changed(before)
    after[3]["data"]["VALUE"] = "also-changed"
    result, impact = analyze(before, after)
    assert len(findings(result)) == 2
    limited = DiagnosticEngine(DiagnosticLimits(max_findings=1)).analyze(impact)
    assert limited.status == Status.INCONCLUSIVE and not limited.findings
    assert checks(limited)[0].reason == Reason.LIMIT
