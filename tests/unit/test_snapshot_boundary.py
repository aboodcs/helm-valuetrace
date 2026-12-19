"""Low-level bounded serialization, file mutation, and worker failure regressions."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from helm_valuetrace._analysis_budget import AnalysisLimitError, ProcessingBudget, budget_scope
from helm_valuetrace.core import ProvenanceHistory, trace_values
from helm_valuetrace.diff import compare_traces
from helm_valuetrace.exceptions import ValueTraceError
from helm_valuetrace.models import Assignment, DiffSource, SourceType
from helm_valuetrace.snapshot_analysis import (
    AnalysisLimits,
    AnalysisOutcome,
    SnapshotConfig,
    analyze_snapshots,
)
from helm_valuetrace.snapshot_analysis.filesystem import SnapshotReader
from helm_valuetrace.snapshot_analysis.models import decode_report
from helm_valuetrace.snapshot_analysis.report import ReportEncoder, encode_bounded, failure_report
from helm_valuetrace.snapshot_analysis.runner import _exchange

CANARY = "BOUNDARY_CANARY_035ae729"
ROOT = Path(__file__).resolve().parents[2]


def budget(**changes):
    return ProcessingBudget(
        **dict(
            max_files=10,
            max_bytes=10000,
            max_file_bytes=1000,
            max_keys=100,
            max_events=100,
            max_depth=10,
            **changes,
        )
    )


def test_file_content_mutation_during_copy_is_rejected(tmp_path, monkeypatch):
    root = tmp_path / "snapshot"
    root.mkdir()
    source = root / "values.yaml"
    source.write_text("replicas: 1\n")
    reader = SnapshotReader(str(root), tmp_path / "private", budget())
    original = os.read
    changed = False

    def mutate(descriptor, size):
        nonlocal changed
        data = original(descriptor, size)
        if not changed and data:
            source.write_text("password: " + CANARY)
            changed = True
        return data

    monkeypatch.setattr(os, "read", mutate)
    try:
        with pytest.raises(ValueTraceError, match="SNAPSHOT_MUTATED"):
            reader.copy_file(("values.yaml",))
    finally:
        reader.close()


def test_manifest_and_root_replacement_are_detected(tmp_path):
    root = tmp_path / "snapshot"
    root.mkdir()
    source = root / "values.yaml"
    source.write_text("replicas: 1\n")
    reader = SnapshotReader(str(root), tmp_path / "private", budget())
    try:
        reader.copy_chart(".")
        source.write_text("replicas: 2\n")
        with pytest.raises(ValueTraceError, match="SNAPSHOT_MUTATED"):
            reader.verify()
        root.rename(tmp_path / "old")
        root.mkdir()
        with pytest.raises(ValueTraceError, match="SNAPSHOT_MUTATED"):
            reader.verify()
    finally:
        reader.close()


def test_contained_symlinks_are_conservatively_rejected(tmp_path):
    root = tmp_path / "snapshot"
    root.mkdir()
    (root / "data").write_text("safe")
    (root / "alias").symlink_to(root / "data")
    reader = SnapshotReader(str(root), tmp_path / "private", budget())
    try:
        with pytest.raises(ValueTraceError, match="UNSUPPORTED"):
            reader.copy_file(("alias",))
    finally:
        reader.close()


def test_assignment_budget_stops_before_history_mutation_and_resets():
    processing = ProcessingBudget(10, 10000, 1000, 100, 1, 10)
    history = ProvenanceHistory()
    assignment = Assignment("values.yaml", SourceType.DEFAULT, None, None, 1)
    with budget_scope(processing):
        history.record(("a",), assignment)
        with pytest.raises(AnalysisLimitError, match="ASSIGNMENT"):
            history.record(("b",), assignment)
        assert len(history.events) == 1 and ("b",) not in history
    history.record(("b",), assignment)
    assert len(history.events) == 2
    assert trace_values({"a": 1, "b": 2}, "values.yaml", {}, []).values == {"a": 1, "b": 2}


@pytest.mark.parametrize(
    "value",
    ["x" * 100000, "🔥" * 10000, "\x00" * 10000, "\x7f" * 10000, {"nested": ["x" * 100000]}],
)
def test_oversized_string_tokens_are_rejected_before_json_encoding(value):
    with patch.object(
        ReportEncoder, "iterencode", side_effect=AssertionError("must not encode oversized token")
    ):
        assert encode_bounded(value, 2048) is None


def test_bounded_json_is_exact_ascii_and_matches_normal_serialization():
    document = {
        "日本語": ["🔥", "line\n", "".join(chr(code) for code in range(256)), True, None, 1, 1.0]
    }
    expected = json.dumps(document, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    assert encode_bounded(document, len(expected)) == expected
    assert encode_bounded(document, len(expected) - 1) is None


def test_streaming_sources_do_not_materialize_all_contributor_dictionaries():
    sources = tuple(
        DiffSource(f"layer{i}.yaml", SourceType.VALUES_FILE, None, None) for i in range(10000)
    )
    with patch.object(
        DiffSource, "to_dict", side_effect=AssertionError("use shallow streaming projection")
    ):
        assert encode_bounded({"sources": sources}, 2048) is None


def test_report_encoder_rejects_raw_assignment_objects_without_values():
    assignment = Assignment(CANARY, SourceType.DEFAULT, None, None, CANARY)
    with pytest.raises(TypeError, match="Unsupported report object") as error:
        encode_bounded(assignment, 2048)
    assert CANARY not in str(error.value)


@pytest.mark.parametrize(
    "failure", ["EXECUTION_TIME_LIMIT", "WORKER_RESOURCE_LIMIT", "WORKER_REPORT_BYTES_LIMIT"]
)
def test_worker_resource_failures_never_become_clean_comparisons(tmp_path, failure):
    config = SnapshotConfig(tmp_path, "chart")
    with patch("helm_valuetrace.snapshot_analysis.runner._exchange", return_value=(None, failure)):
        result = analyze_snapshots(config, config)
    assert result.outcome is AnalysisOutcome.RESOURCE_LIMIT
    assert not result.successful and result.report.summary is None


@pytest.mark.parametrize("response", [CANARY, "{}", '{"status":"clean"}', "[]"])
def test_malformed_worker_output_is_a_safe_internal_failure(tmp_path, response):
    config = SnapshotConfig(tmp_path, "chart")
    with patch("helm_valuetrace.snapshot_analysis.runner._exchange", return_value=(response, None)):
        result = analyze_snapshots(config, config)
    assert result.outcome is AnalysisOutcome.INTERNAL_ERROR
    assert CANARY not in result.report.to_json()


def test_worker_exception_details_and_unsupported_os_are_suppressed(tmp_path):
    config = SnapshotConfig(tmp_path, "chart")
    with patch(
        "helm_valuetrace.snapshot_analysis.runner._exchange", side_effect=RuntimeError(CANARY)
    ):
        result = analyze_snapshots(config, config)
        assert result.outcome is AnalysisOutcome.INTERNAL_ERROR
        assert CANARY not in result.report.to_json()
    with patch("helm_valuetrace.snapshot_analysis.runner.descriptor_support", return_value=False):
        result = analyze_snapshots(config, config)
        assert result.outcome is AnalysisOutcome.INTERNAL_ERROR
        assert not result.successful


def test_failure_protocol_cannot_claim_complete_or_include_partial_changes():
    document = json.loads(failure_report(AnalysisOutcome.RESOURCE_LIMIT, "INPUT_FILES_LIMIT"))
    document["comparison_complete"] = True
    with pytest.raises(ValueError, match="Inconsistent"):
        decode_report(json.dumps(document))


def test_private_literal_redaction_preserves_value_changes_and_legacy_diff_contract():
    before = trace_values({"location": "/private/base/config"}, "values.yaml", {}, [])
    after = trace_values({"location": "/private/head/config"}, "values.yaml", {}, [])
    ordinary = compare_traces(before, after)
    bounded = compare_traces(before, after, redact_literals=("/private/base", "/private/head"))
    assert ordinary.entries[0].before.value == "/private/base/config"
    assert bounded.entries[0].before.value == bounded.entries[0].after.value == "<redacted>/config"
    assert bounded.entries[0].changes == ordinary.entries[0].changes
    assert bounded.entries[0].sensitive


@pytest.mark.parametrize("literals", ["password", [1]])
def test_invalid_literal_rules_do_not_silently_disable_redaction(literals):
    trace = trace_values({}, "values.yaml", {}, [])
    with pytest.raises(ValueTraceError):
        compare_traces(trace, trace, redact_literals=literals)


def test_actual_os_address_space_limit_is_enforced_in_disposable_process():
    pytest.importorskip("resource")
    script = """
