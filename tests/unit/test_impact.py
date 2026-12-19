"""Real offline Helm observations and injected failure boundaries for impact analysis."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest
import yaml

from helm_valuetrace.cli import main
from helm_valuetrace.impact import (
    Classification,
    EdgeKind,
    GraphLimits,
    ImpactEngine,
    ImpactRequest,
)
from helm_valuetrace.impact.models import ChangeCategory, Diagnostic, ValueEffect
from helm_valuetrace.impact.report import safe_report
from helm_valuetrace.rendering import RenderRequest
from helm_valuetrace.rendering.contracts import (
    RenderedResource,
    RenderResult,
    RenderStatus,
    ResourceIdentity,
)
from helm_valuetrace.rendering.semantic import SemanticEngine

FIXTURE = Path(__file__).parents[1] / "fixtures/impact"
HELM = shutil.which("helm")
if HELM:
    VERSION = subprocess.run(
        [HELM, "version", "--template", "{{.Version}}"],
        text=True,
        capture_output=True,
        timeout=5,
        check=True,
    ).stdout
    MAJOR = int(re.match(r"v?([34])\.", VERSION)[1])
else:
    MAJOR = 4
REAL_HELM = pytest.mark.skipif(not HELM, reason="Installed Helm required; no downloads")


def request(before=None, after=None, **options):
    return ImpactRequest(
        RenderRequest(FIXTURE, helm_executable=HELM or "helm"),
        MAJOR,
        tuple(before or (FIXTURE / "before.yaml",)),
        tuple(after or (FIXTURE / "after.yaml",)),
        **options,
    )


def files(tmp_path, before, after):
    paths = []
    for name, content in (("private-before.yaml", before), ("private-after.yaml", after)):
        path = tmp_path / name
        path.write_text(content if isinstance(content, str) else yaml.safe_dump(content))
        paths.append(path)
    return (paths[0],), (paths[1],)


def verified_edges(result):
    return [e for e in result.graph.edges if e.kind == EdgeKind.VALUE_IMPACT_VERIFIED]


class AdapterDouble:
    """Tests contract rejection; its outputs are never evidence of real Helm behavior."""

    def __init__(self, transform=None, fail_prepare=False):
        self.transform = transform or (lambda _side, _index, result: result)
        self.fail_prepare = fail_prepare
        self.requests = []
        self.order = []
        self.semantics = SemanticEngine()

    @contextlib.contextmanager
    def prepare(self, render):
        if self.fail_prepare:
            raise RuntimeError("private-prepare-error")
        side = len(self.requests)
        self.requests.append(render)
        adapter = self

        class Session:
            count = 0

            def render(self):
                adapter.order.append(side)
                data = (
                    "apiVersion: apps/v1\nkind: Deployment\nmetadata: {name: example}\n"
                    f"spec: {{replicas: {1 if side == 0 else 3}}}\n"
                ).encode()
                resources = adapter.semantics.parse(data, render.namespace, render.limits)
                context = {
                    "release_name": render.release_name,
                    "namespace": render.namespace,
                    "kube_version": render.kube_version,
                    "api_versions": list(render.api_versions),
                    "is_upgrade": render.is_upgrade,
                    "include_crds": True,
                    "schema_validation": False,
                    "mode": "client",
                    "fingerprint_scope": "engine-session",
                }
                result = RenderResult(
                    RenderStatus.SUCCESS,
                    resources,
                    adapter.semantics.fingerprint(resources),
                    helm_version="v4.3.0",
                    context=context,
                    complete=True,
                )
                index = self.count
                self.count += 1
                return adapter.transform(side, index, result)

        yield Session()


def double_request(**kwargs):
    return replace(request(**kwargs), helm_major_version=4)


@REAL_HELM
def test_real_single_replica_change_links_provenance_to_field_and_is_immutable():
    result = ImpactEngine().analyze(request())
    assert result.classification == Classification.VERIFIED and result.complete
    graph = result.graph
    assert len(graph.values) == len(graph.resources) == len(graph.fields) == 1
    value, field = graph.values[0], graph.fields[0]
    assert value.path == ("replicaCount",)
    assert value.before_json == b"1" and value.after_json == b"3"
    assert value.before_provenance.winner.source == str(FIXTURE / "before.yaml")
    assert value.after_provenance.winner.line == 1
    assert value.after_provenance.history[-1][1].value_json == b"3"
    assert field.path == ("spec", "replicas")
    assert field.before_json == b"1" and field.after_json == b"3"
    assert {e.kind for e in graph.edges} == set(EdgeKind)
    assert verified_edges(result)[0].source_ids == (value.id,)
    assert field.id in verified_edges(result)[0].target_ids
    assert {r for e in graph.edges for r in e.evidence_refs} <= {e.id for e in graph.evidence}
    assert tuple(o.side.value for o in result.observations) == ("before", "after") * 3
    with pytest.raises(FrozenInstanceError):
        value.path = ("changed",)
    assert isinstance(value.before_provenance.history, tuple)
    assert isinstance(result.observations[0].resources[0].manifest_json, bytes)


@REAL_HELM
def test_real_one_change_has_multiple_fields(tmp_path):
    before, after = files(
        tmp_path, {"mirror": True, "replicaCount": 1}, {"mirror": True, "replicaCount": 4}
    )
    result = ImpactEngine().analyze(request(before, after))
    assert result.classification == Classification.VERIFIED
    assert {f.path for f in result.graph.fields} == {
        ("spec", "replicas"),
        ("metadata", "annotations", "example.test/replicas"),
    }


@REAL_HELM
def test_real_no_observed_effect_is_not_a_dead_value_claim(tmp_path):
    before, after = files(tmp_path, {"unused": "old"}, {"unused": "new"})
    result = ImpactEngine().analyze(request(before, after))
    assert result.complete and result.classification == Classification.ASSOCIATED
    assert result.manifest_difference_observed is False
    assert result.graph.values[0].effect == ValueEffect.NO_EFFECT_OBSERVED
    assert not verified_edges(result) and not result.graph.resources


@REAL_HELM
def test_real_multiple_changes_have_one_group_association_and_no_individual_causality():
    result = ImpactEngine().analyze(request(after=(FIXTURE / "after-multiple.yaml",)))
    assert result.classification == Classification.ASSOCIATED and result.complete
    assert len(result.graph.values) == len(result.graph.fields) == 2
    relations = [e for e in result.graph.edges if e.kind == EdgeKind.VALUE_CHANGED_WITH_RESOURCE]
    assert len(relations) == 1 and len(relations[0].source_ids) == 2
    assert relations[0].classification == Classification.ASSOCIATED
    assert not verified_edges(result)
    assert all(v.effect == ValueEffect.NOT_ISOLATED for v in result.graph.values)


@REAL_HELM
@pytest.mark.parametrize(
    "before_extra,after_extra,category",
    [
        (False, True, ChangeCategory.ADDED),
        (True, False, ChangeCategory.REMOVED),
    ],
)
def test_real_resource_addition_removal(tmp_path, before_extra, after_extra, category):
    before, after = files(tmp_path, {"extra": before_extra}, {"extra": after_extra})
    result = ImpactEngine().analyze(request(before, after))
    assert result.classification == Classification.VERIFIED
    assert len(result.graph.resources) == 1 and result.graph.resources[0].category == category
    assert not result.graph.fields
    assert result.graph.resources[0].id in verified_edges(result)[0].target_ids


@REAL_HELM
def test_real_identity_change_is_remove_and_add(tmp_path):
    before, after = files(tmp_path, {"resourceName": "first"}, {"resourceName": "second"})
    result = ImpactEngine().analyze(request(before, after))
    assert result.classification == Classification.VERIFIED
    assert {n.category for n in result.graph.resources} == {
        ChangeCategory.ADDED,
        ChangeCategory.REMOVED,
    }
    assert not result.graph.fields


@REAL_HELM
def test_real_equivalent_configuration_formatting_is_stable_and_serialization_order_is_stable(
    tmp_path,
):
    before, after = files(
        tmp_path,
        "replicaCount: 2\nimage: nginx:1.28\n",
        "{image: 'nginx:1.28', replicaCount: 2} # formatting\n",
    )
    result = ImpactEngine().analyze(request(before, after))
    assert result.complete and not result.graph.values and not result.graph.resources
    assert result.classification == Classification.ASSOCIATED
    one = json.dumps(safe_report(ImpactEngine().analyze(request())), sort_keys=True)
    two = json.dumps(safe_report(ImpactEngine().analyze(request())), sort_keys=True)
    assert one == two
    assert json.loads(one)["schema_version"] == "valuetrace.impact/v1"


@REAL_HELM
def test_real_nondeterminism_is_inconclusive(tmp_path):
    before, after = files(
        tmp_path, {"randomize": True, "replicaCount": 1}, {"randomize": True, "replicaCount": 3}
    )
    result = ImpactEngine().analyze(request(before, after))
    assert not result.complete and result.classification == Classification.INCONCLUSIVE
    assert result.diagnostics == (Diagnostic.NON_REPRODUCIBLE,)
    assert not verified_edges(result)


@REAL_HELM
def test_real_sensitive_manifests_sources_and_errors_never_leave_internal_data(tmp_path):
    chart = tmp_path / "private-chart-path"
    shutil.copytree(FIXTURE, chart)
    (chart / "templates/private.yaml").write_text(
        'apiVersion: v1\nkind: Secret\nmetadata: {name: "private-object"}\n'
        "stringData:\n  private-dynamic-key: {{ .Values.payload | quote }}\n"
    )
    before, after = files(
        tmp_path, {"payload": "private-before-value"}, {"payload": "private-after-value"}
    )
    req = replace(request(before, after), render=RenderRequest(chart, helm_executable=HELM))
    result = ImpactEngine().analyze(req)
    assert result.classification == Classification.VERIFIED
    text = json.dumps(safe_report(result)) + repr(result) + repr(result.graph)
    for private in (
        str(tmp_path),
        "private-object",
        "private-dynamic-key",
        "payload",
        "private-before-value",
        "private-after-value",
        "private-before.yaml",
    ):
        assert private not in text
    assert result.graph.fields[0].path == ("stringData", "private-dynamic-key")
    (chart / "templates/private.yaml").write_text('{{ fail "private-helm-error" }}')
    result = ImpactEngine().analyze(req)
    assert result.classification == Classification.INCONCLUSIVE
    assert "private-helm-error" not in json.dumps(safe_report(result))


@REAL_HELM
def test_real_ordered_layers_reuse_full_existing_source_history(tmp_path):
    base = tmp_path / "base.yaml"
    base.write_text("replicaCount: 2\n")
    before, after = files(tmp_path, {"replicaCount": 3}, {"replicaCount": 4})
    result = ImpactEngine().analyze(request((base, *before), (base, *after)))
    assert result.classification == Classification.VERIFIED
    history = result.graph.values[0].before_provenance.history
    assert [a.value_json for path, a in history if path == ("replicaCount",)] == [b"1", b"2", b"3"]


@REAL_HELM
def test_real_public_cli_and_plugin_dispatch(tmp_path, capsys):
    args = [
        "impact",
        str(FIXTURE),
        "--before-values",
        str(FIXTURE / "before.yaml"),
        "--after-values",
        str(FIXTURE / "after.yaml"),
        "--helm-major-version",
        str(MAJOR),
    ]
    assert main([*args, "-o", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["classification"] == "VERIFIED"
    assert main(args) == 0
    assert "/spec/replicas" in capsys.readouterr().out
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
        env=dict(os.environ, HELM_PLUGINS=str(plugin.parent)),
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["classification"] == "VERIFIED"


@pytest.mark.parametrize(
    "fault",
    [
        "object",
        "failed",
        "incomplete",
        "schema",
        "fingerprint",
        "status",
        "identity",
        "unsupported-document",
        "duplicate",
    ],
)
def test_invalid_or_incomplete_adapter_results_cannot_verify(fault):
    def transform(_side, _index, result):
        if fault == "object":
            return object()
        if fault == "failed":
            return replace(result, status=RenderStatus.FAILED)
        if fault == "incomplete":
            return replace(result, complete=False)
        if fault == "schema":
            return replace(result, schema_version="unknown/v2")
        if fault == "fingerprint":
            return replace(result, fingerprint=None)
        if fault == "status":
            return replace(result, status="SUCCESS")
        if fault == "identity":
            return replace(
                result,
                resources=(
                    replace(
                        result.resources[0],
                        identity=ResourceIdentity("apps", "Deployment", "default", "different"),
                    ),
                ),
            )
        if fault == "unsupported-document":
            return replace(
                result,
                resources=(
                    RenderedResource(
                        ResourceIdentity("", "Unknown", "", "example"),
                        {"apiVersion": "v1", "kind": "Unknown", "metadata": {"name": "example"}},
                    ),
                ),
            )
        return replace(result, resources=result.resources * 2)

    result = ImpactEngine(AdapterDouble(transform)).analyze(double_request())
    assert result.classification == Classification.INCONCLUSIVE and not result.complete
    assert not verified_edges(result)
    json.dumps(safe_report(result))


@pytest.mark.parametrize("control", ["namespace", "version", "major", "boolean-type"])
def test_incompatible_controls_cannot_verify(control):
    def transform(side, _index, result):
        if control == "major":
            return replace(result, helm_version="v3.21.4")
        if control == "version" and side:
            return replace(result, helm_version="v4.3.1")
        if control == "namespace" and side:
            return replace(result, context=dict(result.context, namespace="other"))
        if control == "boolean-type":
            return replace(result, context=dict(result.context, include_crds=1))
        return result

    result = ImpactEngine(AdapterDouble(transform)).analyze(double_request())
    assert result.classification == Classification.INCONCLUSIVE
    assert result.diagnostics[0] in (Diagnostic.CONTROL_MISMATCH, Diagnostic.HELM_MAJOR_MISMATCH)


def test_later_observation_controls_require_type_preserving_equivalence():
    def transform(side, index, result):
        if side == 0 and index == 1:
            # Python considers 1 == True; the captured adapter contract does not.
            return replace(result, context=dict(result.context, include_crds=1))
        return result

    result = ImpactEngine(AdapterDouble(transform)).analyze(double_request())
    assert result.classification == Classification.INCONCLUSIVE and not result.complete
    assert result.diagnostics == (Diagnostic.CONTROL_MISMATCH,)
    assert not verified_edges(result)


def test_programmatic_failure_handling_withholds_all_adapter_details():
    result = ImpactEngine(AdapterDouble(fail_prepare=True)).analyze(double_request())
    assert result.classification == Classification.INCONCLUSIVE
    assert "private-prepare-error" not in json.dumps(safe_report(result)) + repr(result)


def test_interleaving_catches_time_drift_that_sequential_groups_would_hide():
    adapter = AdapterDouble()

    def drift(_side, _index, result):
        # Simulate a clock boundary midway through the complete observation budget.
        value = 1 if len(adapter.order) <= 3 else 2
        resources = (
            replace(
                result.resources[0],
                manifest=dict(result.resources[0].manifest, spec={"replicas": value}),
            ),
        )
        return replace(
            result, resources=resources, fingerprint=adapter.semantics.fingerprint(resources)
        )

    adapter.transform = drift
    result = ImpactEngine(adapter).analyze(double_request())
    assert adapter.order == [0, 1, 0, 1, 0, 1]
    assert result.diagnostics == (Diagnostic.NON_REPRODUCIBLE,)


def test_common_capture_is_used_for_resolver_and_both_render_sides(tmp_path):
    chart = tmp_path / "chart"
    shutil.copytree(FIXTURE, chart)
    before, after = files(tmp_path, {"replicaCount": 1}, {"replicaCount": 3})
    adapter = AdapterDouble()

    def edit_original(_side, _index, result):
        after[0].write_text("replicaCount: 99\n")
        (chart / "values.yaml").write_text("replicaCount: 99\n")
        return result

    adapter.transform = edit_original
    req = replace(double_request(before=before, after=after), render=RenderRequest(chart))
    result = ImpactEngine(adapter).analyze(req)
    assert result.complete and result.graph.values[0].after_json == b"3"
    assert adapter.requests[0].chart == adapter.requests[1].chart
    assert not adapter.requests[0].chart.exists()


def test_changed_captured_inputs_are_inconclusive(tmp_path):
    adapter = AdapterDouble()

    def tamper(_side, _index, result):
        (adapter.requests[0].chart / "values.yaml").write_text("replicaCount: 99\n")
        return result

    adapter.transform = tamper
    result = ImpactEngine(adapter).analyze(double_request())
    assert result.diagnostics == (Diagnostic.INPUT_CHANGED,)
    assert not adapter.requests[0].chart.exists()


@pytest.mark.parametrize(
    "limit", [GraphLimits(max_nodes=1), GraphLimits(max_edges=1), GraphLimits(max_value_changes=0)]
)
def test_graph_limits_fail_without_partial_verified_edges(limit):
    result = ImpactEngine(AdapterDouble()).analyze(double_request(limits=limit))
    assert result.classification == Classification.INCONCLUSIVE and not verified_edges(result)


@pytest.mark.parametrize(
    "kind", ["dependencies", "library", "symlink", "archive", "invalid-values"]
)
def test_unsupported_inputs_fail_before_rendering(kind, tmp_path):
    chart = tmp_path / "chart"
    shutil.copytree(FIXTURE, chart)
    before, after = files(tmp_path, {"replicaCount": 1}, {"replicaCount": 3})
    if kind == "dependencies":
        (chart / "charts").mkdir()
        (chart / "charts/unsupported").mkdir()
    elif kind == "library":
        (chart / "Chart.yaml").write_text(
            "apiVersion: v2\nname: example\nversion: 0.1.0\ntype: library\n"
        )
    elif kind == "symlink":
        (chart / "escape").symlink_to(tmp_path)
    elif kind == "archive":
        (chart / "dependency.tgz").write_bytes(b"untrusted")
    else:
        after[0].write_text("private-invalid-value: [bad")
    adapter = AdapterDouble()
    result = ImpactEngine(adapter).analyze(
        replace(double_request(before=before, after=after), render=RenderRequest(chart))
    )
    assert result.classification == Classification.INCONCLUSIVE and not adapter.requests
    assert "private-invalid-value" not in json.dumps(safe_report(result))


def test_cli_usage_and_missing_helm_are_safe(capsys):
    assert main(["impact", str(FIXTURE), "--helm-major-version", "private-argument"]) == 1
    assert "private-argument" not in capsys.readouterr().err
    assert (
        main(
            [
                "impact",
                str(FIXTURE),
                "--helm-major-version",
                "4",
                "--helm-executable",
                "/missing/private-executable",
                "-o",
                "json",
            ]
        )
        == 3
    )
    assert json.loads(capsys.readouterr().out)["classification"] == "INCONCLUSIVE"


@REAL_HELM
def test_multi_resource_association_is_not_a_cartesian_graph(tmp_path):
    chart = tmp_path / "chart"
    shutil.copytree(FIXTURE, chart)
    (chart / "templates/image.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: image}\n"
        "data:\n  image: {{ .Values.image | quote }}\n"
    )
    req = replace(
        request(after=(FIXTURE / "after-multiple.yaml",)),
        render=RenderRequest(chart, helm_executable=HELM),
    )
    result = ImpactEngine().analyze(req)
    assert result.classification == Classification.ASSOCIATED
    relations = [e for e in result.graph.edges if e.kind == EdgeKind.VALUE_CHANGED_WITH_RESOURCE]
    assert len(relations) == 1
    assert len(relations[0].source_ids) == len(relations[0].target_ids) == 2
    assert not verified_edges(result)


@REAL_HELM
def test_joint_no_effect_cannot_be_assigned_to_individual_values(tmp_path):
    chart = tmp_path / "chart"
    shutil.copytree(FIXTURE, chart)
    (chart / "templates/sum.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: sum}\n"
        "data:\n  sum: {{ add .Values.a .Values.b | quote }}\n"
    )
    before, after = files(tmp_path, {"a": 1, "b": 3}, {"a": 2, "b": 2})
    result = ImpactEngine().analyze(
        replace(request(before, after), render=RenderRequest(chart, helm_executable=HELM))
    )
    assert result.complete and result.manifest_difference_observed is False
    assert all(v.effect == ValueEffect.NOT_ISOLATED for v in result.graph.values)
    assert not verified_edges(result)


@REAL_HELM
def test_real_unsupported_document_is_an_inconclusive_impact(tmp_path):
    chart = tmp_path / "chart"
    shutil.copytree(FIXTURE, chart)
    (chart / "templates/list.yaml").write_text(
        "apiVersion: v1\nkind: List\nmetadata: {name: list}\nitems: []\n"
    )
    result = ImpactEngine().analyze(
        replace(request(), render=RenderRequest(chart, helm_executable=HELM))
    )
    assert result.classification == Classification.INCONCLUSIVE and not result.complete
    assert "UNSUPPORTED_RESOURCE_SCOPE" in result.render_diagnostics


def test_unexplained_difference_and_inconsistent_fingerprints_cannot_verify(tmp_path):
    before, after = files(tmp_path, {"replicaCount": 1}, {"replicaCount": 1})
    result = ImpactEngine(AdapterDouble()).analyze(double_request(before=before, after=after))
    assert result.diagnostics == (Diagnostic.UNEXPLAINED_CHANGE,)
    adapter = AdapterDouble(lambda _side, _index, result: replace(result, fingerprint="same"))
    result = ImpactEngine(adapter).analyze(double_request())
    assert result.diagnostics == (Diagnostic.INCONSISTENT_OBSERVATION,)


def test_container_transition_and_too_many_value_changes_fail_safely(tmp_path):
    before, after = files(tmp_path, {"custom": {"x": 1}}, {"custom": "replacement"})
    result = ImpactEngine(AdapterDouble()).analyze(double_request(before=before, after=after))
    assert result.diagnostics == (Diagnostic.UNSUPPORTED_CHANGE,)
    adapter = AdapterDouble()
    result = ImpactEngine(adapter).analyze(
        double_request(
            after=(FIXTURE / "after-multiple.yaml",), limits=GraphLimits(max_value_changes=1)
        )
    )
    assert result.diagnostics == (Diagnostic.VALUE_LIMIT,) and not adapter.requests


def test_expanded_value_bytes_are_bounded_before_resolution(tmp_path):
    value = "x" * 5000
    before, after = files(
        tmp_path,
        "item: &item '" + value + "'\nitems: [" + "*item," * 2000 + "]\n",
        "replicaCount: 3\n",
    )
    adapter = AdapterDouble()
    result = ImpactEngine(adapter).analyze(double_request(before=before, after=after))
    assert result.diagnostics == (Diagnostic.VALUE_LIMIT,) and not adapter.requests


def test_programmatic_import_does_not_load_cli():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from helm_valuetrace.impact import ImpactEngine; "
            "assert 'helm_valuetrace.cli' not in sys.modules",
        ],
        env=dict(os.environ, PYTHONPATH=str(Path(__file__).parents[2] / "src")),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_invalid_private_request_data_is_not_report_metadata():
    result = ImpactEngine(AdapterDouble()).analyze(
        replace(double_request(), samples="private-budget")
    )
    assert result.classification == Classification.INCONCLUSIVE
    assert "private-budget" not in json.dumps(safe_report(result))


@REAL_HELM
def test_canonical_paths_and_scalar_types_do_not_collapse(tmp_path):
    before, after = files(tmp_path, {"a.b": 1, "a": {"b": True}}, {"a.b": True, "a": {"b": 1}})
    result = ImpactEngine().analyze(request(before, after))
    assert result.complete and len(result.graph.values) == 2
    assert {v.path for v in result.graph.values} == {("a.b",), ("a", "b")}
    assert all(v.category == ChangeCategory.TYPE_CHANGED for v in result.graph.values)
