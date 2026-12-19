"""Multi-document values files: Helm 3 reads only the first document, Helm 4 merges all.

Every expectation here comes from the real Helm binaries (HELM3_BIN / HELM4_BIN),
which render a template that dumps ``.Values``. Checked by hand with Helm 3.21.4
and 4.3.0: Helm 3 uses the first document even when it is empty and never
parses later documents; Helm 4 deep-merges every document and rejects a broken
or non-mapping later document.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BINARIES = {
    3: os.environ.get("HELM3_BIN") or str(Path.home() / ".local/opt/helm3/helm"),
    4: os.environ.get("HELM4_BIN") or shutil.which("helm") or "/usr/bin/helm",
}

FILES = {
    "layered": "nested: {a: 1, b: 2}\nkeep: first\n---\nnested: {a: 3, c: 4}\nkeep: second\n",
    "empty-first": "---\n---\nb: 2\n",
    "comment-first": "# only a comment\n---\nc: 3\n---\nc: 4\n",
    "trailing-separator": "d: 1\n---\n",
    "list-second": "e: 1\n---\n- a list\n",
    "broken-second": "f: 1\n---\nkey: [unclosed\n",
}
DUMP = (
    "kind: ConfigMap\napiVersion: v1\nmetadata: {name: dump}\n"
    "data:\n  values: {{ toJson .Values | quote }}\n"
)


def _major(binary: str) -> int | None:
    try:
        out = subprocess.run(
            [binary, "version", "--template", "{{.Version}}"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout
    except OSError:
        return None
    return int(out.lstrip("v").split(".")[0]) if out.startswith("v") else None


def _require(major: int) -> str:
    binary = BINARIES[major]
    if _major(binary) != major:
        pytest.skip(f"real Helm {major} binary not available")
    return binary


def _chart(tmp_path: Path, values: str = "base: 1\n", child_values: str | None = None) -> Path:
    chart = tmp_path / "chart"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: docs\nversion: 0.1.0\n")
    (chart / "values.yaml").write_text(values)
    (chart / "templates" / "dump.yaml").write_text(DUMP)
    if child_values is not None:
        child = chart / "charts" / "child"
        (child / "templates").mkdir(parents=True)
        (child / "Chart.yaml").write_text("apiVersion: v2\nname: child\nversion: 0.1.0\n")
        (child / "values.yaml").write_text(child_values)
    return chart


def _flat(value, prefix=()):
    if isinstance(value, dict) and value:
        out = {}
        for key, child in value.items():
            out.update(_flat(child, (*prefix, key)))
        return out
    return {prefix: value}


def _helm(binary: str, chart: Path, files: list[Path]):
    result = subprocess.run(
        [binary, "template", "t", str(chart), *[arg for f in files for arg in ("-f", str(f))]],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        return None
    line = next(x for x in result.stdout.splitlines() if x.strip().startswith("values:"))
    return json.loads(json.loads(line.split(":", 1)[1]))


def _valuetrace(chart: Path, files: list[Path], *, helm_bin=None, extra=()):
    env = {k: v for k, v in os.environ.items() if k != "HELM_BIN"}
    if helm_bin is not None:
        env["HELM_BIN"] = helm_bin
        env["PATH"] = str(Path(helm_bin).parent) + os.pathsep + env.get("PATH", "")
    result = subprocess.run(
        [sys.executable, "-m", "helm_valuetrace.cli", str(chart)]
        + [arg for f in files for arg in ("-f", str(f))]
        + ["-o", "json", "--no-redact", *extra],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env=env,
        timeout=120,
        check=False,
    )
    if result.returncode != 0:
        return None
    rows = json.loads(result.stdout)["values"]
    return {tuple(r["path"]): r["value"] for r in rows}


@pytest.mark.parametrize("major", [3, 4])
@pytest.mark.parametrize("name", sorted(FILES))
def test_values_files_match_real_helm(tmp_path, major, name):
    binary = _require(major)
    chart = _chart(tmp_path)
    layer = tmp_path / f"{name}.yaml"
    layer.write_text(FILES[name])
    expected = _helm(binary, chart, [layer])
    actual = _valuetrace(chart, [layer], helm_bin=binary)
    if expected is None:
        assert actual is None  # Helm 4 rejects the file; ValueTrace must too.
    else:
        assert actual == _flat(expected)


@pytest.mark.parametrize("major", [3, 4])
def test_chart_and_subchart_values_yaml_follow_the_same_rule(tmp_path, major):
    binary = _require(major)
    chart = _chart(
        tmp_path,
        values="base: 1\nchild: {x: 1}\n---\nbase: 2\nextra: true\n",
        child_values="yy: 1\n---\nyy: 2\nz: 3\n",
    )
    expected = _helm(binary, chart, [])
    assert expected is not None
    assert _valuetrace(chart, [], helm_bin=binary) == _flat(expected)


def test_explicit_major_selects_the_rule_else_the_helm_on_path(tmp_path, monkeypatch):
    binary3 = _require(3)
    binary4 = _require(4)
    chart = _chart(tmp_path)
    layer = tmp_path / "layered.yaml"
    layer.write_text(FILES["layered"])
    first = _valuetrace(chart, [layer], helm_bin=binary4, extra=("--helm-major-version", "3"))
    merged = _valuetrace(chart, [layer], helm_bin=binary4, extra=("--helm-major-version", "4"))
    assert first[("keep",)] == "first" and ("nested", "c") not in first
    assert merged[("keep",)] == "second" and merged[("nested", "c")] == 4
    # No flag and no HELM_BIN: the helm on PATH decides.
    for binary, expected in ((binary3, first), (binary4, merged)):
        monkeypatch.setenv("PATH", str(Path(binary).parent))
        assert _valuetrace(chart, [layer]) == expected
