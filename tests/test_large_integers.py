"""Integers beyond 2**53 get the value Helm gives them, plus a warning (B4).

Compared with real Helm 3 and Helm 4: the chart prints each value and its Go type.
"""

from __future__ import annotations

import os
import subprocess

import pytest

from helm_valuetrace.cli import main

NUMBERS = {
    "big": "12345678901234567890",
    "neg": "-12345678901234567890",
    "int64max": "9223372036854775807",
    "dec": "123456789012345678901234",
    "near": "9007199254740993",
    "under": "1_000_000_000_000_000_000",
    "h64": "0x7FFFFFFFFFFFFFFF",
    "hu64": "0xFFFFFFFFFFFFFFFF",
    "hbig": "0xFFFFFFFFFFFFFFFFFF",
    "o64": "0o1777777777777777777777",
    "bin": "0b" + "1" * 65,
    "small": "9007199254740992",
}

TEMPLATE = """apiVersion: v1
kind: ConfigMap
metadata: {name: c}
data:
{{- range $k, $v := .Values.ids }}
  {{ $k }}: {{ printf "%s|%v" (kindOf $v) $v | quote }}
{{- end }}
"""


@pytest.fixture
def chart(tmp_path):
    root = tmp_path / "c"
    (root / "templates").mkdir(parents=True)
    (root / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (root / "values.yaml").write_text("ids: {}\n")
    (root / "templates" / "cm.yaml").write_text(TEMPLATE)
    body = "".join(f"  {k}: {v}\n" for k, v in NUMBERS.items())
    (tmp_path / "o.yaml").write_text("ids:\n" + body)
    return root


def helm_view(helm: str, chart) -> dict[str, tuple[str, str]]:
    import yaml

    done = subprocess.run(
        [helm, "template", str(chart), "-f", str(chart.parent / "o.yaml")],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    data = yaml.safe_load(done.stdout)["data"]
    return {k: tuple(v.split("|", 1)) for k, v in data.items()}


def engine_view(capsys, chart) -> tuple[dict, str]:
    import json

    code = main([str(chart), "-f", str(chart.parent / "o.yaml"), "-o", "json"])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    rows = json.loads(captured.out)["values"]
    return {r["key"].split(".", 1)[1]: r["value"] for r in rows}, captured.err


@pytest.mark.parametrize("variable", ["HELM3_BIN", "HELM4_BIN"])
def test_values_match_helm(chart, capsys, variable):
    helm = os.environ.get(variable)
    if not helm:
        pytest.skip(f"{variable} is not set")
    expected = helm_view(helm, chart)
    values, _ = engine_view(capsys, chart)
    for key, (kind, text) in expected.items():
        mine = values[key]
        if kind == "string":
            assert mine == text, key
        else:
            assert kind == "float64" and isinstance(mine, (int, float)), key
            assert float(mine) == float(text), key


def test_each_changed_integer_is_warned_about_with_file_line_and_key(chart, capsys):
    _values, err = engine_view(capsys, chart)
    warned = [line for line in err.splitlines() if line.startswith("Warning: ")]
    names = [k for k in NUMBERS if k != "small"]
    assert len(warned) == len(names)
    for line_number, key in enumerate(NUMBERS, start=2):
        if key != "small":
            assert any(f"o.yaml:{line_number}: ids.{key}: " in w for w in warned), key
    assert "ids.small" not in err  # 2**53 itself is exact
    assert "12345678901234567890" not in err  # the value is never printed
