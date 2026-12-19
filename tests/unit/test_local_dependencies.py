"""Narrow vendored dependency mode: independent Helm values and provenance oracles."""

import json
import os
import random
import shutil
import subprocess

import pytest
import yaml

from helm_valuetrace.cli import main
from helm_valuetrace.diagnostics.engine import DiagnosticEngine
from helm_valuetrace.impact import Classification, ImpactEngine, ImpactRequest
from helm_valuetrace.rendering import RenderRequest

from .test_impact import HELM, MAJOR, REAL_HELM


def chart(tmp_path, *, aliases=("worker",), condition=False, count=1):
    root = tmp_path / "chart"
    (root / "templates").mkdir(parents=True)
    dependencies = []
    defaults = {"rootValue": "root", "global": {"region": "parent"}}
    for index in range(count):
        name = "worker" if count == 1 else f"worker{index}"
        child = root / "charts" / name
        (child / "templates").mkdir(parents=True)
        (child / "Chart.yaml").write_text(f"apiVersion: v2\nname: {name}\nversion: 0.1.0\n")
        (child / "values.yaml").write_text(
            "message: child\nreplicas: 1\npassword: LOCAL_SECRET_CANARY\n"
            "global:\n  region: child\n  childOnly: local\n"
        )
        (child / "templates/config.yaml").write_text(
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: {{ .Chart.Name }}\n"
            "data:\n  message: {{ .Values.message | quote }}\n"
            "  region: {{ .Values.global.region | quote }}\n"
        )
        for alias in aliases if count == 1 else (name,):
            dep = {"name": name, "version": "0.1.0"}
            if alias != name:
                dep["alias"] = alias
            if condition:
                dep["condition"] = f"{alias}.enabled"
            dependencies.append(dep)
            defaults[alias] = {"message": "parent", "enabled": True}
    (root / "Chart.yaml").write_text(
        yaml.safe_dump(
            {"apiVersion": "v2", "name": "parent", "version": "0.1.0", "dependencies": dependencies}
        )
    )
    (root / "values.yaml").write_text(yaml.safe_dump(defaults, sort_keys=False))
    return root


def values(tmp_path, name, data):
    path = tmp_path / name
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    return path


def helm_values(root, tmp_path, files=()):
    """A private observer copy; the analysis chart has no whole-.Values observer."""
    copy = tmp_path / "oracle"
    shutil.copytree(root, copy)
    (copy / "templates/parent-observer.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: parent-observer}\n"
        "data:\n  effective: {{ toJson .Values | quote }}\n"
    )
    proc = subprocess.run(
        [
            HELM,
            "template",
            "valuetrace-check",
            str(copy),
            *[a for p in files for a in ("-f", str(p))],
        ],
        capture_output=True,
        check=True,
        timeout=10,
    )
    observer = next(
        d for d in yaml.safe_load_all(proc.stdout) if d["metadata"]["name"] == "parent-observer"
    )
    return json.loads(observer["data"]["effective"])


def leaves(value, prefix=()):
    if isinstance(value, dict) and value:
        result = {}
        for key, child in value.items():
            result.update(leaves(child, (*prefix, key)))
        return result
    return {prefix: value} if prefix else {}


def trace(root, capsys, files=(), extra=()):
    code = main(
        [
            str(root),
            "--local-dependencies",
            *[a for p in files for a in ("-f", str(p))],
            *extra,
            "-o",
            "json",
        ]
    )
    output = capsys.readouterr()
    assert code == 0, output.err
    return json.loads(output.out)


@REAL_HELM
@pytest.mark.parametrize("aliases", [("worker",), ("backend",), ("east", "west")])
def test_trace_matches_real_helm_and_physical_source_for_aliases(tmp_path, capsys, aliases):
    root = chart(tmp_path, aliases=aliases)
    file = values(tmp_path, "override.yaml", {aliases[0]: {"message": "user"}})
    expected = leaves(helm_values(root, tmp_path, (file,)))
    report = trace(root, capsys, (file,), ("--no-redact",))
    rows = {tuple(row["path"]): row for row in report["values"]}
    assert {p: row["value"] for p, row in rows.items()} == expected
    for alias in aliases:
        row = rows[(alias, "replicas")]
        assert row["source"] == str(root / "charts/worker/values.yaml") + ":2"
        assert row["assignments"][0]["source_type"] == "default"
        assert len(row["assignments"]) == 1
        global_row = rows[(alias, "global", "region")]
        assert global_row["value"] == "parent"
        assert global_row["source"].startswith(str(root / "values.yaml") + ":")
    winner = rows[(aliases[0], "message")]
    assert winner["value"] == "user" and winner["source"] == str(file) + ":2"
    assert [a["value"] for a in winner["assignments"]] == ["child", "parent", "user"]


