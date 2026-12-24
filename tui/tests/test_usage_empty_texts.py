"""An empty text is tested by putting a marker into it, after everything else (N5)."""

from __future__ import annotations

import pytest
import yaml

from valuetrace_tui.core import usage
from valuetrace_tui.core.analysis import run_analysis
from valuetrace_tui.core.config import AnalysisRequest
from valuetrace_tui.core.engine_api import path_text

pytestmark = pytest.mark.helm

HEAD = "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: c}\ndata:\n  always: x\n"


def _verdicts(tmp_path, helm_info, values, template):
    (tmp_path / "templates").mkdir(exist_ok=True)
    (tmp_path / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (tmp_path / "values.yaml").write_text(yaml.safe_dump(values))
    (tmp_path / "templates" / "a.yaml").write_text(template)
    report = usage.build_usage(run_analysis(AnalysisRequest(tmp_path), helm=helm_info))
    assert report.ok, report.reason
    return report, {path_text(p): v for p, v in report.verdict.items()}


def test_an_empty_text_that_is_shown_when_it_is_set(tmp_path, helm_info):
    report, verdict = _verdicts(
        tmp_path,
        helm_info,
        {"zone": "", "host": "", "on": False, "ghost": ""},
        HEAD
        + "  {{- with .Values.zone }}\n  zone: {{ . }}\n  {{- end }}\n"
        + "  {{- if .Values.on }}\n  host: {{ .Values.host | quote }}\n  {{- end }}\n",
    )
    assert verdict["zone"] == usage.USED
    assert report.uses[("zone",)][0].field == "data.zone"
    assert verdict["host"] == usage.CONDITIONAL
    assert report.when[("host",)] == "only when on=true"
    # not seen is no proof: it is never called unused
    assert verdict["ghost"] == usage.NOT_PROBED
    assert report.why[("ghost",)] == usage.TEXT_NOT_SEEN


def test_an_empty_text_never_changes_the_verdict_of_another_value(tmp_path, helm_info):
    # With ``override`` set, ``name`` and what is behind the switch are not rendered.
    _report, verdict = _verdicts(
        tmp_path,
        helm_info,
        {"override": "", "name": "n", "on": False, "deep": "d", "size": 3},
        HEAD
        + "  name: {{ .Values.override | default .Values.name }}\n"
        + "  {{- if and .Values.on (not .Values.override) }}\n"
        + "  deep: {{ .Values.deep }}{{ .Values.size }}\n  {{- end }}\n",
    )
    assert verdict == {
        "override": usage.USED,
        "name": usage.USED,
        "on": usage.USED,
        "deep": usage.CONDITIONAL,
        "size": usage.CONDITIONAL,
    }


def test_a_text_that_hides_another_one(tmp_path, helm_info):
    _report, verdict = _verdicts(
        tmp_path,
        helm_info,
        {"full": "", "short": ""},
        HEAD + '  n: {{ .Values.full | default .Values.short | default "x" }}\n',
    )
    assert verdict == {"full": usage.USED, "short": usage.USED}


def test_a_text_that_the_chart_refuses_does_not_stop_the_others(tmp_path, helm_info):
    values = {f"t{i}": "" for i in range(9)} | {"strict": ""}
    lines = "".join(f"  t{i}: {{{{ .Values.t{i} | quote }}}}\n" for i in range(9))
    report, verdict = _verdicts(
        tmp_path,
        helm_info,
        values,
        HEAD + lines + '{{- if .Values.strict }}{{ fail "only small or large" }}{{ end }}\n',
    )
    assert all(verdict[f"t{i}"] == usage.USED for i in range(9))
    assert verdict["strict"] == usage.NOT_PROBED
    assert report.why[("strict",)] == usage.TEXT_REFUSED


def test_a_text_that_only_switches_something(tmp_path, helm_info):
    report, verdict = _verdicts(
        tmp_path,
        helm_info,
        {"existing": "", "ghost": ""},
        HEAD + "  {{- if not .Values.existing }}\n  own: made\n  {{- end }}\n",
    )
    assert verdict["existing"] == usage.USED
    assert report.uses[("existing",)][0].how == usage.HOW_CHANGE
    assert verdict["ghost"] == usage.NOT_PROBED


def test_random_output_is_not_a_use(tmp_path, helm_info):
    _report, verdict = _verdicts(
        tmp_path, helm_info, {"ghost": "", "ghost2": ""}, HEAD + "  r: {{ randAlphaNum 12 }}\n"
    )
    assert verdict == {"ghost": usage.NOT_PROBED, "ghost2": usage.NOT_PROBED}


def test_the_limit_of_this_pass_changes_nothing_else(tmp_path, helm_info, monkeypatch):
    monkeypatch.setattr(usage, "TEXT_BUDGET", 0)
    report, verdict = _verdicts(
        tmp_path, helm_info, {"zone": "", "ghost": "g"}, HEAD + "  z: {{ .Values.zone }}\n"
    )
    assert verdict == {"zone": usage.NOT_PROBED, "ghost": usage.UNUSED}
    assert "limit" in report.why[("zone",)]


def test_a_switch_that_refuses_markers_is_flipped_with_the_real_values(tmp_path, helm_info):
    # A version check fails on the marker, but only when the switch is on.
    report, verdict = _verdicts(
        tmp_path,
        helm_info,
        {"on": False, "tag": "v3.1.0", "ghost": "g", "useless": False},
        HEAD
        + '  {{- if .Values.on }}\n  new: {{ semverCompare ">=3.0.0" .Values.tag | quote }}\n'
        + "  {{- end }}\n"
        + '  {{- if .Values.useless }}{{ if ne .Values.tag "v3.1.0" }}{{ fail "x" }}{{ end }}'
        + "{{ end }}\n",
    )
    assert verdict["on"] == usage.USED
    assert report.uses[("on",)][0].resource == "ConfigMap/c"
    # what is behind the switch was not tested with markers, so nothing is called unused
    assert verdict["ghost"] == usage.UNSURE
    assert verdict["useless"] == usage.UNSURE


GATE = (
    HEAD
    + "  {{- if .Values.token }}\n  token: {{ .Values.token }}\n  url: {{ .Values.url | quote }}\n"
    + "  {{- if .Values.redis.on }}\n  redis: {{ .Values.redis.host }}{{ .Values.redis.user }}\n"
    + "  {{- end }}\n  {{- end }}\n"
)


def test_what_is_behind_an_empty_text(tmp_path, helm_info):
    values = {"token": "", "url": "", "redis": {"on": False, "host": "", "user": "u"}, "ghost": "g"}
    report, verdict = _verdicts(tmp_path, helm_info, values, GATE)
    assert verdict == {
        "token": usage.USED,
        "url": usage.USED,  # empty texts are tried together, so with the token
        "redis.on": usage.CONDITIONAL,
        "redis.host": usage.CONDITIONAL,
        "redis.user": usage.CONDITIONAL,
        "ghost": usage.UNUSED,
    }
    assert report.when[("redis", "host")] == f"only when redis.on=true and {usage.OTHER_TEXTS}"


def test_texts_that_exclude_each_other(tmp_path, helm_info):
    _report, verdict = _verdicts(
        tmp_path,
        helm_info,
        {"a": "", "b": "", "token": "", "url": "", "redis": {"on": False, "host": "", "user": "u"}},
        '{{- if and .Values.a .Values.b }}{{ fail "only one of a and b" }}{{ end }}\n'
        + GATE
        + "  a: {{ .Values.a | quote }}\n  b: {{ .Values.b | quote }}\n",
    )
    assert verdict["a"] == verdict["b"] == verdict["token"] == usage.USED
    assert verdict["redis.user"] == usage.CONDITIONAL


def test_a_switch_that_only_turns_on_a_check_is_never_called_unused(tmp_path, helm_info):
    """Behind ``strict`` the chart refuses a probe text; with the real values nothing changes."""
    report, verdict = _verdicts(
        tmp_path,
        helm_info,
        {"strict": False, "version": "1.2.3", "dead": False},
        HEAD
        + "  {{- if .Values.strict }}\n  {{- $_ := semver .Values.version }}\n  {{- end }}\n"
        + "  version: {{ .Values.version | quote }}\n",
    )
    assert verdict["strict"] == usage.UNSURE, verdict
    assert verdict["dead"] == usage.UNSURE and report.incomplete
