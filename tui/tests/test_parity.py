"""Guards the adapter against drift: the TUI must agree with the engine CLI (always)
and with the real Helm binary (when available)."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path

import pytest
from conftest import DEMO, helm_render_values

from valuetrace_tui.core.analysis import run_analysis
from valuetrace_tui.core.config import AnalysisRequest, SetOption
from valuetrace_tui.core.engine_api import path_text
from valuetrace_tui.core.helm import detect_helm

EDGE = Path(__file__).parent / "fixtures" / "edge-chart"

CONFIGS = {
    "defaults": {"files": (), "sets": ()},
    "staging": {"files": ("staging.yaml",), "sets": ()},
    "layered": {"files": ("staging.yaml", "production.yaml"), "sets": ()},
    "reversed": {"files": ("production.yaml", "staging.yaml"), "sets": ()},
    "set_all_kinds": {
        "files": ("staging.yaml", "production.yaml"),
        "sets": (
            ("set", "image.tag=v9"),
            ("set-string", "image.pullPolicy=Always"),
            ("set-json", 'resources={"limits":{"cpu":"2"}}'),
            ("set-literal", "ingress.host=a,b"),
        ),
    },
    "list_override": {"files": ("production.yaml",), "sets": (("set", "env[1].value=x"),)},
    "null_override": {"files": ("production.yaml",), "sets": (("set", "cache.enabled=null"),)},
    "subchart_disabled": {"files": (), "sets": (("set", "cache.enabled=false"),)},
}


def _request(spec) -> AnalysisRequest:
    return AnalysisRequest(
        DEMO / "chart",
        tuple(DEMO / f for f in spec["files"]),
        tuple(SetOption(k, v) for k, v in spec["sets"]),
    )


def _cli_json(request: AnalysisRequest, monkeypatch, helm_bin: str | None) -> dict:
    import helm_valuetrace.cli as engine_cli

    if helm_bin:
        monkeypatch.setenv("HELM_BIN", helm_bin)
    else:
        monkeypatch.delenv("HELM_BIN", raising=False)
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = engine_cli.main([*request.to_cli_args(), "-o", "json", "--no-redact"])
    assert code == 0
    return json.loads(out.getvalue())


@pytest.mark.parametrize("name", sorted(CONFIGS))
def test_matches_engine_cli_json(name, monkeypatch):
    helm = detect_helm()
    request = _request(CONFIGS[name])
    analysis = run_analysis(request, helm=helm)
    doc = _cli_json(request, monkeypatch, helm.binary)

    rows = {tuple(r["path"]): r for r in doc["values"]}
    assert set(rows) == set(analysis.leaf_paths)
    for path in analysis.leaf_paths:
        row = rows[path]
        assert row["value"] == analysis.raw_at(path), path_text(path)
        assert len(row["assignments"]) == analysis.assignment_count(path), path_text(path)
        if row["source"] != "multiple sources":
            assert row["source"] == analysis.final_location(path), path_text(path)
        trace = analysis.trace(path)
        assert [a["source"] for a in row["assignments"]] == [e.source for e in trace.events]
        assert [a["status"] for a in row["assignments"]] == [e.status for e in trace.events]
    assert {(u["key"], u["source"]) for u in doc["unknown"]} == {
        (u.key, u.source) for u in analysis.result.unknown
    }
    assert [(e["key"], e["message"]) for e in doc["schema_errors"]] == [
        (e.key, e.message) for e in analysis.result.schema_errors
    ]


def test_parity_with_denied_sources(monkeypatch):
    helm = detect_helm()
    request = AnalysisRequest(
        DEMO / "chart",
        (DEMO / "staging.yaml", DEMO / "local-debug.yaml"),
        (SetOption("set", "image.tag=1"),),
        deny_source=("*debug*",),
        deny_cli_overrides=True,
    )
    analysis = run_analysis(request, helm=helm)
    import helm_valuetrace.cli as engine_cli

    monkeypatch.delenv("HELM_BIN", raising=False)
    if helm.binary:
        monkeypatch.setenv("HELM_BIN", helm.binary)
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = engine_cli.main([*request.to_cli_args(), "-o", "json", "--no-redact"])
    assert code == 2  # policy violation
    doc = json.loads(out.getvalue())
    assert {(d["source"], d["pattern"]) for d in doc["denied_sources"]} == {
        (d.source, d.pattern) for d in analysis.denied
    }


@pytest.mark.helm
@pytest.mark.parametrize("name", sorted(CONFIGS))
def test_resolved_values_match_real_helm(name):
    helm = detect_helm()
    assert helm.major in (3, 4), helm
    spec = CONFIGS[name]
    request = _request(spec)
    analysis = run_analysis(request, helm=helm)
    args: list[str] = []
    for f in spec["files"]:
        args += ["-f", str(DEMO / f)]
    for kind, raw in spec["sets"]:
        args += [f"--{kind}", raw]
    expected = helm_render_values(DEMO / "chart", args)
    assert analysis.values == expected


@pytest.mark.helm
def test_edge_chart_matches_real_helm_and_cli(monkeypatch):
    helm = detect_helm()
    request = AnalysisRequest(EDGE, (EDGE / "override.yaml",))
    analysis = run_analysis(request, helm=helm)
    expected = helm_render_values(EDGE, ["-f", str(EDGE / "override.yaml")])
    assert analysis.values == expected
    # sanity: nulls/empties/types survive exactly
    assert analysis.raw_at(("ratio",)) == 2 and analysis.raw_at(("emptyMap",)) == {}
    assert analysis.raw_at(("quotedBool",)) == "true"
    doc = _cli_json(request, monkeypatch, helm.binary)
    assert {tuple(r["path"]) for r in doc["values"]} == set(analysis.leaf_paths)


def test_both_programs_report_the_same_typos_in_a_mentioned_section(tmp_path, capsys):
    # N2: `with .Values.image` hid image.tagg in both programs.
    import helm_valuetrace.cli as engine_cli

    from valuetrace_tui import cli

    chart = tmp_path / "c"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text("image: {tag: v1}\nlabels: {}\n")
    (chart / "templates" / "a.yaml").write_text(
        "{{ with .Values.image }}a: {{ .tag }}{{ end }}\nb: {{ toYaml .Values.labels }}\n"
    )
    typo = ["--set", "image.tagg=v2,image.other=1,labels.team=x"]
    assert engine_cli.main([str(chart), *typo, "--strict-unknown"]) == 2
    engine = capsys.readouterr().err
    assert cli.main([str(chart), *typo, "--report", "--fail-on", "warning", "--no-session"]) == 2
    app = capsys.readouterr().out
    assert "'image.tagg'" in engine and "did you mean 'image.tag'" in engine
    assert "Unknown key: image.tagg" in app and "Did you mean 'image.tag'?" in app
    for known in ("image.other", "labels.team"):
        assert f"Unknown key '{known}'" not in engine and f"Unknown key: {known}" not in app
