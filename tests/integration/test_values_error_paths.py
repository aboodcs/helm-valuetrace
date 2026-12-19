"""Values-file errors must name the user's file, never the private input snapshot.

Trace copies the chart and every ``-f`` file into a private temporary snapshot
before reading them (``valuetrace-inputs-*``). Error messages built from the
snapshot path pointed at a file that is deleted when the run ends and hid
which of several ``-f`` files was broken.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

SNAPSHOT_MARKER = "valuetrace-inputs-"

CHART_YAML = "apiVersion: v2\nname: demo\nversion: 0.1.0\n"


def _chart(root: Path, values: str = "a: 1\n") -> Path:
    root.mkdir(parents=True)
    (root / "Chart.yaml").write_text(CHART_YAML)
    (root / "values.yaml").write_text(values)
    (root / "templates").mkdir()
    return root


def _run(*args: str | Path, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "helm_valuetrace.cli", *map(str, args)],
        capture_output=True,
        text=True,
        cwd=cwd,
        timeout=60,
        check=False,
    )


BROKEN_VALUES = {
    "unclosed-flow": ("a: [1\n", "Cannot parse YAML from"),
    "tab-indent": ("a:\n\tb: 1\n", "Cannot parse YAML from"),
    "not-utf8": (b"\xff\xfe", "Values file must be UTF-8"),
    "not-a-mapping": ("- 1\n- 2\n", "Top-level YAML value must be a mapping"),
}


@pytest.mark.parametrize("case", sorted(BROKEN_VALUES))
def test_broken_explicit_values_file_is_named_as_given(tmp_path: Path, case: str) -> None:
    content, message = BROKEN_VALUES[case]
    chart = _chart(tmp_path / "chart")
    good = tmp_path / "good.yaml"
    good.write_text("a: 2\n")
    broken = tmp_path / "broken.yaml"
    if isinstance(content, bytes):
        broken.write_bytes(content)
    else:
        broken.write_text(content)

    result = _run(chart, "-f", good, "-f", broken, cwd=tmp_path)

    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    assert message in result.stderr
    assert str(broken) in result.stderr
    assert SNAPSHOT_MARKER not in result.stderr


def test_relative_values_argument_is_shown_as_typed(tmp_path: Path) -> None:
    _chart(tmp_path / "chart")
    (tmp_path / "broken.yaml").write_text("a: [1\n")

    result = _run("chart", "-f", "broken.yaml", cwd=tmp_path)

    assert result.returncode == 1
    assert "Cannot parse YAML from broken.yaml at line 2" in result.stderr
    assert SNAPSHOT_MARKER not in result.stderr


def test_broken_chart_values_names_the_chart_file(tmp_path: Path) -> None:
    chart = _chart(tmp_path / "chart", values="a: [1\n")

    result = _run(chart, cwd=tmp_path)

    assert result.returncode == 1
    assert "Traceback" not in result.stderr
    assert f"Cannot parse YAML from {chart / 'values.yaml'} at line 2" in result.stderr
    assert SNAPSHOT_MARKER not in result.stderr


def test_broken_subchart_values_names_the_subchart_file(tmp_path: Path) -> None:
    chart = _chart(tmp_path / "parent")
    (chart / "Chart.yaml").write_text(
        "apiVersion: v2\nname: parent\nversion: 0.1.0\n"
        "dependencies:\n- name: sub\n  version: 0.1.0\n"
    )
    sub = _chart(chart / "charts" / "sub", values="a: [1\n")
    (sub / "Chart.yaml").write_text("apiVersion: v2\nname: sub\nversion: 0.1.0\n")

    result = _run(chart, cwd=tmp_path)

    assert result.returncode == 3
    assert "Traceback" not in result.stderr
    assert "Malformed values.yaml in subchart sub" in result.stderr
    assert str(chart / "charts" / "sub" / "values.yaml") in result.stderr
    assert SNAPSHOT_MARKER not in result.stderr


def test_successful_trace_sources_are_unchanged(tmp_path: Path) -> None:
    """The fix touches error text only; recorded sources keep their labels."""
    import json

    chart = _chart(tmp_path / "chart")
    override = tmp_path / "override.yaml"
    override.write_text("a: 2\n")

    result = _run(chart, "-f", override, "--output", "json", cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    rows = {row["key"]: row for row in json.loads(result.stdout)["values"]}
    assert rows["a"]["source"] == f"{override}:1"
