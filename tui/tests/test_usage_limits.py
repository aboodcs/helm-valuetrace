"""N1: the usage check can never make Helm use much memory, whatever a template loops over."""

from __future__ import annotations

import dataclasses
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from helpers import main_screen, make_options, press, run, wait_for_text

from valuetrace_tui import cli
from valuetrace_tui.core import usage
from valuetrace_tui.core.analysis import run_analysis
from valuetrace_tui.core.config import AnalysisRequest, RedactionPolicy
from valuetrace_tui.core.engine_api import path_text

pytestmark = pytest.mark.helm

LOOPS = Path(__file__).parent / "fixtures" / "loops-chart"
MB = 1024 * 1024

# Runs the real Helm and writes down its peak memory and its values file. The memory cap
# only protects the machine when the check itself is broken; it is far above the limit.
MEASURING_HELM = """\
#!{python}
import json, resource, subprocess, sys
resource.setrlimit(resource.RLIMIT_AS, (3 * 1024**3, 3 * 1024**3))
code = subprocess.run([{helm!r}, *sys.argv[1:]]).returncode
peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss * 1024
values = open(sys.argv[sys.argv.index("-f") + 1]).read() if "-f" in sys.argv else "null"
with open({log!r}, "a") as log:
    log.write(json.dumps([peak, json.loads(values)]) + "\\n")
sys.exit(code)
"""


@pytest.fixture
def measured(tmp_path, helm_info):
    """``(helm information with a measuring Helm, the log it writes)``."""
    log = tmp_path / "log.jsonl"
    helm = tmp_path / "helm"
    helm.write_text(
        MEASURING_HELM.format(python=sys.executable, helm=helm_info.binary, log=str(log))
    )
    helm.chmod(0o755)
    return dataclasses.replace(helm_info, binary=str(helm)), log


def _analysis(chart: Path, helm_info):
    request = AnalysisRequest(chart, (), (), None, (), False)
    return run_analysis(request, RedactionPolicy(True, (), ()), helm_info)


def _chart(tmp_path: Path, values: str, template: str) -> Path:
    chart = tmp_path / "chart"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text(values)
    (chart / "templates" / "t.yaml").write_text(template)
    return chart


def _numbers(node) -> list[int]:
    if isinstance(node, dict):
        return [n for v in node.values() for n in _numbers(v)]
    if isinstance(node, list):
        return [n for v in node for n in _numbers(v)]
    return [node] if isinstance(node, int) and not isinstance(node, bool) else []


def test_loops_over_numbers_stay_small_and_every_number_has_the_right_verdict(measured):
    helm, log = measured
    report = usage.build_usage(_analysis(LOOPS, helm))
    assert report.ok, report.reason
    runs = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(runs) > 3
    assert max(peak for peak, _values in runs) < 500 * MB
    assert max(n for _peak, values in runs for n in _numbers(values)) <= 8080 + usage.MAX_STEP
    verdict = {path_text(p): v for p, v in report.verdict.items()}
    looped = ("direct", "viaVariable", "viaHelper", "step", "repeat", "rows", "columns", "port")
    assert {k: verdict[k] for k in looped} == dict.fromkeys(looped, usage.USED)
    assert verdict["worker.shards"] == usage.USED
    dead = ("dead.number", "dead.zero", "worker.deadShards")
    assert {k: verdict[k] for k in dead} == dict.fromkeys(dead, usage.UNUSED)


def test_a_number_that_shows_up_names_its_field_and_a_loop_names_what_changes(helm_info):
    report = usage.build_usage(_analysis(LOOPS, helm_info))
    uses = {path_text(p): u for p, u in report.uses.items()}
    assert uses["port"] == [usage.Use("ConfigMap/loops", "data.port", usage.HOW_EXACT)]
    assert uses["repeat"] == [usage.Use("ConfigMap/loops", "data.repeat", usage.HOW_CHANGE)]
    assert uses["worker.shards"][0].resource == "Service/worker-2"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="memory limits need Linux")
def test_helm_is_stopped_at_the_memory_limit_with_a_clear_reason(tmp_path, helm_info):
    # The user's own number is enormous here, so not even the plain chart can be rendered.
    chart = _chart(
        tmp_path,
        "size: 200000000\n",
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x}\n"
        "data: {n: {{ len (until (int .Values.size)) | quote }}}\n",
    )
    report = usage.build_usage(_analysis(chart, helm_info))
    assert not report.ok
    assert "helm needed more than the limit of 400 MB" in report.reason


def test_a_number_that_makes_helm_pass_a_limit_is_not_tested_never_not_seen(tmp_path, helm_info):
    chart = _chart(
        tmp_path,
        "size: 3\nother: 4\ndead: 5\n",
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x}\n"
        'data: {o: {{ .Values.other | quote }}, n: "'
        '{{ if ne (int .Values.size) 3 }}{{ repeat 30000000 "x" }}{{ end }}"}\n',
    )
    report = usage.build_usage(_analysis(chart, helm_info))
    assert report.ok, report.reason
    assert report.of(("size",)) == usage.NOT_PROBED
    assert "helm printed more than the limit of 16 MB" in report.why[("size",)]
    assert report.of(("other",)) == usage.USED and report.of(("dead",)) == usage.UNUSED


