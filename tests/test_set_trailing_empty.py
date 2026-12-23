"""C1: Helm drops ``--set 'c[1].x='`` at the end of a --set string; ValueTrace does not.

This looks like a bug in Helm's --set parser (the same entry followed by ",a=1" is kept), so
it is documented in docs/engine-cli.md ("CLI Overrides"), not copied. These tests pin both
sides: if Helm changes, the Helm test fails and the docs need a look.
"""

from __future__ import annotations

import json
import os
import subprocess

import pytest
import yaml

from helm_valuetrace.cli import main

HELMS = ["HELM3_BIN", "HELM4_BIN"]


@pytest.fixture
def chart(tmp_path):
    root = tmp_path / "c"
    (root / "templates").mkdir(parents=True)
    (root / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (root / "values.yaml").write_text("c: []\n")
    (root / "templates" / "cm.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: c}\n"
        "data:\n  v: {{ toJson .Values.c | quote }}\n"
    )
    return root


def _helm(variable: str, chart, *args: str):
    helm = os.environ.get(variable)
    if not helm:
        pytest.skip(f"{variable} is not set")
    done = subprocess.run(
        [helm, "template", "r", str(chart), *args], capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stderr
    return json.loads(yaml.safe_load(done.stdout)["data"]["v"])


def _engine(capsys, chart, *args: str):
    assert main([str(chart), *args, "-o", "json"]) == 0
    rows = json.loads(capsys.readouterr().out)["values"]
    return next(row["value"] for row in rows if row["path"] == ["c"])


@pytest.mark.parametrize("set_value", ["c[1].x=", "c[1].x=,a=1"])
def test_valuetrace_always_sets_the_empty_value(chart, capsys, set_value):
    assert _engine(capsys, chart, "--set", set_value) == [None, {"x": ""}]


@pytest.mark.parametrize("variable", HELMS)
def test_helm_drops_it_only_at_the_end(chart, variable):
    assert _helm(variable, chart, "--set", "c[1].x=") == []
    assert _helm(variable, chart, "--set", "c[1].x=,a=1") == [None, {"x": ""}]


@pytest.mark.parametrize("variable", HELMS)
@pytest.mark.parametrize(
    "args", [("--set-literal", "c[1].x="), ("--set-json", 'c[1].x=""')], ids=["literal", "json"]
)
def test_documented_workarounds_agree_with_valuetrace(chart, capsys, variable, args):
    assert _helm(variable, chart, *args) == _engine(capsys, chart, *args) == [None, {"x": ""}]
