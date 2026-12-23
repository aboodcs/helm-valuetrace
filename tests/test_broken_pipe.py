"""A reader that stops early (``| head -1``) ends every command quietly (B1)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def big(tmp_path_factory) -> Path:
    base = tmp_path_factory.mktemp("pipe")
    chart = base / "c"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    text = "".join(f"k{i}:\n  a: v{i}\n  b: {i}\n" for i in range(3000))
    (chart / "values.yaml").write_text(text)
    (base / "o.yaml").write_text(text.replace("a: v1\n", "a: changed\n"))
    return chart


def first_line_then_close(argv: list[str]) -> tuple[int, str]:
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    process = subprocess.Popen(
        [sys.executable, "-m", "helm_valuetrace.cli", *argv],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    assert process.stdout is not None and process.stderr is not None
    process.stdout.readline()
    process.stdout.close()
    error = process.stderr.read().decode()
    return process.wait(timeout=120), error


@pytest.mark.parametrize(
    "extra",
    [
        [],
        ["-o", "json"],
        ["-o", "yaml"],
    ],
)
def test_main_command_ends_quietly(big, extra):
    code, error = first_line_then_close([str(big), *extra])
    assert (code, error) == (141, "")


def test_short_output_that_fits_the_pipe_still_succeeds(big):
    code, error = first_line_then_close([str(big), "--explain", "k1"])
    assert (code, error) in ((0, ""), (141, ""))


@pytest.mark.parametrize("output", ["table", "json"])
def test_diff_ends_quietly(big, output):
    argv = ["diff", "--before-chart", str(big), "--after-chart", str(big)]
    argv += ["--after-values", str(big.parent / "o.yaml"), "-o", output]
    code, error = first_line_then_close(argv)
    assert "Internal error" not in error
    assert (code, error) in ((141, ""), (0, ""))  # a short diff may fit in the pipe