@REAL_HELM
@pytest.mark.parametrize("enabled", [False, True])
def test_condition_effective_values_match_real_helm(tmp_path, capsys, enabled):
    root = chart(tmp_path, condition=True)
    file = values(tmp_path, "condition.yaml", {"worker": {"enabled": enabled}})
    expected = leaves(helm_values(root, tmp_path, (file,)))
    report = trace(root, capsys, (file,), ("--no-redact",))
    assert {tuple(r["path"]): r["value"] for r in report["values"]} == expected


def impact(root, before=(), after=()):
    return ImpactEngine().analyze(
        ImpactRequest(
            RenderRequest(root, helm_executable=HELM),
            MAJOR,
            tuple(before),
            tuple(after),
            local_dependencies=True,
        )
    )


@REAL_HELM
def test_child_single_change_is_verified_only_after_helm_effective_comparison(tmp_path):
    root = chart(tmp_path, aliases=("east", "west"))
    after = values(tmp_path, "after.yaml", {"east": {"message": "changed"}})
    result = impact(root, after=(after,))
    assert result.complete and result.classification == Classification.VERIFIED
    assert len(result.graph.values) == 1
    assert json.loads(result.before_values_json) == helm_values(root, tmp_path / "before-oracle")
    assert json.loads(result.after_values_json) == helm_values(
        root, tmp_path / "after-oracle", (after,)
    )


@REAL_HELM
def test_global_propagation_is_group_association_not_fabricated_individual_edges(tmp_path):
    root = chart(tmp_path, aliases=("east", "west"))
    after = values(tmp_path, "after.yaml", {"global": {"region": "changed"}})
    result = impact(root, after=(after,))
    assert result.complete and result.classification == Classification.ASSOCIATED
    assert len(result.graph.values) == 3
    assert not any(e.kind.value == "VALUE_IMPACT_VERIFIED" for e in result.graph.edges)


@REAL_HELM
def test_disabled_unused_change_has_no_rendered_effect(tmp_path):
    root = chart(tmp_path, condition=True)
    before = values(tmp_path, "before.yaml", {"worker": {"enabled": False, "message": "old"}})
    after = values(tmp_path, "after.yaml", {"worker": {"enabled": False, "message": "new"}})
    result = impact(root, (before,), (after,))
    assert result.complete and not result.manifest_difference_observed
    assert result.classification == Classification.ASSOCIATED


@REAL_HELM
def test_condition_transition_has_independently_established_effective_changes(tmp_path):
    root = chart(tmp_path, condition=True)
    before = values(tmp_path, "before.yaml", {"worker": {"enabled": False}})
    result = impact(root, (before,))
    assert result.complete and result.manifest_difference_observed
    assert json.loads(result.before_values_json) == helm_values(
        root, tmp_path / "before-oracle", (before,)
    )
    assert json.loads(result.after_values_json) == helm_values(root, tmp_path / "after-oracle")


@REAL_HELM
def test_multiple_independent_children_are_not_individually_verified(tmp_path):
    root = chart(tmp_path, count=2)
    after = values(
        tmp_path, "after.yaml", {"worker0": {"message": "a"}, "worker1": {"message": "b"}}
    )
    result = impact(root, after=(after,))
    assert result.complete and result.classification == Classification.ASSOCIATED
    assert len(result.graph.values) == 2


@REAL_HELM
def test_diagnose_child_service_selector_regression(tmp_path):
    root = chart(tmp_path)
    child = root / "charts/worker"
    (child / "templates/workload.yaml").write_text(
        "apiVersion: apps/v1\nkind: Deployment\nmetadata: {name: consumer}\n"
        "spec:\n  selector: {matchLabels: {app: stable}}\n  template:\n"
        "    metadata: {labels: {app: stable}}\n"
        "    spec:\n      containers: [{name: app, image: nginx}]\n---\n"
        "apiVersion: v1\nkind: Service\nmetadata: {name: consumer}\n"
        'spec:\n  selector:\n    app: {{ .Values.target | default "stable" | quote }}\n'
        "  ports: [{port: 80}]\n"
    )
    after = values(tmp_path, "after.yaml", {"worker": {"target": "missing"}})
    result = DiagnosticEngine().analyze(impact(root, after=(after,)))
    assert result.complete and len(result.findings) == 1
    assert result.findings[0].rule_id.value == "SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH"