import resource, sys
from helm_valuetrace.snapshot_analysis.models import AnalysisLimits
from helm_valuetrace.snapshot_analysis.worker import enforcement
flags = enforcement(AnalysisLimits(memory_bytes=64*1024**2))
assert flags['memory'] and resource.getrlimit(resource.RLIMIT_AS) == (64*1024**2, 64*1024**2)
try:
    bytearray(128*1024**2)
except MemoryError:
    print('memory bounded')
else:
    raise AssertionError('memory budget did not apply')
"""
    completed = subprocess.run(
        [sys.executable, "-c", script],
        env=dict(os.environ, PYTHONPATH=str(ROOT / "src")),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "memory bounded"


def test_deadline_kills_the_real_worker_instead_of_waiting_for_its_output(tmp_path):
    config = SnapshotConfig(tmp_path, "chart")
    result = analyze_snapshots(
        config, config, limits=replace(AnalysisLimits(), execution_seconds=0.001)
    )
    assert result.outcome is AnalysisOutcome.RESOURCE_LIMIT
    assert result.report.to_dict()["diagnostics"][0]["code"] == "EXECUTION_TIME_LIMIT"


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("import time; time.sleep(10)", "EXECUTION_TIME_LIMIT"),
        ("import sys; sys.stdout.write('x'*10000)", "WORKER_REPORT_BYTES_LIMIT"),
        ("import os; os._exit(75)", "WORKER_RESOURCE_LIMIT"),
    ],
)
def test_real_transport_bounds_and_reaps_trusted_test_workers(script, expected, monkeypatch):
    original = subprocess.Popen
    workers = []

    def test_worker(_command, **kwargs):
        worker = original([sys.executable, "-I", "-c", script], **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr("helm_valuetrace.snapshot_analysis.runner.subprocess.Popen", test_worker)
    limits = replace(AnalysisLimits(), max_report_bytes=2048)
    report, failure = _exchange(b"{}", limits, time.monotonic() + 1)
    assert report is None and failure == expected
    assert workers[0].poll() is not None


def test_parent_cleans_private_secret_files_after_forced_worker_termination(tmp_path, monkeypatch):
    import tempfile

    original = tempfile.TemporaryDirectory
    roots = []

    def owned_directory(**kwargs):
        directory = original(dir=tmp_path, **kwargs)
        roots.append(Path(directory.name))
        return directory

    def stopped_worker(_payload, _limits, _deadline, private):
        nested = Path(private) / "archive-extraction"
        nested.mkdir()
        (nested / "values.yaml").write_text("password: " + CANARY)
        return None, "EXECUTION_TIME_LIMIT"

    monkeypatch.setattr(
        "helm_valuetrace.snapshot_analysis.runner.tempfile.TemporaryDirectory", owned_directory
    )
    monkeypatch.setattr(
        "helm_valuetrace.snapshot_analysis.runner._exchange_private", stopped_worker
    )
    report, failure = _exchange(b"{}", AnalysisLimits(), time.monotonic() + 1)
    assert report is None and failure == "EXECUTION_TIME_LIMIT"
    assert roots and all(not root.exists() for root in roots)
