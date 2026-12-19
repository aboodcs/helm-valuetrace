"""Bounded worker transport, independent of Git, GitHub and ambient Helm settings."""

from __future__ import annotations

import os
import selectors
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import asdict
from pathlib import Path

from .filesystem import descriptor_support, relative_parts
from .models import (
    AnalysisLimits,
    AnalysisOutcome,
    AnalysisPolicy,
    SetterInputs,
    SnapshotAnalysisResult,
    SnapshotConfig,
    decode_report,
)
from .report import encode_bounded, failure_report

# Nested bounded workers join the outer worker group so its owner can reap all
# descendants. Ordinary snapshot callers retain their dedicated process group.
_NEW_PROCESS_SESSION: ContextVar[bool] = ContextVar("analysis_new_process_session", default=True)


def _strings(values):
    if not isinstance(values, (tuple, list)) or any(type(value) is not str for value in values):
        raise ValueError("Invalid snapshot configuration")
    return list(values)


def _config(config, major, limits):
    if not isinstance(config, SnapshotConfig) or not isinstance(config.setters, SetterInputs):
        raise ValueError("Invalid snapshot configuration")
    if not isinstance(config.root, (str, Path)):
        raise ValueError("Invalid snapshot configuration")
    relative_parts(config.chart, allow_root=True)
    values = _strings(config.values)
    if len(values) > limits.max_input_files:
        return None
    for value in values:
        relative_parts(value)
    if config.reference_values is not None:
        relative_parts(config.reference_values)
    if config.logical_chart is not None:
        relative_parts(config.logical_chart, allow_root=True)
    chosen = config.helm_major_version if config.helm_major_version is not None else major
    if type(chosen) is not int or chosen not in (3, 4):
        raise ValueError("Invalid Helm semantics")
    setters = {name: _strings(value) for name, value in asdict(config.setters).items()}
    if sum(len(value) for value in setters.values()) > limits.max_assignment_events:
        return None
    return {
        "root": str(Path(config.root).absolute()),
        "chart": config.chart,
        "values": values,
        "reference_values": config.reference_values,
        "logical_chart": config.logical_chart,
        "helm_major_version": chosen,
        "setters": setters,
    }


def _terminate(process, *, kill_group=True):
    if kill_group:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    elif process.poll() is None:
        process.kill()
    process.wait()


def _exchange(
    payload: bytes,
    limits: AnalysisLimits,
    deadline: float,
    *,
    worker_module=None,
    worker_options=None,
):
    # The parent owns cleanup: hard worker termination bypasses child finally blocks.
    # Archive extraction directories also live underneath this private root.
    with tempfile.TemporaryDirectory(prefix="valuetrace-analysis-") as private:
        if worker_module is not None:
            return _exchange_private(
                payload,
                limits,
                deadline,
                private,
                worker_module=worker_module,
                worker_options=worker_options,
            )
        return _exchange_private(payload, limits, deadline, private)


