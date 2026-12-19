"""Task 01B regressions for confirmed adapter and execution boundary defects."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from helm_valuetrace.rendering import (
    CheckStatus,
    ExecutionLimits,
    HelmCliRenderer,
    RenderResult,
    RenderStatus,
    SemanticEngine,
    check_reproducibility,
    compare_resources,
)
from helm_valuetrace.rendering.contracts import RenderFailure, ReproducibilityResult, render_context
from helm_valuetrace.rendering.execution import ProcessSpec, execute
from helm_valuetrace.rendering.report import safe_report

from .test_rendering import FakeExecutor, manifest, parse, request


class Adapter:
    def __init__(self, render):
        self.render = render

    @contextlib.contextmanager
    def prepare(self, _request):
        yield self


def test_equal_fingerprints_cannot_hide_semantic_changes():
    req = request(namespace="test")
    results = iter(
        [
            RenderResult(
                RenderStatus.SUCCESS,
                parse(manifest(data={"a": i})),
                fingerprint="same",
                helm_version="v4.3.0",
                context=render_context(req),
                complete=True,
            )
            for i in range(3)
        ]
    )
    result = check_reproducibility(req, Adapter(lambda: next(results)))
    assert result.status == CheckStatus.INCONCLUSIVE
    assert result.diagnostics == ("INCONSISTENT_SEMANTIC_FINGERPRINT",)


@pytest.mark.parametrize("mutate_context", [False, True])
def test_adapter_reusing_mutable_objects_cannot_rewrite_previous_samples(mutate_context):
    semantics = SemanticEngine()
    resources = parse(manifest(data={"a": 0}))
    req = request(namespace="test")
    context = render_context(req)
    count = 0

    def render():
        nonlocal count
        if mutate_context:
            context["kube_version"] = f"1.30.{count}"
        else:
            resources[0].manifest["data"]["a"] = count
        count += 1
        return RenderResult(
            RenderStatus.SUCCESS,
            resources,
            semantics.fingerprint(resources),
            helm_version="v4.3.0",
            context=context,
            complete=True,
        )

    result = check_reproducibility(req, Adapter(render))
    assert result.samples[0].resources[0].manifest["data"]["a"] == 0
    assert result.samples[0].context == render_context(req)
    assert result.status == (
        CheckStatus.INCONCLUSIVE if mutate_context else CheckStatus.DIFFERENCES_OBSERVED
    )


def test_programmatic_comparison_rejects_duplicate_identities():
    resources = parse(manifest())
    with pytest.raises(RenderFailure, match="DUPLICATE_RESOURCE_IDENTITY"):
        compare_resources(resources + resources, resources)


def test_adapter_resource_limit_applies_even_with_equal_fingerprints():
    resources = parse(manifest("a") + b"---\n" + manifest("b"))
    rendered = RenderResult(RenderStatus.SUCCESS, resources, fingerprint="same", complete=True)
    result = check_reproducibility(
        request(limits=ExecutionLimits(max_resources=1)), Adapter(lambda: rendered)
    )
    assert result.status == CheckStatus.INCONCLUSIVE
    assert result.diagnostics == ("RESOURCE_LIMIT",)


def test_malformed_adapter_result_still_has_a_safe_report():
    result = check_reproducibility(request(), Adapter(lambda: object()))
    assert result.status == CheckStatus.INCONCLUSIVE
    assert json.loads(json.dumps(safe_report(result, SemanticEngine())))["status"] == "INCONCLUSIVE"


def test_untrusted_adapter_metadata_cannot_leak_through_safe_report():
    secret = "private-manifest-payload"
    sample = RenderResult(
        RenderStatus.FAILED,
        fingerprint=secret,
        diagnostics=(secret,),
        helm_version=secret,
        context={
            "namespace": secret,
            "release_name": secret,
            "credential": secret,
            "api_versions": [secret],
        },
        limitations=(secret,),
    )
    result = ReproducibilityResult(
        CheckStatus.INCONCLUSIVE, 3, (sample,), diagnostics=(secret,), limitations=(secret,)
    )
    report = json.dumps(safe_report(result, SemanticEngine()))
    assert secret not in report
    assert "WITHHELD" in report


def test_modified_prepared_inputs_are_an_input_failure_not_nondeterminism():
    def mutate(spec):
        (spec.cwd / "chart/values.yaml").write_text("message: tampered\n")

    fake = FakeExecutor(callback=mutate)
    result = check_reproducibility(request(), HelmCliRenderer(fake))
    assert result.status == CheckStatus.INCONCLUSIVE
    assert result.samples[-1].diagnostics == ("PREPARED_INPUT_CHANGED",)
    assert not fake.calls[0].cwd.exists()


def test_timeout_kills_the_recorded_process_group_and_cleans_snapshot(tmp_path):
    # The child forks a worker, then records both PIDs and its group before
    # waiting. A second worker delays its marker write beyond the timeout.
    pid_file = tmp_path / "pids"
    marker = tmp_path / "survived"
    code = (
        "import json,os,pathlib,time\n"
        "pid=os.fork()\n"
        "if pid == 0:\n"
        " time.sleep(0.6)\n"
        f" pathlib.Path({str(marker)!r}).write_text('survived')\n"
        "else:\n"
        f" pathlib.Path({str(pid_file)!r}).write_text(json.dumps([os.getpid(),pid,os.getpgrp()]))\n"
        " time.sleep(30)\n"
    )
    try:
        with pytest.raises(RenderFailure, match="EXECUTION_TIMEOUT"):
            execute(
                ProcessSpec((sys.executable, "-c", code), tmp_path, {}),
                ExecutionLimits(timeout_seconds=0.2),
            )
        parent, child, group = json.loads(pid_file.read_text())
        assert parent == group
        # A killed, unreaped descendant may remain a zombie briefly; it cannot execute.
        deadline = time.monotonic() + 0.5
        for pid in (parent, child):
            proc = Path(f"/proc/{pid}/stat")
            while True:
                try:
                    state = proc.read_text()
                except (FileNotFoundError, ProcessLookupError):
                    break  # The killed process was reaped before this read.
                if state.split(") ", 1)[1].startswith("Z "):
                    break
                assert time.monotonic() < deadline, "Subprocess remains live after termination"
                time.sleep(0.01)
        assert not marker.exists()
    finally:
        if pid_file.exists():
            _parent, child, _group = json.loads(pid_file.read_text())
            with contextlib.suppress(ProcessLookupError):
                os.kill(child, signal.SIGKILL)


def test_failed_render_cleans_prepared_snapshot():
    fake = FakeExecutor([RuntimeError("private-error")])
    result = check_reproducibility(request(), HelmCliRenderer(fake))
    assert result.status == CheckStatus.INCONCLUSIVE
    assert not fake.calls[0].cwd.exists()
    assert "private-error" not in repr(result)


def test_fingerprint_stability_across_prepared_sessions():
    renderer = HelmCliRenderer(FakeExecutor())
    a = check_reproducibility(request(), renderer)
    b = check_reproducibility(replace(request()), renderer)
    assert a.complete and b.complete
    assert a.samples[0].fingerprint == b.samples[0].fingerprint
