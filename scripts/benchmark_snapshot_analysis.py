"""Bounded offline analysis measurements, using fresh processes and synthetic data.

Run with .venv/bin/python scripts/benchmark_snapshot_analysis.py --repeat 3.
No benchmark values or private input paths appear in the emitted measurements.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKLOADS = ("small", "medium", "large", "history-limit", "array", "depth-limit")


def measure(workload, changed):
    import resource

    sys.path.insert(0, str(ROOT / "src"))
    from helm_valuetrace.snapshot_analysis import (
        AnalysisLimits,
        AnalysisOutcome,
        SnapshotConfig,
        analyze_snapshots,
    )

    dimensions = {
        "small": (64, 2),
        "medium": (1000, 8),
        "large": (5000, 3),
        "history-limit": (1000, 30),
        "array": (1, 0),
        "depth-limit": (1, 0),
    }
    keys, layers = dimensions[workload]
    with tempfile.TemporaryDirectory(prefix="valuetrace-snapshot-benchmark-") as directory:
        configs = []
        for index, side in enumerate(("base", "head")):
            root = Path(directory) / side
            chart = root / "chart"
            chart.mkdir(parents=True)
            (chart / "Chart.yaml").write_text("apiVersion: v2\nname: synthetic\nversion: 1.0.0\n")
            values = "".join(f"key_{number:05d}: 0\n" for number in range(keys))
            if workload == "array":
                values = "workers:\n" + "".join(
                    f"  - name: worker-{number}\n    port: "
                    f"{443 if changed and index == 1 and number == 3999 else 80}\n"
                    for number in range(4000)
                )
            elif workload == "depth-limit":
                values = "".join(" " * number + f"level{number}:\n" for number in range(40))
                values += " " * 40 + "port: 80\n"
            (chart / "values.yaml").write_text(values)
            files = []
            for layer in range(layers):
                name = f"layer-{layer:03d}.yaml"
                changing_layer = changed and index == 1 and layer == layers - 1
                (root / name).write_text(
                    "".join(
                        f"key_{number:05d}: "
                        f"{layer + 1 + int(changing_layer and number % 50 == 0)}\n"
                        for number in range(keys)
                    )
                )
                files.append(name)
            configs.append(SnapshotConfig(root, "chart", values=tuple(files)))
        limits = replace(AnalysisLimits(), max_reported_changes=200)
        start = time.perf_counter()
        result = analyze_snapshots(*configs, limits=limits)
        elapsed = time.perf_counter() - start
        doc = result.report.to_dict()
        limited = workload in ("history-limit", "depth-limit")
        expected = (
            AnalysisOutcome.RESOURCE_LIMIT
            if limited
            else AnalysisOutcome.CHANGED
            if changed
            else AnalysisOutcome.CLEAN
        )
        assert result.outcome is expected, doc["diagnostics"]
        assert len(result.report.to_json()) <= limits.max_report_bytes
        peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
        if platform.system() == "Darwin":
            peak /= 1024
        return {
            "workload": workload,
            "changed_input": changed,
            "keys_per_side": keys,
            "layers_per_side": layers,
            "analysis_seconds": elapsed,
            "worker_peak_rss_mib": peak / 1024,
            "report_bytes": len(result.report.to_json()),
            "outcome": result.outcome.value,
            "changed_paths": result.report.summary.changed_paths if result.report.summary else None,
            "truncated": result.report.truncated,
            "diagnostics": doc["diagnostics"],
            "assignment_events": doc["metadata"]["assignment_events"],
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, choices=range(1, 6), default=3)
    parser.add_argument("--workload", action="append", choices=WORKLOADS)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--changed", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        print(json.dumps(measure(args.workload[0], args.changed)))
        return
    rows = []
    for workload in args.workload or WORKLOADS:
        for changed in (False, True):
            samples = []
            for _ in range(args.repeat):
                command = [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "--worker",
                    "--workload",
                    workload,
                ]
                if changed:
                    command.append("--changed")
                completed = subprocess.run(
                    command, capture_output=True, text=True, timeout=40, check=True
                )
                samples.append(json.loads(completed.stdout))
            row = samples[0].copy()
            for field in ("analysis_seconds", "worker_peak_rss_mib"):
                row[field] = statistics.median(sample[field] for sample in samples)
            rows.append(row)
    print(
        json.dumps(
            {
                "environment": {
                    "python": platform.python_version(),
                    "platform": platform.platform(),
                    "cpu_count": os.cpu_count(),
                    "repetitions": args.repeat,
                    "memory_limit_mib": 512,
                    "wall_time_limit_seconds": 30,
                },
                "measurements": rows,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
