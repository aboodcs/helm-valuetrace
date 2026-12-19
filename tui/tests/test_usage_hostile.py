"""Hostile inputs: the usage probe must degrade to a note, never crash or hang."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from test_usage import _by_name  # noqa: F401

from valuetrace_tui.core import usage
from valuetrace_tui.core.analysis import run_analysis
from valuetrace_tui.core.config import AnalysisRequest, RedactionPolicy


def _make_chart(tmp_path: Path, values: str, template: str) -> Path:
    chart = tmp_path / "c"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 0.1.0\n")
    (chart / "values.yaml").write_text(values)
    (chart / "templates" / "t.yaml").write_text(template)
    return chart


def _run(helm_info, chart: Path):
    req = AnalysisRequest(chart, (), (), None, (), False)
    return usage.build_usage(run_analysis(req, RedactionPolicy(True, (), ()), helm_info))


@pytest.mark.parametrize(
    "values",
    [
        "a: 'ünïcödé ☃ \"quotes\" {{ }}'\nb: |\n  multi\n  line\n",
        "a: " + "x" * 200_000 + "\n",
        "l: [" + ",".join(str(i) for i in range(3000)) + "]\n",
        "a: null\nb: ~\nc: []\nd: {}\n",
        "a: &x {b: 1}\nc: *x\n",
    ],
)
def test_odd_values_do_not_crash(tmp_path, helm_info, values):
    chart = _make_chart(tmp_path, values, "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x}\n")
    report = _run(helm_info, chart)
    assert report is not None  # either a result or ok=False with a reason


def test_chart_that_always_fails_gives_reason(tmp_path, helm_info):
    chart = _make_chart(tmp_path, "a: 1\n", '{{ fail "nope" }}')
    report = _run(helm_info, chart)
    assert not report.ok and report.reason


def test_template_loop_over_probe_number_is_bounded(tmp_path, helm_info):
    chart = _make_chart(
        tmp_path,
        "count: 3\n",
        "{{ range $i := until (int .Values.count) }}---\napiVersion: v1\nkind: ConfigMap\n"
        "metadata:\n  name: c{{ $i }}\n{{ end }}",
    )
    report = _run(helm_info, chart)  # must finish (timeout/fallback), not hang
    assert report.ok or report.reason


def test_symlink_in_chart_is_not_followed_out(tmp_path, helm_info):
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRETVALUE")
    chart = _make_chart(
        tmp_path, "a: 1\n", "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x}\n"
    )
    (chart / "templates" / "leak.yaml").symlink_to(secret)
    report = _run(helm_info, chart)
    blob = repr(report)
    assert "TOPSECRETVALUE" not in blob


def test_user_values_files_untouched(tmp_path, helm_info):
    chart = _make_chart(
        tmp_path, "a: 1\n", "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x}\n"
    )
    before = (chart / "values.yaml").read_bytes()
    stamp = (chart / "values.yaml").stat().st_mtime_ns
    _run(helm_info, chart)
    assert (chart / "values.yaml").read_bytes() == before
    assert (chart / "values.yaml").stat().st_mtime_ns == stamp
    assert not list(Path("/tmp").glob("vtz-leftover*"))


def test_no_secret_values_in_report(tmp_path, helm_info):
    chart = _make_chart(
        tmp_path,
        "password: hunter2hunter2\n",
        "apiVersion: v1\nkind: Secret\nmetadata: {name: x}\nstringData: {p: {{ .Values.password | quote }}}\n",
    )
    assert "hunter2hunter2" not in repr(_run(helm_info, chart))
    shutil.rmtree(chart, ignore_errors=True)


def test_chart_without_templates_is_not_called_unused(tmp_path, helm_info):
    chart = _make_chart(tmp_path, "a: 1\nb: two\n", "")
    report = _run(helm_info, chart)
    assert report.ok
    assert any("renders no resources" in n for n in report.notes)
    assert set(report.verdict.values()) == {usage.UNSURE}


def test_broken_chart_error_names_the_real_problem(tmp_path, helm_info):
    chart = _make_chart(tmp_path, "a: 1\n", '{{ include "nope.name" . }}')
    report = _run(helm_info, chart)
    assert not report.ok
    assert "Use --debug" not in report.reason and "helm template" in report.reason


def test_error_reason_picks_the_useful_line():
    msg = "Error: boom at line 3\n  detail\n\nUse --debug flag to render out invalid YAML"
    assert usage._error_reason(msg, 1) == "Error: boom at line 3"
    assert usage._error_reason("", 7) == "helm exited with 7"