@REAL_HELM
def test_strict_reference_comparison_and_secret_withholding(tmp_path, capsys):
    root = chart(tmp_path)
    reference = values(tmp_path, "reference.yaml", {"worker": {"replicas": 9}})
    report = trace(root, capsys, extra=("--reference-values", str(reference)))
    assert "LOCAL_SECRET_CANARY" not in json.dumps(report)
    assert not report["missing"]


@pytest.mark.parametrize("construct", ["tags", "import-values", "nested", "library", "version"])
def test_unsupported_constructs_fail_closed_with_safe_reason(tmp_path, capsys, construct):
    root = chart(tmp_path)
    path = root / "Chart.yaml"
    meta = yaml.safe_load(path.read_text())
    if construct in ("tags", "import-values"):
        meta["dependencies"][0][construct] = ["PRIVATE_NAME_CANARY"]
        path.write_text(yaml.safe_dump(meta))
    elif construct == "version":
        meta["dependencies"][0]["version"] = "^0.1.0"
        path.write_text(yaml.safe_dump(meta))
    else:
        child = root / "charts/worker/Chart.yaml"
        meta = yaml.safe_load(child.read_text())
        if construct == "library":
            meta["type"] = "library"
        else:
            meta["dependencies"] = [{"name": "PRIVATE_NAME_CANARY", "version": "0.1.0"}]
        child.write_text(yaml.safe_dump(meta))
    code = main([str(root), "--local-dependencies", "-o", "json"])
    output = capsys.readouterr()
    assert code == 3 and "LOCAL_DEPENDENCY_" in output.err
    assert "PRIVATE_NAME_CANARY" not in output.err + output.out


@REAL_HELM
@pytest.mark.parametrize("seed", range(8))
def test_seeded_layering_atomic_lists_and_global_precedence(tmp_path, capsys, seed):
    rng = random.Random(seed)
    root = chart(tmp_path, aliases=("east", "west"))
    child = root / "charts/worker/values.yaml"
    child.write_text(child.read_text() + "nested: {a: 1, b: false}\nitems: [1, 2]\n")
    files = []
    for index in range(3):
        files.append(
            values(
                tmp_path,
                f"layer{index}.yaml",
                {
                    "east": {
                        "nested": {"a": rng.choice([False, 2, "text"])},
                        "items": rng.sample([1, 2, 3], 2),
                        "global": {"region": "child-override"},
                    },
                    "global": {"region": f"root-{rng.randrange(99)}"},
                },
            )
        )
    report = trace(root, capsys, files, ("--no-redact",))
    assert {tuple(r["path"]): r["value"] for r in report["values"]} == leaves(
        helm_values(root, tmp_path, files)
    )


@REAL_HELM
@pytest.mark.parametrize("kind", ["--set", "--set-string", "--set-json"])
def test_child_cli_override_provenance_is_not_a_fabricated_file(tmp_path, capsys, kind):
    root = chart(tmp_path)
    assignment = 'worker.message="literal"' if kind == "--set-json" else "worker.message=literal"
    report = trace(root, capsys, extra=(kind, assignment, "--no-redact"))
    row = next(r for r in report["values"] if r["key"] == "worker.message")
    assert row["value"] == "literal" and row["source_type"] != "default"
    copy = tmp_path / "oracle"
    shutil.copytree(root, copy)
    (copy / "templates/observer.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: observer}\n"
        "data:\n  effective: {{ toJson .Values | quote }}\n"
    )
    output = subprocess.run(
        [HELM, "template", "example", str(copy), kind, assignment],
        capture_output=True,
        check=True,
        timeout=10,
    )
    obj = next(d for d in yaml.safe_load_all(output.stdout) if d["metadata"]["name"] == "observer")
    assert json.loads(obj["data"]["effective"])["worker"]["message"] == row["value"]


