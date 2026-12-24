"""The app needs the terminal, so no option may read standard input before it opens."""

from __future__ import annotations

import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "option", ["-f=-", "--set-file=a=-", "--set-file=a=/dev/stdin", "--reference-values=/dev/stdin"]
)
def test_the_app_refuses_standard_input_with_a_reason(tmp_path, option):
    (tmp_path / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (tmp_path / "values.yaml").write_text("a: 1\n")
    name, _, value = option.partition("=")
    done = subprocess.run(
        [sys.executable, "-m", "valuetrace_tui", str(tmp_path), name, value, "--no-session"],
        input="b: 2\n",
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 1
    assert "the interactive app needs the terminal on standard input" in done.stderr
