"""An ASCII-only terminal gets escaped text, not a crash (C2)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def chart(tmp_path):
    root = tmp_path / "c"
    root.mkdir()
    (root / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (root / "values.yaml").write_text('name: "caf\\u00e9 \\u2615"\n', encoding="utf-8")
    return root


def run(module: str, *argv: str, encoding: str) -> subprocess.CompletedProcess[bytes]:
    env = dict(os.environ, PYTHONIOENCODING=encoding)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(ROOT / "src"), str(ROOT / "tui" / "src"), env.get("PYTHONPATH", "")]
    )
    code = f"import sys; from {module} import main; sys.exit(main(sys.argv[1:]))"
    return subprocess.run(
        [sys.executable, "-c", code, *argv], capture_output=True, env=env, timeout=300
    )


@pytest.mark.parametrize(
    ("module", "extra"),
    [("helm_valuetrace.cli", []), ("valuetrace_tui.cli", ["--report"])],
)
def test_ascii_output_is_escaped(chart, module, extra):
    done = run(module, str(chart), *extra, encoding="ascii")
    assert done.returncode == 0, done.stderr.decode("ascii", "replace")
    assert b"caf\\xe9 \\u2615" in done.stdout
    assert b"UnicodeEncodeError" not in done.stderr


def test_utf8_output_is_unchanged(chart):
    done = run("helm_valuetrace.cli", str(chart), encoding="utf-8")
    assert done.returncode == 0
    assert "caf\u00e9 \u2615" in done.stdout.decode("utf-8")
