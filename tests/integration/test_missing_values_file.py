"""A missing -f/--values file is an input error: exit 1 with a clear message.

Bug: input capture mapped the resulting OSError to
LOCAL_DEPENDENCY_LAYOUT_UNSUPPORTED and exit 3 (chart/dependency error).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "tests" / "fixtures" / "basic"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "helm_valuetrace.cli", *args],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env=dict(os.environ),
        timeout=120,
        check=False,
    )


@pytest.mark.parametrize(
    "extra",
    [(), ("explain", "replicaCount"), ("-o", "json"), ("--helm-major-version", "3")],
)
def test_missing_values_file_exits_1_with_clear_message(tmp_path, extra):
    missing = tmp_path / "missing.yaml"
    result = _run(str(CHART), *extra, "-f", str(missing))
    assert result.returncode == 1, result.stderr
    assert result.stdout == ""
    assert f"Values file not found: {missing}" in result.stderr
    assert "LOCAL_DEPENDENCY" not in result.stderr


def test_missing_second_values_file_is_named(tmp_path):
    present = tmp_path / "present.yaml"
    present.write_text("replicaCount: 2\n")
    missing = tmp_path / "second-missing.yaml"
    result = _run(str(CHART), "-f", str(present), "-f", str(missing))
    assert result.returncode == 1
    assert f"Values file not found: {missing}" in result.stderr


def test_existing_values_file_still_works(tmp_path):
    present = tmp_path / "present.yaml"
    present.write_text("replicaCount: 2\n")
    assert _run(str(CHART), "-f", str(present), "-o", "json").returncode == 0


def test_dangling_symlink_is_a_missing_values_file(tmp_path):
    link = tmp_path / "link.yaml"
    link.symlink_to(tmp_path / "nowhere.yaml")
    result = _run(str(CHART), "-f", str(link))
    assert result.returncode == 1
    assert f"Values file not found: {link}" in result.stderr


def test_symlinked_existing_values_file_still_works(tmp_path):
    target = tmp_path / "target.yaml"
    target.write_text("replicaCount: 3\n")
    link = tmp_path / "link.yaml"
    link.symlink_to(target)
    assert _run(str(CHART), "-f", str(link), "-o", "json").returncode == 0
