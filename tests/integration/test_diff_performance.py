"""Bounded performance smoke checks: resource safety, not machine-speed thresholds."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("workload", ["medium", "history", "contributors", "array", "large-secret"])
def test_bounded_benchmark_worker_produces_safe_correct_report(workload):
    worker = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "benchmark_diff.py"),
            "--worker",
            "--workload",
            workload,
            "--changed",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=40,
    )
    assert worker.returncode == 0, worker.stderr
    metrics = json.loads(worker.stdout)
    assert metrics["changed_paths"] > 0
    assert metrics["assignment_records"] > 0
    assert metrics["resolution_seconds"] >= 0
    assert metrics["diff_seconds"] >= 0
    assert metrics["serialization_seconds"] >= 0
    assert metrics["report_bytes"] > 0
    assert "BENCHMARK_PRIVATE_" not in worker.stdout
