"""Where do values end up? Sentinel probing against real ``helm template``."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest
from helpers import main_screen, make_options, press, run, screen_text, unwrapped, wait_for_text

from valuetrace_tui import cli
from valuetrace_tui.core import plain, usage
from valuetrace_tui.core.analysis import run_analysis
from valuetrace_tui.core.config import AnalysisRequest, RedactionPolicy
from valuetrace_tui.core.engine_api import path_text

pytestmark = pytest.mark.helm

CHART = Path(__file__).parent / "fixtures" / "usage-chart"


@pytest.fixture
def usage_analysis(helm_info):
    request = AnalysisRequest(CHART, (), (), None, (), False)
    return run_analysis(request, RedactionPolicy(True, (), ()), helm_info)


def _by_name(report):
    return {path_text(p): v for p, v in report.verdict.items()}


def test_verdicts_for_used_conditional_and_unused_keys(usage_analysis):
    report = usage.build_usage(usage_analysis)
    assert report.ok, report.reason
    verdict = _by_name(report)
    assert verdict["service.type"] == usage.USED
    assert verdict["replicaCount"] == usage.USED  # integers are tracked too
    assert verdict["ingress.host"] == usage.CONDITIONAL  # only when ingress.enabled flips
    assert verdict["ingress.enabled"] == usage.USED  # the switch itself changes Ingress
    assert verdict["neverUsed.flag"] == usage.UNUSED


def test_fields_and_transformations_are_reported(usage_analysis):
    report = usage.build_usage(usage_analysis)
    uses = {path_text(p): u for p, u in report.uses.items()}
    assert uses["replicaCount"][0].resource == "Deployment/app"
    assert uses["replicaCount"][0].field == "spec.replicas"
    assert uses["db.password"][0].how == usage.HOW_B64  # b64enc in the template
    assert uses["db.user"][0].resource == "Secret/db"
    assert any("image" in u.field for u in uses["image.tag"])
    assert next(iter(report.when.values())) == "only when ingress.enabled=true"


def test_no_value_ever_appears_in_the_report(usage_analysis):
    report = usage.build_usage(usage_analysis)
    blob = repr(report.uses) + repr(report.when) + repr(report.notes)
    for secret in ("s3cret", "admin", "app.local"):
        assert secret not in blob
    assert "VTZ" not in blob.upper().replace("{VALUE}", "")  # no raw probe marker leaks


def test_unused_rows_and_where_a_value_goes(usage_analysis):
    report = usage.build_usage(usage_analysis)
    found = [(r.name, word) for r, word in plain.unused(usage_analysis, report)]
    assert found == [("neverUsed.flag", "unused")]
    assert plain.unused(usage_analysis, report, "no-such-name") == []
    assert plain.unused(usage_analysis, None) == []  # no report yet: nothing claimed
    path = next(p for p in usage_analysis.leaf_paths if path_text(p) == "service.type")
    text = " ".join(t for _s, t in plain.why(usage_analysis, path, report))
    assert "Used in: Service/app  spec.type" in text
    assert "checking" in " ".join(t for _s, t in plain.why(usage_analysis, path, None))


def test_render_failure_is_reported_not_raised(usage_analysis, monkeypatch):
    monkeypatch.setattr(usage, "_render", lambda *a, **k: (None, "boom"))
    report = usage.build_usage(usage_analysis)
    assert not report.ok and "boom" in report.reason


def test_cli_usage_report_and_exit_codes(capsys, monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    assert cli.main(["--usage", str(CHART)]) == 0
    out = capsys.readouterr().out
    assert "Deployment/app  spec.replicas" in out and "NOT SEEN" in out
    assert "only when ingress.enabled=true" in out
    assert cli.main(["--usage", str(CHART), "--fail-on-unused"]) == 2
    capsys.readouterr()


def test_cli_where_shows_the_chain_and_keeps_secrets_hidden(capsys):
    assert cli.main(["--where", "db.password", str(CHART)]) == 0
    out = capsys.readouterr().out
    assert "<redacted>" in out and "s3cret" not in out
    assert "chart defaults (values.yaml):" in out and "Secret/db  data.password  (base64)" in out
    assert cli.main(["--where", "nonexistent.key", str(CHART)]) == 1
    assert "No value named" in capsys.readouterr().err


def test_tui_shows_unused_values_and_where_the_others_go():
    async def scenario():
        async with main_screen(make_options(files=(), chart=CHART)) as (app, pilot):
            await press(pilot, "2")
            await wait_for_text(app, pilot, "Unused 1 of")
            assert "neverUsed.flag" in screen_text(app)
            assert "service.type" not in screen_text(app)
            await press(pilot, "1", "slash", *"replica", "enter")
            assert "Used in: Deployment/app spec.replicas" in unwrapped(screen_text(app))

    run(scenario)


SELECTOR = Path(__file__).parent / "fixtures" / "selector-chart"


@pytest.fixture
def selector_analysis(helm_info):
    request = AnalysisRequest(SELECTOR, (), (), None, (), False)
    return run_analysis(request, RedactionPolicy(True, (), ()), helm_info)


def test_selector_values_and_capability_gated_resources(selector_analysis):
    report = usage.build_usage(selector_analysis)
    assert report.ok, report.reason
    verdict = _by_name(report)
    # `kind` is compared with "Deployment": a marker there would hide the whole Deployment
    assert verdict["kind"] == usage.USED
    kind_use = next(u for p, us in report.uses.items() if path_text(p) == "kind" for u in us)
    assert kind_use.how == usage.HOW_SELECT and kind_use.resource == "Deployment"
    assert verdict["image.tag"] == usage.USED  # visible because kind was kept real
    assert verdict["sidecar.name"] == usage.CONDITIONAL
    # Monitor only renders if the cluster has example.io/v1: the tool passes --api-versions
    assert verdict["monitor.interval"] == usage.CONDITIONAL
    assert verdict["note"] == usage.UNUSED


def test_chart_that_rejects_huge_numbers_is_never_given_one(selector_analysis):
    # The chart refuses more than 1000 replicas. The probe number was 710 million, so the
    # value was "not tested" although the chart uses it (N1).
    report = usage.build_usage(selector_analysis)
    assert not any("were not tested" in n for n in report.notes)
    assert _by_name(report)["replicas"] == usage.USED


def test_failed_switch_makes_not_seen_unsure(selector_analysis, monkeypatch):
    real = usage._render

    def flaky(helm, chart, vfile, work, timeout=60):
        if '"sidecar": {"enabled": true' in vfile.read_text():
            return None, "chart refused this switch"
        return real(helm, chart, vfile, work, timeout)

    monkeypatch.setattr(usage, "_render", flaky)
    report = usage.build_usage(selector_analysis)
    assert report.incomplete and any("chart refused" in n for n in report.notes)
    assert _by_name(report)["note"] == usage.UNSURE  # not claimed as unused any more


def test_keys_of_other_views_explain_themselves_instead_of_crashing():
    """``f`` once crashed while unused values were shown."""

    async def scenario():
        async with main_screen(make_options(files=(), chart=CHART)) as (app, pilot):
            await press(pilot, "2")
            await wait_for_text(app, pilot, "Unused 1 of")
            await press(pilot, "f")
            assert "This key works in the" in screen_text(app)
            assert app.screen.current == "unused" and "neverUsed.flag" in screen_text(app)

    run(scenario)


def test_no_redact_warns_on_stderr_in_report_usage_and_where(capsys):
    for mode in (["--report"], ["--usage"], ["--where", "replicaCount"]):
        cli.main([*mode, str(CHART), "--no-redact"])
        captured = capsys.readouterr()
        assert "redaction is OFF" in captured.err
        assert "redaction is OFF" not in captured.out
        cli.main([*mode, str(CHART)])
        assert "redaction is OFF" not in capsys.readouterr().err


def test_unchanged_manifests_are_read_once(usage_analysis, monkeypatch):
    """Reading the same documents again for every switch made big charts take minutes."""
    read = []
    original = usage._read_document
    monkeypatch.setattr(usage, "_read_document", lambda text: read.append(text) or original(text))
    report = usage.build_usage(usage_analysis)
    assert report.ok and report.renders > 3
    assert len(read) == len(set(read))


def test_manifest_with_a_plain_equals_sign_is_understood():
    """``operator: =`` is text for Helm and Kubernetes, not a YAML 1.1 special value."""
    (document,) = usage._parse("kind: Rule\nmetadata: {name: r}\nspec: {operator: =}\n")
    assert document.resource == "Rule/r"


def test_helm_reads_exactly_the_probe_values(tmp_path):
    """Keys like ``n`` used to be written unquoted, and Helm read them as ``false``."""
    values = {"n": 710000001, "y": {"on": 1}, "text": 'a: "b"\n- ünï #x', "f": 1.5, "no": None}
    templates = tmp_path / "c/templates"
    templates.mkdir(parents=True)
    (tmp_path / "c/Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (templates / "dump.yaml").write_text("{{ .Values | toJson }}\n")
    usage._write_values(tmp_path / "probe.yaml", values)
    out, error = usage._render(usage.find_helm(), tmp_path / "c", tmp_path / "probe.yaml", tmp_path)
    assert out is not None, error
    assert json.loads(out.splitlines()[-1]) == values


def test_switches_are_tested_side_by_side_with_the_same_answer(usage_analysis, monkeypatch):
    together = usage.build_usage(usage_analysis)
    monkeypatch.setattr(usage, "WORKERS", 1)
    one_by_one = usage.build_usage(usage_analysis)
    assert (together.verdict, together.uses, together.when, together.notes, together.renders) == (
        one_by_one.verdict,
        one_by_one.uses,
        one_by_one.when,
        one_by_one.notes,
        one_by_one.renders,
    )


def test_stop_ends_a_running_check_at_once_and_is_not_remembered(usage_analysis, tmp_path):
    import threading
    import time

    helm = tmp_path / "helm"
    helm.write_text('#!/bin/sh\n[ "$1" = template ] && sleep 60\nexit 0\n')
    helm.chmod(0o755)
    usage_analysis.helm = dataclasses.replace(usage_analysis.helm, binary=str(helm))
    usage_analysis.__dict__.pop("_usage", None)
    found = []
    worker = threading.Thread(target=lambda: found.append(usage.get_usage(usage_analysis)))
    worker.start()
    time.sleep(1.5)
    started = time.monotonic()
    usage.stop_all()
    worker.join(10)
    assert not worker.is_alive() and time.monotonic() - started < 3
    assert not found[0].ok and "stopped" in found[0].reason
    assert getattr(usage_analysis, "_usage", None) is None  # the next check starts again


def test_an_earlier_stop_does_not_end_the_next_check(usage_analysis):
    usage.stop_all()  # for example a closed screen; the command line runs a new check
    assert usage.build_usage(usage_analysis).ok


def test_a_quoted_number_is_found(tmp_path, helm_info):
    """``"{{ .Values.port }}"`` is common (annotations, env); it was reported as NOT SEEN."""
    chart = tmp_path / "c"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 0.1.0\n")
    (chart / "values.yaml").write_text("port: 8080\nreplicas: 2\n")
    (chart / "templates/cm.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x}\n"
        'data: {port: "{{ .Values.port }}", count: {{ .Values.replicas | quote }}}\n'
    )
    a = run_analysis(AnalysisRequest(chart, (), (), None, (), False), helm=helm_info)
    report = usage.build_usage(a)
    found = {path_text(p): (verdict, report.uses.get(p)) for p, verdict in report.verdict.items()}
    assert found["port"][0] == usage.USED, found
    assert found["replicas"][0] == usage.USED, found
    assert found["port"][1] == [usage.Use("ConfigMap/x", "data.port", usage.HOW_EXACT)]


def test_a_rendered_document_nested_too_deep_is_read_as_text_not_a_crash():
    # Helm accepts it (a chart can render it); the YAML reader gives up with RecursionError.
    deep = "kind: ConfigMap\nx: " + "[" * 3000 + "vtz00007z" + "]" * 3000 + "\n"
    docs = usage._parse(deep)
    assert [d.resource for d in docs] == ["(unparsed document)"]
    assert 7 in usage._scan(docs)  # the marker in it is still found


def test_fields_are_listed_in_document_order_at_any_depth():
    tree: object = "leaf"
    for _ in range(5000):
        tree = {"a": [tree]}
    fields = list(usage._walk_fields({"first": 1, "deep": tree, "last": [2, {"x": 3}]}))
    assert fields[0] == ("first", 1)
    assert fields[1][0].startswith("deep.a[0].a[0]") and fields[1][1] == "leaf"
    assert fields[2:] == [("last[0]", 2), ("last[1].x", 3)]


NESTED = Path(__file__).parent / "fixtures" / "nested-switch-chart"


@pytest.fixture
def nested_report(helm_info):
    request = AnalysisRequest(NESTED, (), (), None, (), False)
    a = run_analysis(request, RedactionPolicy(True, (), ()), helm_info)
    return a, usage.build_usage(a)


def test_switch_inside_an_off_switch_is_tested_with_its_parent_on(nested_report):
    # A4: ing.tls.enabled changes nothing while ing.enabled is false.
    _a, report = nested_report
    verdict = _by_name(report)
    assert verdict["ing.tls.enabled"] == usage.CONDITIONAL
    assert report.when[("ing", "tls", "enabled")] == "only when ing.enabled = true"
    assert verdict["ing.tls.secret"] == usage.CONDITIONAL
    assert verdict["legacyFlag"] == usage.UNUSED  # really dead stays NOT SEEN


def test_values_written_in_a_template_are_not_sure_rather_than_not_seen(nested_report):
    # A4 and C7: compared (eq .Values.mode "simple") and shortened (trunc 5) values.
    _a, report = nested_report
    verdict = _by_name(report)
    assert verdict["mode"] == usage.UNSURE
    assert verdict["name"] == usage.UNSURE
    assert report.why[("mode",)] == "not seen, but a template refers to it directly"


def test_every_value_has_exactly_one_verdict_and_a_reason_when_untested(nested_report):
    # A5: empty maps and lists are probed; untested values are named with the reason.
    a, report = nested_report
    verdict = _by_name(report)
    assert verdict["resources"] == usage.USED
    assert verdict["extraArgs"] == usage.USED
    assert verdict["ratio"] == usage.NOT_PROBED
    assert report.why[("ratio",)] == "decimal number: cannot carry a marker"
    names = {path_text(p) for p in a.leaf_paths}
    assert names == set(verdict)
    counted = sum(
        report.count(v)
        for v in (usage.USED, usage.CONDITIONAL, usage.UNUSED, usage.UNSURE, usage.NOT_PROBED)
    )
    assert counted == len(report.verdict) == len(names)


def test_usage_output_lists_untested_values_and_adds_up(capsys):
    code = cli.main([str(NESTED), "--usage", "--fail-on-unused"])
    out = capsys.readouterr().out
    assert "not tested   ratio" in out and "decimal number" in out
    assert "not sure     mode" in out
    import re

    # Helm 3 keeps ``nothing: null`` from the chart defaults (one more "not tested").
    found = re.search(
        r"(\d+) values: 3 used, 3 only under a condition, 1 not seen, 2 not sure, "
        r"(\d+) not tested",
        out,
    )
    assert found and int(found[1]) == 9 + int(found[2])
    assert code == 2  # legacyFlag is NOT SEEN; "not sure" never fails the run


def test_fail_on_unused_ignores_not_sure(tmp_path, capsys):
    chart = tmp_path / "c"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text("mode: simple\n")
    (chart / "templates" / "cm.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x}\n"
        'data: {s: {{ eq .Values.mode "simple" | quote }}}\n'
    )
    assert cli.main([str(chart), "--usage", "--fail-on-unused"]) == 0
    assert "not sure     mode" in capsys.readouterr().out


def test_numbers_the_chart_refuses_are_named_with_a_note(tmp_path, capsys):
    chart = tmp_path / "c"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text("replicas: 3\nlabels: {}\n")
    (chart / "templates" / "cm.yaml").write_text(
        '{{ if ne (int .Values.replicas) 3 }}{{ fail "must be 3" }}{{ end }}\n'
        '{{ range $k, $v := .Values.labels }}{{ fail "no labels" }}{{ end }}\n'
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x}\n"
        "data: {r: {{ .Values.replicas | quote }}}\n"
    )
    cli.main([str(chart), "--usage"])
    out = capsys.readouterr().out
    assert "not tested   replicas" in out and "not tested   labels" in out
    assert (
        "Note: The chart did not accept the probe values, so these were not tested: "
        "1 number(s), 1 empty map(s) or list(s)." in out
    )


def test_unused_view_counts_untested_values():
    async def scenario():
        opts = make_options(files=(), chart=NESTED)
        async with main_screen(opts) as (app, pilot):
            await press(pilot, "2")
            text = await wait_for_text(app, pilot, "not tested")
            assert "1 not tested" in unwrapped(text)

    run(scenario)
