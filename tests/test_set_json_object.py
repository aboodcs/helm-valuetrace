"""``--set-json '{...}'``: Helm 4 merges a whole JSON object, Helm 3 refuses it (B2)."""

from __future__ import annotations

import json
import os
import subprocess

import pytest
import yaml

from helm_valuetrace.cli import main
from helm_valuetrace.exceptions import ValueTraceError
from helm_valuetrace.parsers.set_parser import JsonObjectSet, parse_set_json

CASES = [
    ["--set-json", '{"a":{"b":2}}'],
    ["--set-json", '{"a":{"b":null},"y":[1,2]}'],
    ["--set-json", '{"a":{"b":2}}', "--set-json", "a.c=7"],
    ["--set-json", 'a={"b":9}', "--set-json", '{"a":{"d":1}}'],
    ["--set-json", "{}"],
    ["--set-json", '  {"x":{"k":1}}  '],
    ["-f", "{dir}/f.yaml", "--set-json", '{"a":{"c":8}}'],
    ["-f", "{dir}/f.yaml", "--set-json", '{"a":5}'],
    ["--set-json", '{"a":{}}'],
    ["--set-json", '{"x":{}}'],
    ["--set-json", '{"a":{"b":{"deep":[1,{"z":2}]}}}', "--set", "a.c=1"],
    ["--set-json", '{"a":null}'],
    ["--set-json", '{"n":1.5,"m":10000000000}'],
]


@pytest.fixture
def chart(tmp_path):
    root = tmp_path / "c"
    (root / "templates").mkdir(parents=True)
    (root / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (root / "values.yaml").write_text("a:\n  b: 1\n  c: 3\nx: 1\n")
    (root / "templates" / "cm.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: c}\n"
        "data:\n  v: {{ toJson .Values | quote }}\n"
    )
    (tmp_path / "f.yaml").write_text("a:\n  b: 5\n")
    return root


def _engine_values(capsys, chart, args, major):
    code = main([str(chart), *args, "--helm-major-version", str(major), "-o", "json"])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    out: dict = {}
    for row in json.loads(captured.out)["values"]:
        node = out
        for key in row["path"][:-1]:
            node = node.setdefault(key, {})
        node[row["path"][-1]] = row["value"]
    return out


@pytest.mark.parametrize("case", CASES, ids=[" ".join(c) for c in CASES])
def test_matches_real_helm_4(chart, capsys, case):
    helm = os.environ.get("HELM4_BIN")
    if not helm:
        pytest.skip("HELM4_BIN is not set")
    args = [a.replace("{dir}", str(chart.parent)) for a in case]
    done = subprocess.run(
        [helm, "template", str(chart), *args], capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stderr
    expected = json.loads(yaml.safe_load(done.stdout)["data"]["v"])
    assert _engine_values(capsys, chart, args, 4) == expected


def test_helm_3_refuses_it_and_so_do_we(chart, capsys):
    helm = os.environ.get("HELM3_BIN")
    if not helm:
        pytest.skip("HELM3_BIN is not set")
    done = subprocess.run(
        [helm, "template", str(chart), "--set-json", '{"a":{"b":2}}'],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode != 0 and "failed parsing --set-json" in done.stderr
    code = main([str(chart), "--set-json", '{"a":{"b":2}}', "--helm-major-version", "3"])
    assert code == 1
    assert "works only with Helm 4" in capsys.readouterr().err


@pytest.mark.parametrize("major", [None, 3])
def test_parser_refuses_objects_without_helm_4(major):
    with pytest.raises(ValueTraceError, match="works only with Helm 4"):
        parse_set_json(['{"a":1}'], major)


def test_parser_reads_one_object_under_helm_4():
    (entry,) = parse_set_json(['  {"a":{"b":2}}  '], 4)
    assert isinstance(entry, JsonObjectSet)
    assert (entry.path, entry.value, entry.source_label) == ((), {"a": {"b": 2}}, "--set-json[1]")


@pytest.mark.parametrize("raw", ['{"a":1},b=2', '{"a":1', '{"a":1}}'])
def test_parser_refuses_anything_after_the_object(raw):
    # Helm 4: "failed parsing --set-json data JSON: ..." for each of these.
    with pytest.raises(ValueTraceError, match="invalid JSON object"):
        parse_set_json([raw], 4)


def test_history_names_the_argument(chart, capsys):
    code = main(
        [str(chart), "--set-json", '{"a":{"b":2}}', "--helm-major-version", "4", "--explain", "a.b"]
    )
    assert code == 0
    assert "--set-json[1]: 2 (set-json" in capsys.readouterr().out