def _exchange_private(
    payload: bytes,
    limits: AnalysisLimits,
    deadline: float,
    private: str,
    *,
    worker_module=None,
    worker_options=None,
):
    package = Path(__file__).resolve().parents[2]
    bootstrap = (
        "import sys; sys.path.insert(0, " + repr(str(package)) + "); "
        "from "
        + (worker_module or "helm_valuetrace.snapshot_analysis.worker")
        + " import main; "
        + "main("
        + repr(worker_options if worker_options is not None else asdict(limits))
        + ", "
        + repr(private)
        + ")"
    )
    new_session = _NEW_PROCESS_SESSION.get()
    process = subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", bootstrap],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd=package,
        env={"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        start_new_session=new_session,
    )
    data = bytearray()
    offset = 0
    try:
        os.set_blocking(process.stdin.fileno(), False)
        os.set_blocking(process.stdout.fileno(), False)
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdin, selectors.EVENT_WRITE)
            selector.register(process.stdout, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None, "EXECUTION_TIME_LIMIT"
                for key, _events in selector.select(remaining):
                    if key.fileobj is process.stdin:
                        try:
                            offset += os.write(
                                process.stdin.fileno(), payload[offset : offset + 65536]
                            )
                        except BrokenPipeError:
                            offset = len(payload)
                        if offset == len(payload):
                            selector.unregister(process.stdin)
                            process.stdin.close()
                    else:
                        chunk = os.read(
                            process.stdout.fileno(),
                            min(65536, limits.max_report_bytes + 1 - len(data)),
                        )
                        if not chunk:
                            selector.unregister(process.stdout)
                        else:
                            data.extend(chunk)
                            if len(data) > limits.max_report_bytes:
                                return None, "WORKER_REPORT_BYTES_LIMIT"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, "EXECUTION_TIME_LIMIT"
            try:
                code = process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                return None, "EXECUTION_TIME_LIMIT"
            if code == 75 or code in (-signal.SIGKILL, -signal.SIGXCPU):
                return None, "WORKER_RESOURCE_LIMIT"
            if code != 0:
                raise RuntimeError("Worker failed")
            return data.decode("ascii"), None
    finally:
        _terminate(process, kill_group=new_session)
        if not process.stdin.closed:
            process.stdin.close()
        process.stdout.close()


def analyze_snapshots(
    base: SnapshotConfig,
    head: SnapshotConfig,
    *,
    helm_major_version: int = 3,
    paths: tuple[str, ...] = (),
    redact_patterns: tuple[str, ...] = (),
    redact_paths: tuple[str, ...] = (),
    redact_literals: tuple[str, ...] = (),
    policy: AnalysisPolicy = AnalysisPolicy(),
    limits: AnalysisLimits = AnalysisLimits(),
    experimental_subcharts: bool = False,
) -> SnapshotAnalysisResult:
    """Analyze prepared local data in an isolated worker; return safe bounded outcomes."""
    try:
        if not isinstance(limits, AnalysisLimits) or not isinstance(policy, AnalysisPolicy):
            raise ValueError("Invalid analysis configuration")
        limits.validate()
        deadline = time.monotonic() + limits.execution_seconds
        if type(helm_major_version) is not int or helm_major_version not in (3, 4):
            raise ValueError("Invalid Helm semantics")
        if type(experimental_subcharts) is not bool:
            raise ValueError("Invalid analysis configuration")
        policy_values = asdict(policy)
        if any(
            type(policy_values[name]) is not bool
            for name in policy_values
            if name != "deny_sources"
        ):
            raise ValueError("Invalid policy configuration")
        policy_values["deny_sources"] = _strings(policy.deny_sources)
        request = {
            "base": _config(base, helm_major_version, limits),
            "head": _config(head, helm_major_version, limits),
            "paths": _strings(paths),
            "redact_patterns": _strings(redact_patterns),
            "redact_paths": _strings(redact_paths),
            "redact_literals": _strings(redact_literals),
            "policy": policy_values,
            "limits": asdict(limits),
            "experimental_subcharts": experimental_subcharts,
        }
        if request["base"] is None or request["head"] is None:
            return decode_report(
                failure_report(AnalysisOutcome.RESOURCE_LIMIT, "INPUT_COUNT_LIMIT")
            )
        encoded = encode_bounded(request, limits.max_total_input_bytes + 65536)
        if encoded is None:
            return decode_report(
                failure_report(AnalysisOutcome.RESOURCE_LIMIT, "INPUT_REQUEST_BYTES_LIMIT")
            )
    except Exception:
        return decode_report(
            failure_report(AnalysisOutcome.INVALID_INPUT, "INVALID_ANALYSIS_CONFIGURATION")
        )
    if not descriptor_support():
        return decode_report(
            failure_report(AnalysisOutcome.INTERNAL_ERROR, "FILESYSTEM_ENFORCEMENT_UNAVAILABLE")
        )
    try:
        document, failure = _exchange(encoded.encode("ascii"), limits, deadline)
        if failure:
            return decode_report(failure_report(AnalysisOutcome.RESOURCE_LIMIT, failure))
        return decode_report(document)
    except Exception:
        return decode_report(
            failure_report(AnalysisOutcome.INTERNAL_ERROR, "ANALYSIS_WORKER_FAILED")
        )