def test_a_refused_numeric_password_is_not_printed(tmp_path, capsys):
    chart = _chart(
        tmp_path,
        "password: 12345678\nstrict: false\n",
        '{{ if or .Values.strict (ne (int .Values.password) 12345678) }}{{ fail (print "bad '
        'password " (int .Values.password)) }}{{ end }}\n'
        "apiVersion: v1\nkind: Secret\nmetadata: {name: x}\n"
        "data: {p: {{ .Values.password | toString | b64enc }}}\n",
    )
    assert cli.main([str(chart), "--usage"]) == 0
    out = "".join(capsys.readouterr())
    assert "not tested   password" in out and "bad password" in out
    assert "1234567" not in out


def test_random_and_time_fields_do_not_make_a_dead_number_look_used(tmp_path, helm_info):
    chart = _chart(
        tmp_path,
        "dead: 5\nshown: 6\nloop: 2\n",
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x}\n"
        "data: {r: {{ randAlphaNum 12 | quote }}, t: {{ now | unixEpoch | quote }}, "
        's: {{ .Values.shown | quote }}, l: "{{ repeat (int .Values.loop) "ab" }}"}\n',
    )
    report = usage.build_usage(_analysis(chart, helm_info))
    assert report.of(("dead",)) == usage.UNUSED
    assert report.of(("shown",)) == report.of(("loop",)) == usage.USED


def test_numbers_behind_a_switch_are_conditional(tmp_path, helm_info):
    chart = _chart(
        tmp_path,
        "metrics: {enabled: false, port: 9090, loops: 2}\ndead: 1\n",
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x}\n---\n"
        "{{ if .Values.metrics.enabled }}\napiVersion: v1\nkind: Service\nmetadata: {name: m}\n"
        'spec: {p: {{ .Values.metrics.port }}, l: "{{ repeat (int .Values.metrics.loops) "a" }}"}'
        "\n{{ end }}\n",
    )
    report = usage.build_usage(_analysis(chart, helm_info))
    for key in ("port", "loops"):
        assert report.of(("metrics", key)) == usage.CONDITIONAL
        assert report.when[("metrics", key)] == "only when metrics.enabled=true"
    assert report.of(("dead",)) == usage.UNUSED


def _slow_helm(tmp_path: Path, helm_info) -> Path:
    """A Helm whose ``template`` hangs, with a child of its own."""
    helm = tmp_path / "bin" / "helm"
    helm.parent.mkdir()
    helm.write_text(
        f'#!/bin/sh\n[ "$1" = template ] || exec {helm_info.binary} "$@"\n'
        f"echo $$ >> {tmp_path}/pids\nsleep 300 &\necho $! >> {tmp_path}/pids\nwait\n"
    )
    helm.chmod(0o755)
    return helm


def _wait_until(check, seconds: float = 20) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.05)
    return False


def _alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state != "Z"


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="reads /proc")
@pytest.mark.parametrize("stop", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_stopping_the_command_leaves_no_helm_behind(tmp_path, helm_info, stop):
    helm = _slow_helm(tmp_path, helm_info)
    proc = subprocess.Popen(
        [sys.executable, "-m", "valuetrace_tui", str(LOOPS), "--usage"],
        env={**os.environ, "HELM_BIN": str(helm)},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pids = tmp_path / "pids"
    try:
        assert _wait_until(lambda: pids.exists() and len(pids.read_text().split()) >= 2)
        proc.send_signal(stop)
        assert proc.wait(20) != 0
    finally:
        proc.kill()
    left = [int(p) for p in pids.read_text().split()]
    assert _wait_until(lambda: not any(_alive(p) for p in left), 5), left


def test_closing_the_app_leaves_no_helm_behind(tmp_path, helm_info):
    helm = _slow_helm(tmp_path, helm_info)
    pids = tmp_path / "pids"

    async def scenario():
        options = make_options(files=(), chart=LOOPS)
        options.helm = dataclasses.replace(helm_info, binary=str(helm))
        async with main_screen(options) as (_app, pilot):
            for _ in range(200):
                if pids.exists() and len(pids.read_text().split()) >= 2:
                    break
                await pilot.pause(0.05)
            await press(pilot, "q")

    run(scenario)
    left = [int(p) for p in pids.read_text().split()]
    assert left and _wait_until(lambda: not any(_alive(p) for p in left), 5), left


def test_the_app_stays_small_too(measured):
    helm, log = measured

    async def scenario():
        options = make_options(files=(), chart=LOOPS)
        options.helm = helm
        async with main_screen(options) as (app, pilot):
            await press(pilot, "2")
            await wait_for_text(app, pilot, "Unused 4 of")  # Helm adds worker.global: {}

    run(scenario)
    peaks = [json.loads(line)[0] for line in log.read_text().splitlines()]
    assert peaks and max(peaks) < 500 * MB
