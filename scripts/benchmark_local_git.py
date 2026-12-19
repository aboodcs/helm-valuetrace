"""Offline local Git benchmarks with disposable repositories and fixed workloads.

Phase timings measure the same worker pipeline directly in a fresh benchmark
process; public API total includes its separate worker/transport overhead.
No input values, commit messages, private paths or secrets are emitted.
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
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
WORKLOADS = ("small", "medium", "large")


def measure(workload, changed):
    import resource

    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / "src"))
    from tests.git_fixtures import LocalGitFixture

    from helm_valuetrace.git_analysis import (
        GitComparisonConfig,
        GitPreparationLimits,
        GitSnapshotConfig,
        compare_git_revisions,
        worker,
    )
    from helm_valuetrace.git_analysis.prepare import SnapshotPreparer
    from helm_valuetrace.snapshot_analysis import AnalysisLimits
    from helm_valuetrace.snapshot_analysis import runner as snapshot_runner
    from helm_valuetrace.snapshot_analysis.worker import enforcement

    keys, layers, unrelated = {
        "small": (64, 2, 0),
        "medium": (1000, 8, 0),
        "large": (5000, 3, 5000),
    }[workload]
    with tempfile.TemporaryDirectory(prefix="valuetrace-git-benchmark-") as directory:
        repo = LocalGitFixture(Path(directory) / "source")
        defaults = "".join(f"key_{i:05d}: 0\n" for i in range(keys))
        repo.chart(values=defaults)
        names = []
        for layer in range(layers):
            name = f"env/layer-{layer:02}.yaml"
            repo.write(name, "".join(f"key_{i:05d}: {layer + 1}\n" for i in range(keys)))
            names.append(name)
        for number in range(unrelated):
            repo.write(f"unselected-{number:05}.txt", "unselected data\n")
        base = repo.commit("base")
        if changed:
            repo.write(
                names[-1],
                "".join(f"key_{i:05d}: {layers + int(i % 50 == 0)}\n" for i in range(keys)),
            )
        head = repo.commit("head")
        comparison = GitComparisonConfig(
            repo.root,
            GitSnapshotConfig(base, "charts/app", tuple(names)),
            GitSnapshotConfig(head, "charts/app", tuple(names)),
        )
        limits, git_limits = AnalysisLimits(), GitPreparationLimits()
        control = {"analysis": vars(limits), "git": vars(git_limits), "binary": "/usr/bin/git"}
        from helm_valuetrace.git_analysis.runner import _side

        request = {
            "repository": str(repo.root),
            "object_format": "sha1",
            "base": _side(comparison.base, 3, "sha1", limits),
            "head": _side(comparison.head, 3, "sha1", limits),
            "paths": [],
            "redact_patterns": [],
            "redact_paths": [],
            "policy": {
                "strict_unknown": False,
                "strict_schema": False,
                "strict_reference": False,
                "deny_cli_overrides": False,
                "deny_sources": [],
            },
            "experimental_subcharts": False,
            "control": control,
        }
        flags = enforcement(limits)
        durations = {
            "revision_resolution_seconds": 0.0,
            "snapshot_preparation_seconds": 0.0,
            "analysis_seconds": 0.0,
        }
        sizes = {"observed_temp_payload_bytes": 0, "observed_temp_allocated_bytes": 0}

        def timed(function, key):
            def wrapped(*args, **kwargs):
                start = time.perf_counter()
                try:
                    return function(*args, **kwargs)
                finally:
                    durations[key] += time.perf_counter() - start

            return wrapped

        original = snapshot_runner._exchange_private
        previous_tempdir = tempfile.tempdir
        with tempfile.TemporaryDirectory(dir=directory, prefix="direct-") as private:

            def observed_exchange(*args, **kwargs):
                result = original(*args, **kwargs)
                paths = [Path(private), *Path(private).rglob("*")]
                sizes["observed_temp_payload_bytes"] = max(
                    sizes["observed_temp_payload_bytes"],
                    sum(path.stat().st_size for path in paths if path.is_file()),
                )
                sizes["observed_temp_allocated_bytes"] = max(
                    sizes["observed_temp_allocated_bytes"],
                    sum(path.stat().st_blocks * 512 for path in paths),
                )
                return result

            tempfile.tempdir = private
            with (
                patch.object(
                    worker,
                    "resolve_revisions",
                    timed(worker.resolve_revisions, "revision_resolution_seconds"),
                ),
                patch.object(
                    SnapshotPreparer,
                    "prepare",
                    timed(SnapshotPreparer.prepare, "snapshot_preparation_seconds"),
                ),
                patch.object(
                    worker, "analyze_snapshots", timed(worker.analyze_snapshots, "analysis_seconds")
                ),
                patch.object(snapshot_runner, "_exchange_private", observed_exchange),
            ):
                start = time.perf_counter()
                direct = worker.process(request, control, private, flags)
                pipeline_seconds = time.perf_counter() - start
        tempfile.tempdir = previous_tempdir
        start = time.perf_counter()
        public = compare_git_revisions(comparison)
        public_seconds = time.perf_counter() - start
        assert public.successful and public.has_changes == changed
        assert public.report.to_dict()["changes"] == direct.report.to_dict()["changes"]
        assert len(public.report.to_json()) <= limits.max_report_bytes
        return {
            "workload": workload,
            "changed": changed,
            "keys_per_side": keys,
            "layers_per_side": layers,
            "unselected_repository_files": unrelated,
            **durations,
            "worker_pipeline_seconds": pipeline_seconds,
            "public_comparison_seconds": public_seconds,
            **sizes,
            "benchmark_process_peak_rss_mib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            / 1024,
            "child_process_peak_rss_mib": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
            / 1024,
            "report_bytes": len(public.report.to_json()),
            "changed_paths": public.report.summary.changed_paths,
            "git_counters": public.report.to_dict()["metadata"]["git"],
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
                child = subprocess.run(
                    command, capture_output=True, text=True, timeout=60, check=True
                )
                samples.append(json.loads(child.stdout))
            row = samples[0].copy()
            for field in row:
                if field.endswith(("_seconds", "_rss_mib")):
                    row[field] = statistics.median(sample[field] for sample in samples)
            # Object IDs are synthetic fixture identities, not useful benchmark metadata.
            row["git_counters"] = {
                key: value
                for key, value in row["git_counters"].items()
                if key not in ("base_commit", "head_commit")
            }
            rows.append(row)
    print(
        json.dumps(
            {
                "environment": {
                    "python": platform.python_version(),
                    "platform": platform.platform(),
                    "git": subprocess.check_output(
                        ["/usr/bin/git", "--version"], text=True
                    ).strip(),
                    "cpu_count": os.cpu_count(),
                    "repetitions": args.repeat,
                    "memory_limit_mib_per_process": 512,
                },
                "measurements": rows,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
