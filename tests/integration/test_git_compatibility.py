"""Local Helm oracle, snapshot equivalence and bounded packaging compatibility."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import replace

import pytest
import yaml

from helm_valuetrace.git_analysis import (
    GitComparisonConfig,
    GitSnapshotConfig,
    compare_git_revisions,
)
from helm_valuetrace.snapshot_analysis import (
    AnalysisOutcome,
    SetterInputs,
    SnapshotConfig,
    analyze_snapshots,
)
from tests.git_fixtures import LocalGitFixture


@pytest.mark.parametrize("major", [3, 4])
def test_committed_git_comparison_matches_actual_local_helm(tmp_path, major):
    binary = os.environ.get(f"HELM{major}_BIN")
    if not binary:
        pytest.skip(f"HELM{major}_BIN is not configured")
    repo = LocalGitFixture(tmp_path / "source")
    for name in ("before", "after"):
        repo.chart(
            f"charts/{name}", "replicas: 1\noptional: null\nports: [80,443]\nliteral.key: true\n"
        )
        repo.write(
            f"charts/{name}/templates/render.yaml",
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: example\n"
            "data:\n  values: {{ .Values | toJson | quote }}\n",
        )
    repo.write("env/first.yaml", "replicas: 2\n")
    repo.write("env/last.yaml", "replicas: 3\n")
    commit = repo.commit()
    base = GitSnapshotConfig(commit, "charts/before")
    head = GitSnapshotConfig(
        commit,
        "charts/after",
        ("env/first.yaml", "env/last.yaml"),
        setters=SetterInputs(set=(r"ports[0]=8080,literal\.key=false",)),
    )
    result = compare_git_revisions(
        GitComparisonConfig(repo.root, base, head), helm_major_version=major
    )
    assert result.successful
    oracle = []
    for snapshot in (base, head):
        command = [binary, "template", "fixture", str(repo.root / snapshot.chart)]
        for value in snapshot.values:
            command.extend(("-f", str(repo.root / value)))
        for setter in snapshot.setters.set:
            command.extend(("--set", setter))
        completed = subprocess.run(command, capture_output=True, text=True, check=True, timeout=10)
        oracle.append(json.loads(yaml.safe_load(completed.stdout)["data"]["values"]))
    for entry in result.report.changes:
        assert len(entry.path) == 1
        key = entry.path[0]
        assert entry.before.value == oracle[0][key] and entry.after.value == oracle[1][key]
    assert ("optional" in oracle[0]) == (major == 3)


def test_explicit_per_side_versions_ignore_invoking_environment(tmp_path, monkeypatch):
    repo = LocalGitFixture(tmp_path / "source")
    repo.chart()
    commit = repo.commit()
    monkeypatch.setenv("HELM_BIN", "/missing/private-helm")
    monkeypatch.setenv("GITHUB_WORKSPACE", "/missing/private-workspace")
    result = compare_git_revisions(
        GitComparisonConfig(
            repo.root,
            GitSnapshotConfig(commit, "charts/app", helm_major_version=3),
            GitSnapshotConfig(commit, "charts/app", helm_major_version=4),
        )
    )
    assert result.successful
    assert result.report.to_dict()["changes"][0]["changes"] == ["REMOVED"]
    assert result.report.changes[0].key == "optional"


def test_git_and_prepared_snapshot_entry_contracts_are_identical(tmp_path):
    repo = LocalGitFixture(tmp_path / "source")
    repo.chart()
    commit = repo.commit()
    setter = SetterInputs(set=("replicas=3",))
    git = compare_git_revisions(
        GitComparisonConfig(
            repo.root,
            GitSnapshotConfig(commit, "charts/app"),
            GitSnapshotConfig(commit, "charts/app", setters=setter),
        )
    )
    snapshots = []
    for side in ("base", "head"):
        root = tmp_path / side
        shutil.copytree(repo.root / "charts", root / "charts")
        snapshots.append(SnapshotConfig(root, "charts/app", logical_chart="charts/app"))
    direct = analyze_snapshots(snapshots[0], replace(snapshots[1], setters=setter))
    assert git.outcome is direct.outcome is AnalysisOutcome.CHANGED
    assert git.report.to_dict()["changes"] == direct.report.to_dict()["changes"]
    assert git.report.to_dict()["summary"] == direct.report.to_dict()["summary"]
