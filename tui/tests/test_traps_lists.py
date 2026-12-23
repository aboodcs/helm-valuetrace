"""YAML traps inside lists and in the chart's own defaults (B11)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from valuetrace_tui.core.analysis import run_analysis
from valuetrace_tui.core.config import AnalysisRequest
from valuetrace_tui.core.diagnostics import build_diagnostics

CHART_VALUES = "countries:\n  - NO\n  - SE\nflow: [NO, yes]\nchartFlag: off\nzip: 0123\n"
USER_VALUES = (
    'list:\n  - NO\n  - on\n  - "no"\nnested:\n  - name: x\n    enabled: no\n'
    'inline: [NO, "yes", off]\n'
)


@pytest.fixture
def chart(tmp_path):
    root = tmp_path / "c"
    (root / "templates").mkdir(parents=True)
    (root / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (root / "values.yaml").write_text(CHART_VALUES)
    (root / "templates" / "cm.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: c}\n"
        "data:\n  v: {{ toJson .Values | quote }}\n"
    )
    (tmp_path / "o.yaml").write_text(USER_VALUES)
    return root


def traps(chart: Path, *files: Path):
    a = run_analysis(AnalysisRequest(chart, tuple(files)))
    return {
        (d.severity, d.title, d.source.rpartition(":")[2], d.why)
        for d in build_diagnostics(a)
        if d.category == "yaml trap"
    }


def test_list_items_in_a_values_file_are_warnings(chart):
    found = {t for t in traps(chart, chart.parent / "o.yaml") if t[0] == "warning"}
    assert found == {
        ("warning", "NO is read as false", "2", 'If you meant the text, quote it: - "NO"'),
        ("warning", "on is read as true", "3", 'If you meant the text, quote it: - "on"'),
        ("warning", "no is read as false", "7", 'If you meant the text, quote it: enabled: "no"'),
        (
            "warning",
            "NO is read as false",
            "8",
            'If you meant the text, quote it: "NO" in the list',
        ),
        (
            "warning",
            "off is read as false",
            "8",
            'If you meant the text, quote it: "off" in the list',
        ),
    }  # the quoted "no" and "yes" are not traps


def test_chart_defaults_give_notes_not_warnings(chart):
    found = traps(chart)
    assert {t[0] for t in found} == {"info"}
    assert {(t[1], t[2]) for t in found} == {
        ("NO is read as false", "2"),
        ("NO is read as false", "4"),
        ("yes is read as true", "4"),
        ("off is read as false", "5"),
        ("0123 is read as 83", "6"),
    }


@pytest.mark.parametrize("variable", ["HELM3_BIN", "HELM4_BIN"])
def test_helm_reads_them_as_reported(chart, variable):
    helm = os.environ.get(variable)
    if not helm:
        pytest.skip(f"{variable} is not set")
    done = subprocess.run(
        [helm, "template", str(chart), "-f", str(chart.parent / "o.yaml")],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    seen = json.loads(yaml.safe_load(done.stdout)["data"]["v"])
    assert seen["list"] == [False, True, "no"]
    assert seen["nested"] == [{"name": "x", "enabled": False}]
    assert seen["inline"] == [False, "yes", False]
    assert seen["countries"] == [False, "SE"] and seen["flow"] == [False, True]
    assert seen["chartFlag"] is False and seen["zip"] == 83
