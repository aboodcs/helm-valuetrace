"""Actual local Helm oracles and the existing experimental dependency subset."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import replace

import pytest
import yaml

from helm_valuetrace.snapshot_analysis import (
    AnalysisOutcome,
    SetterInputs,
    SnapshotConfig,
    analyze_snapshots,
)


def chart(root, values):
    directory = root / "chart"
    (directory / "templates").mkdir(parents=True)
    (directory / "Chart.yaml").write_text("apiVersion: v2\nname: app\nversion: 1.0.0\n")
    (directory / "values.yaml").write_text(yaml.safe_dump(values))
    (directory / "templates/values.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: example\ndata:\n"
        "  values: {{ .Values | toJson | quote }}\n"
    )
    return SnapshotConfig(root, "chart")


@pytest.mark.parametrize("major", [3, 4])
def test_snapshot_values_match_actual_locally_selected_helm(tmp_path, major):
    binary = os.environ.get(f"HELM{major}_BIN")
    if not binary:
        pytest.skip(f"HELM{major}_BIN not configured for local oracle")
    defaults = {"replicas": 1, "optional": None, "ports": [80, 443], "literal.key": True}
    base = chart(tmp_path / "base", defaults)
    head = chart(tmp_path / "head", defaults)
    for config in (base, head):
        (config.root / "first.yaml").write_text("replicas: 2\n")
        (config.root / "last.yaml").write_text("replicas: 3\n")
    head = replace(
        head,
        values=("first.yaml", "last.yaml"),
        setters=SetterInputs(set=(r"ports[0]=8080,literal\.key=false",)),
    )
    result = analyze_snapshots(base, head, helm_major_version=major)
    assert result.successful
    oracle = []
    for config in (base, head):
        command = [binary, "template", "example", str(config.root / "chart")]
        for value in config.values:
            command.extend(("-f", str(config.root / value)))
        for setter in config.setters.set:
            command.extend(("--set", setter))
        completed = subprocess.run(command, capture_output=True, text=True, timeout=10, check=True)
        document = yaml.safe_load(completed.stdout)
        oracle.append(json.loads(document["data"]["values"]))
    for entry in result.report.changes:
        assert len(entry.path) == 1
        key = entry.path[0]
        assert entry.before.value == oracle[0][key]
        assert entry.after.value == oracle[1][key]
    assert ("optional" in oracle[0]) == (major == 3)


@pytest.mark.parametrize("major", [3, 4])
def test_supported_local_dependencies_keep_stable_sources(tmp_path, major):
    configs = [chart(tmp_path / name, {"global": {"region": "eu"}}) for name in ("base", "head")]
    for config in configs:
        directory = config.root / "chart"
        (directory / "Chart.yaml").write_text(
            "apiVersion: v2\nname: app\nversion: 1.0.0\ndependencies:\n"
            "  - name: worker\n    version: 1.0.0\n    repository: file://charts/worker\n"
        )
        child = directory / "charts/worker"
        child.mkdir(parents=True)
        (child / "Chart.yaml").write_text("apiVersion: v2\nname: worker\nversion: 1.0.0\n")
        (child / "values.yaml").write_text("replicas: 2\n")
    result = analyze_snapshots(*configs, helm_major_version=major, experimental_subcharts=True)
    assert result.outcome is AnalysisOutcome.CLEAN
    assert result.report.to_dict()["validation"]["base"]["subcharts"] == 1
    changed = replace(configs[1], setters=SetterInputs(set=("worker.replicas=3",)))
    result = analyze_snapshots(configs[0], changed, experimental_subcharts=True)
    entry = next(entry for entry in result.report.changes if entry.key == "worker.replicas")
    assert entry.before.value == 2 and entry.after.value == 3
    assert entry.before.winning_source.source == "chart/charts/worker/values.yaml"


def test_nullable_dependency_metadata_and_normalized_values_paths(tmp_path):
    base, head = [chart(tmp_path / name, {"replicas": 1}) for name in ("base", "head")]
    for config in (base, head):
        metadata = config.root / "chart/Chart.yaml"
        metadata.write_text(metadata.read_text() + "dependencies: null\n")
        (config.root / "env.yaml").write_text("replicas: 2\n")
    result = analyze_snapshots(
        replace(base, values=("./env.yaml",)), replace(head, values=("env.yaml",))
    )
    assert result.outcome is AnalysisOutcome.CLEAN
