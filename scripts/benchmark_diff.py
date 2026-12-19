"""Bounded, offline resolver/diff benchmarks; each measurement uses a fresh process.

Run with the repository virtualenv. No benchmark reports contain input values.
This is a development measurement tool, not a performance promise or CI threshold.
"""

from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import json
import os
import platform
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKLOADS = (
    "small",
    "medium",
    "large",
    "deep",
    "history",
    "contributors",
    "array",
    "secrets",
    "large-secret",
)


def inputs(workload, changed):
    """Use normal trace_values inputs, including surviving composite contributors."""
    from helm_valuetrace.parsers.set_parser import parse_all_set_arguments

    counts = {"small": (64, 2), "medium": (1000, 8), "large": (5000, 16), "history": (64, 256)}
    if workload in counts:
        keys, layers = counts[workload]
        defaults = {f"key_{i:05d}": 0 for i in range(keys)}
        overrides = [
            (dict.fromkeys(defaults, n + 1), f"layer_{n:03d}.yaml", {}) for n in range(layers)
        ]
        if changed:
            last = dict(overrides[-1][0])
            for key in list(last)[::50]:
                last[key] += 1
            overrides[-1] = (last, overrides[-1][1], {})
        return defaults, overrides, [], keys, layers
    if workload == "deep":
        defaults = {"port": 443 if changed else 80, "password": "BENCHMARK_PRIVATE_CANARY"}
        for i in range(48):
            defaults = {f"level_{i}": defaults}
        return defaults, [], [], 2, 1
    if workload == "contributors":
        defaults = {"ports": [80] * 128}
        setters = [f"ports[{i}]={443 if changed and i == 127 else 80}" for i in range(128)]
        return defaults, [], parse_all_set_arguments(set_args=setters), 1, 128
    if workload == "array":
        items = [{"name": f"worker-{i}", "port": 80} for i in range(4000)]
        if changed:
            items[-1]["port"] = 443
        return {"workers": items}, [], [], 1, 1
    if workload == "secrets":
        defaults = {f"token_{i:04d}": f"BENCHMARK_PRIVATE_{i:04d}_e40718" for i in range(2000)}
        if changed:
            defaults["token_0000"] += "changed"
        return defaults, [], [], 2000, 1
    if workload == "large-secret":
        value = "BENCHMARK_PRIVATE_" + "x" * 1024**2 + ("changed" if changed else "")
        return {"password": value}, [], [], 1, 1
    raise ValueError("Unknown bounded workload")


def measure(workload, changed, engine_source=None):
    try:
        import resource
    except ImportError:
        resource = None
    if resource:
        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
        resource.setrlimit(resource.RLIMIT_CPU, (30, 30))
    sys.path.insert(0, str(ROOT / "src"))
    from helm_valuetrace.core import trace_values
    from helm_valuetrace.diff import compare_traces

    if engine_source:
        loader = importlib.machinery.SourceFileLoader(
            "helm_valuetrace._benchmark_baseline", str(engine_source)
        )
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        compare_traces = module.compare_traces
    left = inputs(workload, False)
    right = inputs(workload, changed)
    start = time.perf_counter()
    before = trace_values(
        left[0], "values.yaml", {}, left[1], extra_set_entries=left[2], helm_major_version=3
    )
    after = trace_values(
        right[0], "values.yaml", {}, right[1], extra_set_entries=right[2], helm_major_version=3
    )
    resolved = time.perf_counter()
    result = compare_traces(before, after)
    compared = time.perf_counter()
    report = json.dumps(result.to_dict(), ensure_ascii=True, allow_nan=False).encode("utf-8")
    serialized = time.perf_counter()
    if not changed:
        assert result.entries == ()
    else:
        assert result.entries
    assert b"BENCHMARK_PRIVATE_" not in report
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss if resource else None
    if peak is not None and platform.system() == "Darwin":
        peak /= 1024
    return {
        "workload": workload,
        "changed": changed,
        "keys": left[3],
        "layers_or_setters": left[4],
        "assignment_records": sum(
            len(records) for trace in (before, after) for records in trace.history.values()
        ),
        "changed_paths": len(result.entries),
        "resolution_seconds": resolved - start,
        "diff_seconds": compared - resolved,
        "serialization_seconds": serialized - compared,
        "peak_rss_mib": peak / 1024 if peak is not None else None,
        "report_bytes": len(report),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workload", action="append", choices=WORKLOADS)
    parser.add_argument("--repeat", type=int, choices=range(1, 6), default=3)
    parser.add_argument(
        "--engine-source", type=Path, help="Optional local baseline diff.py snapshot"
    )
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--changed", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        print(json.dumps(measure(args.workload[0], args.changed, args.engine_source)))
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
                if args.engine_source:
                    command.extend(("--engine-source", str(args.engine_source.resolve())))
                child = subprocess.run(
                    command, capture_output=True, text=True, check=False, timeout=40
                )
                if child.returncode:
                    raise RuntimeError(
                        f"Benchmark worker failed for {workload}, "
                        f"changed={changed}, exit={child.returncode}"
                    )
                samples.append(json.loads(child.stdout))
            row = samples[0].copy()
            for field in (
                "resolution_seconds",
                "diff_seconds",
                "serialization_seconds",
                "peak_rss_mib",
            ):
                row[field] = (
                    statistics.median(sample[field] for sample in samples)
                    if samples[0][field] is not None
                    else None
                )
            rows.append(row)
    print(
        json.dumps(
            {
                "environment": {
                    "python": platform.python_version(),
                    "platform": platform.platform(),
                    "processor": platform.processor(),
                    "cpu_count": os.cpu_count(),
                    "repetitions": args.repeat,
                    "worker_memory_limit_mib": 512,
                    "worker_cpu_limit_seconds": 30,
                },
                "measurements": rows,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
