"""Without HELM_BIN the command line follows the helm found on PATH."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def chart(tmp_path):
    path = tmp_path / "app"
    path.mkdir()
    (path / "Chart.yaml").write_text("apiVersion: v2\nname: app\nversion: 0.1.0\n")
    # Helm 4 drops a null default, Helm 3 keeps it: the visible difference.
    (path / "values.yaml").write_text("nullable: null\npresent: true\n")
    return path


def fake_helm(folder: Path, body: str) -> Path:
    folder.mkdir()
    helm = folder / "helm"
    helm.write_text("#!/bin/sh\n" + body)
    helm.chmod(0o755)
    return folder


def run(*args, path, helm_bin=None, cwd=ROOT):
    env = {k: v for k, v in os.environ.items() if k != "HELM_BIN"}
    env.update(PATH=str(path), PYTHONPATH=str(ROOT / "src"))
    if helm_bin:
        env["HELM_BIN"] = str(helm_bin)
    return subprocess.run(
        [sys.executable, "-m", "helm_valuetrace.cli", *map(str, args)],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def keys(process):
    assert process.returncode == 0, process.stderr
    return {row["key"] for row in json.loads(process.stdout)["values"]}


@pytest.mark.parametrize("major", [3, 4])
def test_trace_and_diff_follow_the_helm_on_path(chart, tmp_path, major):
    path = fake_helm(tmp_path / "bin", f"echo v{major}.1.2\n")
    assert ("nullable" in keys(run(chart, "-o", "json", path=path))) == (major == 3)
    sides = ("--before-chart", chart, "--after-chart", chart)
    report = json.loads(run("diff", *sides, "-o", "json", path=path).stdout)
    assert report["metadata"]["before_helm_major_version"] == major
    assert report["metadata"]["after_helm_major_version"] == major


def test_explicit_version_and_helm_bin_win_over_path(chart, tmp_path):
    four = fake_helm(tmp_path / "four", "echo v4.0.0\n")
    three = fake_helm(tmp_path / "three", "echo v3.0.0\n")
    assert "nullable" in keys(run(chart, "-o", "json", "--helm-major-version", "3", path=four))
    assert "nullable" in keys(run(chart, "-o", "json", path=four, helm_bin=three / "helm"))


@pytest.mark.parametrize("body", ["exit 1\n", "echo v2.17.0\n", "echo nonsense\n"])
def test_unusable_helm_on_path_falls_back_to_helm_3_and_says_so(chart, tmp_path, body):
    path = fake_helm(tmp_path / "bin", body)
    process = run(chart, "-o", "json", path=path)
    assert "nullable" in keys(process)
    assert "Helm 3 rules" in process.stderr
    assert "--helm-major-version" in process.stderr


def test_no_helm_at_all_uses_helm_3_quietly(chart, tmp_path):
    process = run(chart, "-o", "json", path=tmp_path)
    assert "nullable" in keys(process)
    assert process.stderr == ""


def test_a_helm_file_in_the_current_folder_is_never_run(chart, tmp_path):
    folder = fake_helm(tmp_path / "repo", ": > was-run\necho v4.0.0\n")
    assert "nullable" in keys(run(chart, "-o", "json", path=".", cwd=folder))
    assert not (folder / "was-run").exists()


@pytest.mark.parametrize(
    "major, keep, nullable",
    [(None, "first", True), (3, "first", True), (4, "second", False)],
)
def test_documents_and_null_defaults_follow_the_same_helm(tmp_path, chart, major, keep, nullable):
    """Without any helm both rules are those of Helm 3, never a mix of 3 and 4."""
    layer = tmp_path / "layer.yaml"
    layer.write_text("keep: first\n---\nkeep: second\n")
    folder = tmp_path / "bin"
    if major:
        fake_helm(folder, f"echo v{major}.1.0\n")
    done = run(chart, "-f", layer, "-o", "json", path=folder)
    rows = {row["path"][0]: row["value"] for row in json.loads(done.stdout)["values"]}
    assert rows["keep"] == keep
    assert ("nullable" in rows) is nullable
