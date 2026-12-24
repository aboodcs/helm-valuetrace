"""``global`` in charts with subcharts: every value is reported once, where it was set."""

from __future__ import annotations

import pytest
import yaml

from valuetrace_tui import cli
from valuetrace_tui.core import plain, usage
from valuetrace_tui.core.analysis import run_analysis
from valuetrace_tui.core.config import AnalysisRequest
from valuetrace_tui.core.engine_api import path_text

pytestmark = pytest.mark.helm


def _chart(folder, name, template, values=None, dependency=None):
    (folder / "templates").mkdir(parents=True)
    meta = {"apiVersion": "v2", "name": name, "version": "1.0.0"}
    if dependency:
        meta["dependencies"] = [{"name": dependency, "version": "1.0.0"}]
    (folder / "Chart.yaml").write_text(yaml.safe_dump(meta))
    (folder / "values.yaml").write_text(yaml.safe_dump(values or {}))
    (folder / "templates" / "a.yaml").write_text(
        f"apiVersion: v1\nkind: ConfigMap\nmetadata: {{name: {name}}}\ndata:\n{template}"
    )
    return folder


READS_GLOBAL = """\
  text: {{ (.Values.global).text | quote }}
  size: {{ (.Values.global).size | quote }}
  deep: {{ ((.Values.global).a).b | quote }}
  first: {{ index ((.Values.global).names | default (list "none")) 0 | quote }}
  {{- if (.Values.global).switch }}
  switch: "on"
  {{- end }}
"""
GLOBALS = {"text": "t", "size": 5, "a": {"b": "c"}, "names": ["n"], "switch": False}


@pytest.fixture
def chart(tmp_path):
    root = _chart(tmp_path / "top", "top", "  own: {{ .Values.own }}\n", {"own": "x"}, "sub")
    sub = _chart(root / "charts" / "sub", "sub", "  own: {{ .Values.own }}\n", {"own": "y"}, "low")
    _chart(sub / "charts" / "low", "low", READS_GLOBAL)
    return root


def _verdicts(chart, helm_info, *files):
    a = run_analysis(AnalysisRequest(chart, files), helm=helm_info)
    report = usage.build_usage(a)
    assert report.ok, report.reason
    return a, report, {path_text(p): v for p, v in report.verdict.items()}


def _file(tmp_path, values):
    path = tmp_path / "o.yaml"
    path.write_text(yaml.safe_dump(values))
    return path


def test_the_global_that_helm_adds_does_not_count(chart, capsys):
    assert cli.main([str(chart), "--usage", "--fail-on-unused"]) == 0
    out = capsys.readouterr().out
    assert "2 values: 2 used" in out and "global" not in out


def test_a_global_used_only_two_charts_below_is_used(chart, helm_info, tmp_path, capsys):
    values = _file(tmp_path, {"global": GLOBALS})
    a, report, verdict = _verdicts(chart, helm_info, values)
    assert verdict == dict.fromkeys(
        ["own", "sub.own", *(f"global.{x}" for x in ("text", "size", "a.b", "names[0]", "switch"))],
        usage.USED,
    )
    assert report.uses[("global", "text")][0].resource == "ConfigMap/low"
    # the copy in a subchart gives the same answer
    copy = ("sub", "low", "global", "a", "b")
    assert report.of(copy) == usage.USED
    assert plain.why(a, copy, report)[-1] == plain.why(a, ("global", "a", "b"), report)[-1]
    assert cli.main([str(chart), "-f", str(values), "--usage", "--fail-on-unused"]) == 0
    capsys.readouterr()
    cli.main([str(chart), "-f", str(values), "--where", "sub.low.global.text"])
    assert "ConfigMap/low" in capsys.readouterr().out


def test_a_global_that_nothing_uses_is_reported_once(chart, helm_info, tmp_path, capsys):
    dead = {"dead": "d", "deadSize": 7, "deadSwitch": True, "deadMap": {"x": "y"}}
    values = _file(tmp_path, {"global": {**GLOBALS, **dead}})
    a, report, verdict = _verdicts(chart, helm_info, values)
    unused = {k for k, v in verdict.items() if v == usage.UNUSED}
    assert unused == {"global.dead", "global.deadSize", "global.deadSwitch", "global.deadMap.x"}
    listed = [path_text(row.path) for row, _word in plain.unused(a, report)]
    assert sorted(listed) == sorted(unused)  # the view of the app
    assert cli.main([str(chart), "-f", str(values), "--usage", "--fail-on-unused"]) == 2


def test_a_global_set_for_one_subchart_is_its_own_value(chart, helm_info, tmp_path):
    values = {"sub": {"low": {"global": {"text": "t", "dead": "d"}}}, "global": {"size": 3}}
    _a, _report, verdict = _verdicts(chart, helm_info, _file(tmp_path, values))
    assert verdict["sub.low.global.text"] == usage.USED
    assert verdict["sub.low.global.dead"] == usage.UNUSED
    assert verdict["global.size"] == usage.USED
    assert not [k for k in verdict if k.endswith("global.size") and k != "global.size"]


def test_the_defaults_of_a_subchart_count(chart, helm_info, tmp_path):
    low = chart / "charts" / "sub" / "charts" / "low" / "values.yaml"
    low.write_text("global: {text: mine, dead: d}\n")
    _a, _report, verdict = _verdicts(chart, helm_info)
    assert verdict["sub.low.global.text"] == usage.USED
    assert verdict["sub.low.global.dead"] == usage.UNUSED
    # the top chart sets the same global: Helm replaces the default, so there is one value
    _a, _report, verdict = _verdicts(chart, helm_info, _file(tmp_path, {"global": {"text": "t"}}))
    assert verdict["global.text"] == usage.USED
    assert "sub.low.global.text" not in verdict


def test_an_empty_global_that_the_user_wrote_is_reported(chart, helm_info, tmp_path):
    values = _file(tmp_path, {"sub": {"global": {}}})
    _a, report, _verdict = _verdicts(chart, helm_info, values)
    assert report.why.get(("sub", "low", "global")) == usage.ADDED_BY_HELM
