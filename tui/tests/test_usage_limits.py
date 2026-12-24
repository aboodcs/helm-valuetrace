"""N1: the usage check can never make Helm use much memory, whatever a template loops over."""

from __future__ import annotations

import dataclasses
import json
import os
import signal
import subprocess
import sys
import threading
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
        # Only a little over 16 MB: with 30 MB Helm sometimes met the memory limit first.
        '{{ if ne (int .Values.size) 3 }}{{ repeat 17000000 "x" }}{{ end }}"}\n',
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


def test_ctrl_c_while_helm_is_being_started_leaves_no_helm_behind(tmp_path, helm_info, monkeypatch):
    # Seen once on a busy machine: the signal came when Helm ran already, but Popen had not
    # returned yet, so nobody knew the process that had to be ended.
    helm = _slow_helm(tmp_path, helm_info)
    pids = tmp_path / "pids"

    class InterruptedPopen(subprocess.Popen):
        def __init__(self, *args, **kw):
            super().__init__(*args, **kw)
            assert _wait_until(lambda: pids.exists() and len(pids.read_text().split()) >= 2)
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.05)

    monkeypatch.setattr(usage.subprocess, "Popen", InterruptedPopen)
    left: list[int] = []
    try:
        with pytest.raises(KeyboardInterrupt):
            usage._run_helm([str(helm), "template"], 60)
        left = [int(p) for p in pids.read_text().split()]
        assert _wait_until(lambda: not any(_alive(p) for p in left), 5), left
    finally:
        usage._STOP.clear()
        for pid in filter(_alive, left):
            os.kill(pid, signal.SIGKILL)


@pytest.mark.parametrize("several", [False, True], ids=["one render", "several renders"])
def test_ctrl_c_is_noticed_while_waiting_for_helm(tmp_path, helm_info, several):
    # A signal that comes just before Python starts to wait does not end the wait. Here
    # another thread gets it, which has the same effect every time.
    helm = _slow_helm(tmp_path, helm_info)
    pids = tmp_path / "pids"
    ended = threading.Event()

    def interrupt():
        _wait_until(lambda: pids.exists() and len(pids.read_text().split()) >= 2)
        signal.pthread_kill(threading.get_ident(), signal.SIGINT)
        if not ended.wait(10):
            usage.stop_all()  # not noticed: end the wait, so that the test fails and goes on

    helper = threading.Thread(target=interrupt)
    helper.start()
    started = time.monotonic()
    try:
        with pytest.raises(KeyboardInterrupt):
            if several:
                report = usage.UsageReport(ok=False)
                usage._render_all(report, str(helm), LOOPS, tmp_path, [{}, {}])
            else:
                usage._run_helm([str(helm), "template"], 60)
        assert time.monotonic() - started < 8
    finally:
        ended.set()
        helper.join()
        usage._STOP.clear()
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
            await wait_for_text(app, pilot, "Unused 3 of")  # Helm adds worker.global: {}

    run(scenario)
    peaks = [json.loads(line)[0] for line in log.read_text().splitlines()]
    assert peaks and max(peaks) < 500 * MB


def test_a_go_crash_at_the_memory_limit_is_named_as_the_limit(tmp_path):
    # Seen with the real Helm in about one of eight runs that reached the limit.
    helm = tmp_path / "helm"
    helm.write_text(
        "#!/bin/sh\necho 'SIGSEGV: segmentation violation' >&2\necho 'PC=0x1 m=3' >&2\nexit 2\n"
    )
    helm.chmod(0o755)
    usage._STOP.clear()  # an earlier test may have ended its check
    with pytest.raises(usage.HelmLimitError, match="more than the limit of 400 MB"):
        usage._run_helm([str(helm)], timeout=20)


# ---- N5: one refused value never ends the test of the others
def test_exactly_the_one_refused_number_of_ten_is_not_tested(tmp_path, helm_info):
    names = [f"n{i}x" for i in range(10)]
    fields = "".join(f"  {n}: {{{{ .Values.{n} | quote }}}}\n" for n in names)
    chart = _chart(
        tmp_path,
        "".join(f"{n}: {i + 20}\n" for i, n in enumerate(names)),
        '{{- if ne (int .Values.n4x) 24 }}{{ fail "n4x must be 24" }}{{ end }}\n'
        f"apiVersion: v1\nkind: ConfigMap\nmetadata: {{name: x}}\ndata:\n{fields}",
    )
    report = usage.build_usage(_analysis(chart, helm_info))
    verdicts = {path_text(p): v for p, v in report.verdict.items()}
    assert verdicts == {n: usage.NOT_PROBED if n == "n4x" else usage.USED for n in names}


EMPTIES = """\
{{- if .Values.refused }}{{ fail "refused must stay empty" }}{{ end }}
{{- if .Values.refusedList }}{{ fail "refusedList must stay empty" }}{{ end }}
apiVersion: v1
kind: ConfigMap
metadata: {name: x, annotations: {{ toJson .Values.annotations }}}
data:
  list: {{ toJson .Values.list | quote }}
  number: {{ .Values.number | quote }}
  {{- with .Values.instead }}
  given: {{ toJson . | quote }}
  {{- else }}
  usual: {{ .Values.usual | quote }}
  {{- end }}
{{- if not .Values.decides }}
---
apiVersion: v1
kind: Secret
metadata: {name: s}
{{- end }}
{{- if .Values.enabled }}
---
apiVersion: v1
kind: Service
metadata: {name: s, labels: {{ toJson .Values.behind }}}
{{- end }}
"""


