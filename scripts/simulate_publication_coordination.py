"""Bounded LOCAL process/REST simulation and measurements. No network or credentials."""

from __future__ import annotations

import argparse
import json
import math
import multiprocessing
import statistics
import sys
import tempfile
import time
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.artifact_fixtures import build_acquisition
from tests.coordination_fixtures import (
    attempt_rows,
    expire_leases,
    persistent_client,
    publish_persistent,
    publisher_process,
)
from tests.credential_fixtures import ISSUED_TOKEN, build_issuer
from tests.git_fixtures import LocalGitFixture

from helm_valuetrace.git_analysis import (
    GitComparisonConfig,
    GitSnapshotConfig,
    compare_git_revisions,
)
from helm_valuetrace.github_pr import PRContext
from helm_valuetrace.github_pr.artifact import bundle_result
from helm_valuetrace.github_pr.coordination import (
    CoordinationKey,
    CoordinationLimits,
    SQLiteCoordinationBackend,
)


def verify(bundle, context):
    request, credentials, acquirer, _, _, producers, clock, *_ = build_acquisition(
        context, bundle.artifact, bundle.markdown
    )
    try:
        result = acquirer.acquire(request, credentials)
        approval = result.approval_provider(producer_provider=producers, clock=clock.wall)
        return result, approval, clock
    finally:
        credentials.close()


def workers(paths, context, artifact, approval, number=10, fault=None):
    ctx = multiprocessing.get_context("spawn")
    barrier, queue = ctx.Barrier(number + 1), ctx.Queue()
    processes = [
        ctx.Process(
            target=publisher_process,
            args=(*paths, context, artifact, barrier, queue, fault, approval),
        )
        for _ in range(number)
    ]
    started = time.perf_counter()
    for process in processes:
        process.start()
    try:
        barrier.wait(30)
        outcomes = [queue.get(timeout=30) for _ in processes] if fault != "crash_after" else []
    finally:
        for process in processes:
            process.join(30)
            if process.is_alive():
                process.kill()
                process.join()
    assert all(p.exitcode == (86 if fault == "crash_after" else 0) for p in processes)
    return outcomes, (time.perf_counter() - started) * 1000


def lease_benchmark_worker(path, barrier, output, active, maximum):
    backend = SQLiteCoordinationBackend(
        path, CoordinationLimits(acquisition_seconds=20, backend_seconds=5)
    )
    barrier.wait(30)
    start = time.perf_counter()
    lease = backend.acquire(CoordinationKey(999, 77))
    acquired = (time.perf_counter() - start) * 1000
    with active.get_lock():
        active.value += 1
        maximum.value = max(maximum.value, active.value)
    start = time.perf_counter()
    lease = backend.renew(lease)
    renewed = (time.perf_counter() - start) * 1000
    with active.get_lock():
        active.value -= 1
    start = time.perf_counter()
    assert backend.release(lease)
    output.put((acquired, renewed, (time.perf_counter() - start) * 1000))


def summary(values):
    return {
        "samples": len(values),
        "median_ms": round(statistics.median(values), 3),
        "p95_ms": round(sorted(values)[math.ceil(len(values) * 0.95) - 1], 3),
        "max_ms": round(max(values), 3),
    }