@pytest.mark.parametrize(
    "variation",
    [
        "missing",
        "symlink",
        "fifo",
        "archive",
        "limit",
        "null",
        "nested-null",
        "container",
        "nested-global",
        "condition",
        "alias-collision",
    ],
)
def test_input_boundaries_fail_before_any_trusted_observation(tmp_path, capsys, variation):
    root = chart(tmp_path, count=17 if variation == "limit" else 1)
    extra = []
    child = root / "charts/worker"
    if variation == "missing":
        shutil.rmtree(child)
    elif variation in ("symlink", "fifo", "archive"):
        if variation == "symlink":
            secret = tmp_path / "PRIVATE_PATH_CANARY"
            secret.write_text("PRIVATE_CONTENT_CANARY")
            (child / "secret").symlink_to(secret)
        elif variation == "fifo":
            os.mkfifo(child / "PRIVATE_PATH_CANARY")
        else:
            (root / "charts/PRIVATE_PATH_CANARY.tgz").write_bytes(b"not an archive")
    elif variation in ("null", "nested-null", "container", "nested-global"):
        data = {
            "null": {"worker": {"message": None}},
            "nested-null": {"worker": {"items": [{"data": None}]}},
            "container": {"worker": {"message": {"data": "x"}}},
            "nested-global": {"global": {"map": {"data": "x"}}},
        }[variation]
        extra = ["-f", str(values(tmp_path, "input.yaml", data))]
    elif variation in ("condition", "alias-collision"):
        meta = yaml.safe_load((root / "Chart.yaml").read_text())
        meta["dependencies"][0]["condition" if variation == "condition" else "alias"] = (
            "worker.enabled,other.enabled" if variation == "condition" else "global"
        )
        (root / "Chart.yaml").write_text(yaml.safe_dump(meta))
    code = main([str(root), "--local-dependencies", *extra, "-o", "json"])
    output = capsys.readouterr()
    assert code == 3 and not output.out
    assert "PRIVATE_PATH_CANARY" not in output.err and "PRIVATE_CONTENT_CANARY" not in output.err
    result = impact(root)
    # Values-only restrictions apply to supplied files; the unmodified chart is valid there.
    if variation not in ("null", "nested-null", "container", "nested-global"):
        assert not result.complete and not result.observations and not result.graph.values


@REAL_HELM
@pytest.mark.parametrize("engine", ["whynot", "autopsy"])
def test_controlled_mutation_engines_keep_explicit_root_only_boundary(tmp_path, capsys, engine):
    root = chart(tmp_path)
    extra = (
        ["--expect-kind", "Ingress"]
        if engine == "whynot"
        else ["--rule", "SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH"]
    )
    assert main([engine, str(root), "--helm-major-version", str(MAJOR), *extra, "-o", "json"]) == 3
    output = capsys.readouterr()
    assert "LOCAL_DEPENDENCIES_UNSUPPORTED_FOR_CONTROLLED_MUTATION" in output.out
    assert "LOCAL_SECRET_CANARY" not in output.out


@REAL_HELM
def test_undeclared_vendored_child_matches_helm(tmp_path, capsys):
    root = chart(tmp_path)
    meta = yaml.safe_load((root / "Chart.yaml").read_text())
    del meta["dependencies"]
    (root / "Chart.yaml").write_text(yaml.safe_dump(meta))
    report = trace(root, capsys, extra=("--no-redact",))
    assert {tuple(r["path"]): r["value"] for r in report["values"]} == leaves(
        helm_values(root, tmp_path)
    )


def test_repeated_alias_amplification_is_budgeted_before_resolution(tmp_path, capsys, monkeypatch):
    root = chart(tmp_path, aliases=tuple(f"alias{i}" for i in range(16)))
    child = root / "charts/worker/values.yaml"
    child.write_text("payload: " + "x" * 600000 + "\n")

    def forbidden(**kwargs):
        pytest.fail("Expanded logical dependency budget must be charged before trace_values")

    monkeypatch.setattr("helm_valuetrace.core.trace_values", forbidden)
    assert main([str(root), "--local-dependencies", "-o", "json"]) == 3
    output = capsys.readouterr()
    assert "LOCAL_DEPENDENCY_LIMIT" in output.err and not output.out


def test_autopsy_api_cannot_opt_in_to_unverified_dependency_mutations(tmp_path):
    from helm_valuetrace.autopsy import AutopsyEngine, AutopsyRequest
    from helm_valuetrace.diagnostics.models import RuleId

    request = ImpactRequest(RenderRequest(chart(tmp_path)), MAJOR, local_dependencies=True)
    result = AutopsyEngine().analyze(
        AutopsyRequest(request, RuleId("SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH"))
    )
    assert not result.one_minimal and not result.observations
    assert [d.value for d in result.diagnostics] == [
        "LOCAL_DEPENDENCIES_UNSUPPORTED_FOR_CONTROLLED_MUTATION"
    ]


@REAL_HELM
def test_dependency_mapping_order_and_comments_do_not_create_impact(tmp_path):
    root = chart(tmp_path, aliases=("east", "west"))
    before = values(tmp_path, "before.yaml", {"east": {"message": "same", "replicas": 2}})
    after = tmp_path / "after.yaml"
    after.write_text("# order is immaterial\neast:\n  replicas: 2\n  message: same\n")
    result = impact(root, (before,), (after,))
    assert result.complete and not result.graph.values and not result.manifest_difference_observed