def test_refused_empty_values_do_not_stop_the_others(tmp_path, helm_info):
    chart = _chart(
        tmp_path,
        "annotations: {}\nlist: []\nrefused: {}\nrefusedList: []\ninstead: {}\nusual: text\n"
        "decides: {}\nenabled: false\nbehind: {}\nnumber: 5\ndead: {}\ndeadList: []\n",
        EMPTIES,
    )
    report = usage.build_usage(_analysis(chart, helm_info))
    assert {path_text(p): v for p, v in report.verdict.items()} == {
        "annotations": usage.USED,
        "list": usage.USED,
        "refused": usage.NOT_PROBED,
        "refusedList": usage.NOT_PROBED,
        "instead": usage.USED,
        "usual": usage.USED,  # shown only while ``instead`` is empty
        "decides": usage.USED,
        "enabled": usage.USED,
        "behind": usage.CONDITIONAL,
        "number": usage.USED,
        "dead": usage.UNUSED,
        "deadList": usage.UNUSED,
    }
    assert report.uses[("decides",)] == [usage.Use("Secret", "decides", usage.HOW_SELECT)]
    assert report.why[("refused",)] == usage.EMPTY_REFUSED


def test_a_switch_that_refuses_an_entry_in_an_empty_map_is_still_tested(tmp_path, helm_info):
    chart = _chart(
        tmp_path,
        "enabled: false\nextra: {}\ntext: a\nother: {}\n",
        '{{- if and .Values.enabled .Values.extra }}{{ fail "no extra when on" }}{{ end }}\n'
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x}\n"
        "data: {e: {{ toJson .Values.extra | quote }}"
        "{{ if .Values.enabled }}, t: {{ .Values.text | quote }}{{ end }}}\n",
    )
    report = usage.build_usage(_analysis(chart, helm_info))
    assert report.of(("enabled",)) == usage.USED
    assert report.of(("text",)) == usage.CONDITIONAL
    # A part of the chart was seen without an entry in it, so "not seen" is not certain.
    assert report.of(("other",)) == usage.UNSURE
    assert report.why[("other",)] == usage.EMPTY_UNSURE


def test_a_switch_behind_another_condition_is_not_called_unused(tmp_path, helm_info):
    # As in the alertmanager chart: ``b.tls`` matters only with ``a`` and ``b.enabled`` together.
    chart = _chart(
        tmp_path,
        "a: {enabled: false}\nb: {enabled: false, tls: false}\ndead: false\n",
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x}\n"
        "data: {x: y{{ if and .Values.a.enabled .Values.b.enabled }}{{ $b := .Values.b }}, "
        "t: t{{ if $b.tls }}ls{{ end }}{{ end }}}\n",
    )
    report = usage.build_usage(_analysis(chart, helm_info))
    assert report.of(("b", "tls")) == usage.CONDITIONAL
    assert report.of(("dead",)) == usage.UNUSED


def test_a_helm_hook_is_not_replaced_by_a_marker(tmp_path, helm_info):
    # Helm drops a manifest with an unknown hook, so the value looked unused.
    chart = _chart(
        tmp_path,
        'notes: {"helm.sh/hook": test-success, plain: text}\n',
        "apiVersion: v1\nkind: ConfigMap\n"
        "metadata: {name: x, annotations: {{ toJson .Values.notes }}}\n",
    )
    report = usage.build_usage(_analysis(chart, helm_info))
    assert report.of(("notes", "helm.sh/hook")) == usage.NOT_PROBED
    assert report.why[("notes", "helm.sh/hook")] == usage.HOOK_VALUE
    assert report.of(("notes", "plain")) == usage.USED


def test_the_limit_on_renders_ends_the_check_with_a_note(tmp_path, helm_info, monkeypatch):
    names = [f"e{i}" for i in range(12)]
    guard = "".join(f'{{{{ if .Values.{n} }}}}{{{{ fail "no" }}}}{{{{ end }}}}' for n in names)
    chart = _chart(
        tmp_path,
        "".join(f"{n}: {{}}\n" for n in names) + "used: text\n",
        guard + "\napiVersion: v1\nkind: ConfigMap\nmetadata: {name: x}\n"
        "data: {u: {{ .Values.used | quote }}}\n",
    )
    monkeypatch.setattr(usage, "MAX_RENDERS", 10)
    report = usage.build_usage(_analysis(chart, helm_info))
    assert report.renders <= 10 and report.of(("used",)) == usage.USED
    assert usage.UNUSED not in report.verdict.values()
    assert any("stopped at its limit of 10 renders" in note for note in report.notes)


def test_two_empty_values_refused_only_together_leave_the_third_tested(tmp_path, helm_info):
    # Found while attacking N5: ``third`` was given up together with ``second``.
    chart = _chart(
        tmp_path,
        "first: {}\nsecond: {}\nthird: {}\n",
        '{{- if and .Values.first .Values.second }}{{ fail "not both" }}{{ end }}\n'
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x}\ndata:\n"
        "  a: {{ toJson .Values.first | quote }}\n  b: {{ toJson .Values.second | quote }}\n"
        "  c: {{ toJson .Values.third | quote }}\n",
    )
    report = usage.build_usage(_analysis(chart, helm_info))
    assert {path_text(p): v for p, v in report.verdict.items()} == {
        "first": usage.USED,
        "second": usage.NOT_PROBED,
        "third": usage.USED,
    }


@pytest.mark.parametrize("value", ["7", "text", "{}"])
def test_too_many_values_of_any_kind_are_refused_before_helm_runs(tmp_path, helm_info, value):
    # For a while only texts were counted: 26,000 numbers then cost a hundred renders.
    chart = _chart(tmp_path, "".join(f"k{i}: {value}\n" for i in range(20_001)), "")
    report = usage.build_usage(_analysis(chart, helm_info))
    assert not report.ok and report.renders == 0
    assert report.reason == "Too many values to probe (20001)."
