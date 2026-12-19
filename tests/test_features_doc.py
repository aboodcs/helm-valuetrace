"""docs/FEATURES.md must describe the programs as they are."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_feature_table_is_up_to_date():
    pytest.importorskip("valuetrace_tui", reason="the table covers both programs")
    process = subprocess.run(
        [sys.executable, "scripts/make_features.py", "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert process.returncode == 0, process.stdout + process.stderr
