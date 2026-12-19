"""The TUI must show what the selected Helm version renders, like the CLI does."""

from __future__ import annotations

import tarfile

import pytest

from valuetrace_tui.core.analysis import run_analysis
from valuetrace_tui.core.config import AnalysisRequest
from valuetrace_tui.core.helm import HelmInfo


@pytest.fixture
def chart(tmp_path):
    root = tmp_path / "parent"
    root.mkdir()
    (root / "Chart.yaml").write_text("apiVersion: v2\nname: parent\nversion: 1.0.0\n")
    (root / "values.yaml").write_text("port: 80\n")
    return root


@pytest.mark.parametrize("major,expected", [(None, 1), (3, 1), (4, 2)])
def test_multi_document_values_file_follows_the_helm_version(chart, tmp_path, major, expected):
    """Helm 3 reads only the first YAML document of a file; Helm 4 merges them all.

    Without any Helm the rules are those of Helm 3.
    """
    user = tmp_path / "user.yaml"
    user.write_text("port: 1\n---\nport: 2\n")
    request = AnalysisRequest(chart=chart, values_files=(user,))
    result = run_analysis(request, helm=HelmInfo(major, None, None, "test"))
    assert result.values["port"] == expected


def test_packaged_dependency_is_shown_and_its_file_stays_readable(chart):
    child = chart.parent / "child"
    child.mkdir()
    (child / "Chart.yaml").write_text("apiVersion: v2\nname: child\nversion: 1.0.0\n")
    (child / "values.yaml").write_text("replicas: 4\n")
    (chart / "charts").mkdir()
    with tarfile.open(chart / "charts/child-1.0.0.tgz", "w:gz") as archive:
        archive.add(child, arcname="child")
    result = run_analysis(AnalysisRequest(chart=chart))
    assert result.values["child"]["replicas"] == 4
    layer = next(layer for layer in result.layers if layer.kind == "subchart-default")
    assert "child-1.0.0.tgz" in layer.label
    assert layer.file.read_text() == "replicas: 4\n"
    folder = layer.file
    del result, layer
    assert not folder.exists()