def benchmarks(root):
    path = root / "benchmark.sqlite3"
    backend = SQLiteCoordinationBackend(
        path, CoordinationLimits(acquisition_seconds=20, backend_seconds=5)
    )
    samples = {"acquire": [], "renew": [], "release": [], "recover": []}
    for _ in range(30):
        started = time.perf_counter()
        lease = backend.acquire(CoordinationKey(999, 7))
        samples["acquire"].append((time.perf_counter() - started) * 1000)
        started = time.perf_counter()
        lease = backend.renew(lease)
        samples["renew"].append((time.perf_counter() - started) * 1000)
        started = time.perf_counter()
        assert backend.recover(lease) == ()
        samples["recover"].append((time.perf_counter() - started) * 1000)
        started = time.perf_counter()
        assert backend.release(lease)
        samples["release"].append((time.perf_counter() - started) * 1000)
    ctx = multiprocessing.get_context("spawn")
    barrier, queue = ctx.Barrier(11), ctx.Queue()
    active, maximum = ctx.Value("i", 0), ctx.Value("i", 0)
    processes = [
        ctx.Process(target=lease_benchmark_worker, args=(path, barrier, queue, active, maximum))
        for _ in range(10)
    ]
    for process in processes:
        process.start()
    barrier.wait(30)
    measurements = [queue.get(timeout=30) for _ in processes]
    for process in processes:
        process.join(30)
        assert process.exitcode == 0
    assert maximum.value == 1
    return {
        "sequential": {k: summary(v) for k, v in samples.items()},
        "ten_workers": {
            "acquire": summary([r[0] for r in measurements]),
            "renew": summary([r[1] for r in measurements]),
            "release": summary([r[2] for r in measurements]),
            "maximum_simultaneous_owners": maximum.value,
        },
        "database_bytes": path.stat().st_size,
        "configuration": asdict(backend.limits),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="valuetrace-step8-simulation-") as private:
        root = Path(private)
        repo = LocalGitFixture(root / "repository")
        repo.chart(values="replicas: 1\npassword: STEP8_SECRET_BEFORE\n")
        base = repo.commit()
        repo.write("charts/app/values.yaml", "replicas: 3\npassword: STEP8_SECRET_AFTER\n")
        head = repo.commit()
        context = PRContext(1, "approved-owner", "app", 7, base, head, 1, 22, 33, 1)
        comparison = GitComparisonConfig(
            repo.root, GitSnapshotConfig(base, "charts/app"), GitSnapshotConfig(head, "charts/app")
        )
        bundle = bundle_result(
            compare_git_revisions(comparison, helm_major_version=4),
            context,
            profile="bubblewrap-v1",
        )
        verified, approval, clock = verify(bundle, context)
        receipt = approval.verified_analysis(context, 51)
        paths = (root / "coordination.sqlite3", root / "mock-github.sqlite3")
        client, api, _backend, _, _ = persistent_client(
            *paths, context, verified.artifact, approved_analysis=receipt
        )
        client.approvals = approval
        issuer, request, issuer_api, *_ = build_issuer(context, verified.artifact, clock=clock)
        credential_lease = issuer.issue(request)
        client.http.credentials = credential_lease.for_publisher(request, clock.wall())
        api.expected_token = issuer_api.expected_token
        api.expected_app_jwt = issuer_api.expected_app_jwt
        with patch("tests.coordination_fixtures.INSTALL_TOKEN", ISSUED_TOKEN):
            first = publish_persistent(client, verified.artifact, clock)
        credential_lease.close()
        assert first.status == "created" and api.mutations() == 1
        scenarios = {
            "A_first_publication": {
                "outcome": first.status,
                "mutations": api.mutations(),
                "comments": len(api.documents_now()),
            }
        }
        outcomes, elapsed = workers(paths, context, verified.artifact, receipt)
        assert all(r[0] == "unchanged" for r in outcomes) and api.mutations() == 1
        scenarios["B_ten_identical_retries"] = {
            "outcomes": [r[0] for r in outcomes],
            "mutations": api.mutations(),
            "comments": len(api.documents_now()),
            "wall_ms": round(elapsed, 3),
        }
        repo.write("charts/app/values.yaml", "replicas: 10\npassword: STEP8_SECRET_NEWER\n")
        next_head = repo.commit()
        newer = replace(context, head_sha=next_head, run_id=34)
        new_comparison = replace(comparison, head=replace(comparison.head, revision=next_head))
        new_bundle = bundle_result(
            compare_git_revisions(new_comparison, helm_major_version=4),
            newer,
            profile="bubblewrap-v1",
        )
        new_verified, new_approval, new_clock = verify(new_bundle, newer)
        new_receipt = new_approval.verified_analysis(newer, 51)
        new_client, new_api, _, _, _ = persistent_client(
            *paths, newer, new_verified.artifact, approved_analysis=new_receipt
        )
        new_api.set_context(newer)
        updated = publish_persistent(new_client, new_verified.artifact, new_clock)
        assert updated.status == "updated" and api.mutations() == 2
        scenarios["C_newer_head"] = {
            "outcome": updated.status,
            "mutations": api.mutations(),
            "comments": len(api.documents_now()),
        }
        old_client, _, _, _, _ = persistent_client(
            *paths, context, verified.artifact, approved_analysis=receipt
        )
        old = publish_persistent(old_client, verified.artifact, clock)
        assert old.status == "failed" and old.diagnostic == "PUBLICATION_SUPERSEDED"
        scenarios["D_older_head"] = {
            "outcome": old.status,
            "diagnostic": old.diagnostic,
            "mutations": api.mutations(),
        }
        crash_paths = (root / "crash-coordination.sqlite3", root / "crash-api.sqlite3")
        _, crash_api, _, _, _ = persistent_client(
            *crash_paths, newer, new_verified.artifact, approved_analysis=new_receipt
        )
        workers(crash_paths, newer, new_verified.artifact, new_receipt, 1, "crash_after")
        before = attempt_rows(crash_paths[0])
        expire_leases(crash_paths[0])
        started = time.perf_counter()
        recovered, recovery_ms = workers(crash_paths, newer, new_verified.artifact, new_receipt, 1)
        assert recovered[0][0] == "unchanged" and crash_api.mutations() == 1
        scenarios["E_process_crash_recovery"] = {
            "crash_exit": 86,
            "state_before": before[0][1],
            "replacement": recovered[0][0],
            "state_after": attempt_rows(crash_paths[0])[0][1],
            "mutations": crash_api.mutations(),
            "comments": len(crash_api.documents_now()),
            "replacement_process_wall_ms": round(recovery_ms, 3),
            "recovery_wall_ms": round((time.perf_counter() - started) * 1000, 3),
        }
        blocked_paths = (root / "blocked-coordination.sqlite3", root / "blocked-api.sqlite3")
        blocked, blocked_api, blocked_backend, provider, blocked_clock = persistent_client(
            *blocked_paths, newer, new_verified.artifact, approved_analysis=new_receipt
        )
        moved = blocked_backend.path.with_suffix(".unavailable")
        blocked_backend.path.rename(moved)
        unavailable = publish_persistent(blocked, new_verified.artifact, new_clock)
        moved.rename(blocked_backend.path)
        assert unavailable.diagnostic == "COORDINATION_UNAVAILABLE" and blocked_api.mutations() == 0
        scenarios["F_coordinator_outage"] = {
            "outcome": unavailable.status,
            "diagnostic": unavailable.diagnostic,
            "mutations": blocked_api.mutations(),
        }
        provider.approval = None
        missing = publish_persistent(blocked, new_verified.artifact, new_clock)
        assert missing.status == "failed" and blocked_api.mutations() == 0
        scenarios["G_missing_provenance"] = {
            "outcome": missing.status,
            "diagnostic": missing.diagnostic,
            "mutations": blocked_api.mutations(),
        }
        provider.approval = new_receipt
        blocked_clock.elapsed = 4000
        expired = publish_persistent(blocked, new_verified.artifact, blocked_clock)
        assert expired.status == "failed" and blocked_api.mutations() == 0
        scenarios["H_expired_credentials"] = {
            "outcome": expired.status,
            "diagnostic": expired.diagnostic,
            "mutations": blocked_api.mutations(),
        }
        blocked_clock.elapsed = 0
        credentials = blocked.http.credentials
        blocked.http.credentials = replace(
            credentials, binding=replace(credentials.binding, token_sha256="0" * 64)
        )
        invalid = publish_persistent(blocked, new_verified.artifact, blocked_clock)
        assert invalid.status == "failed" and blocked_api.mutations() == 0
        scenarios["H_invalid_credentials"] = {
            "outcome": invalid.status,
            "diagnostic": invalid.diagnostic,
            "mutations": blocked_api.mutations(),
        }
        document = {
            "scope": (
                "offline; synthetic authenticated services and persistent mocked GitHub; "
                "single-host SQLite only"
            ),
            "scenarios": scenarios,
            "attempt_records": attempt_rows(paths[0]),
            "coordinator_database_bytes": paths[0].stat().st_size,
            "benchmarks": benchmarks(root),
        }
        serialized = json.dumps(document, indent=2)
        assert all(
            secret not in serialized
            for secret in (
                "STEP8_SECRET_BEFORE",
                "STEP8_SECRET_AFTER",
                "STEP8_SECRET_NEWER",
                ISSUED_TOKEN,
            )
        )
        (args.output / "results.json").write_text(serialized + "\n")
        print(serialized)


if __name__ == "__main__":
    main()
