from __future__ import annotations

from valuetrace_tui.core.analysis import run_analysis
from valuetrace_tui.core.config import AnalysisRequest, RedactionPolicy
from valuetrace_tui.core.diagnostics import build_diagnostics
from valuetrace_tui.core.helm import HelmInfo


def non_info(a):
    return [d for d in build_diagnostics(a) if d.severity != "info"]


def test_clean_configuration_has_no_warnings_or_errors(analyze, request_factory):
    assert non_info(analyze(request_factory())) == []


def test_every_diagnostic_explains_what_and_why(analyze, request_factory):
    a = analyze(request_factory(files=("staging.yaml", "production.yaml", "local-debug.yaml")))
    items = build_diagnostics(a)
    assert items
    for d in items:
        assert d.detail.strip() and d.why.strip() and d.title.strip(), d


def test_schema_error_unknown_key_and_type_change(analyze, request_factory):
    a = analyze(request_factory(files=("staging.yaml", "local-debug.yaml")))
    by = {(d.category, d.title): d for d in build_diagnostics(a)}
    assert ("schema", "Schema validation failed: replicaCount") in by
    unknown = by[("unknown key", "Unknown key: imaage.pullPolicy")]
    assert "image.pullPolicy" in unknown.detail and "local-debug.yaml" in unknown.detail
    change = by[("type change", "Type changes across sources: replicaCount")]
    assert "integer" in change.detail and "string" in change.detail
    assert change.severity == "warning" and change.path == ("replicaCount",)


def test_int_to_float_is_not_a_type_change(analyze, request_factory, tmp_path):
    f = tmp_path / "f.yaml"
    f.write_text("replicaCount: 2.5\n")
    a = analyze(AnalysisRequest(request_factory().chart, (f,)))
    assert not [d for d in build_diagnostics(a) if d.category == "type change"]


def test_explicit_null_is_a_note_not_a_warning(analyze, request_factory):
    a = analyze(request_factory(files=("production.yaml",)))
    nulls = [d for d in build_diagnostics(a) if d.category == "null"]
    assert [d.title for d in nulls] == ["Explicit null: legacyMode"]
    assert nulls[0].severity == "info"


def test_overrides_are_listed_with_final_source(analyze, request_factory):
    a = analyze(request_factory())
    item = next(d for d in build_diagnostics(a) if d.title == "Overridden: image.tag")
    assert "production.yaml:3" in item.detail and "3 times" in item.detail
    assert item.path == ("image", "tag")


def test_denied_sources_become_errors(analyze, request_factory):
    a = analyze(
        request_factory(
            files=("local-debug.yaml",),
            sets=[("set", "x=1")],
            deny_source=("*debug*",),
            deny_cli_overrides=True,
        )
    )
    policy = [d for d in build_diagnostics(a) if d.category == "policy"]
    assert len(policy) == 2 and all(d.severity == "error" for d in policy)


def test_unknown_helm_version_is_reported(request_factory):
    a = run_analysis(
        request_factory(), RedactionPolicy(), HelmInfo(None, None, None, "helm binary not found")
    )
    env = [d for d in build_diagnostics(a) if d.category == "environment"]
    assert env and "helm binary not found" in env[0].detail


def test_known_helm_version_has_no_environment_note(analyze, request_factory):
    assert not [
        d for d in build_diagnostics(analyze(request_factory())) if d.category == "environment"
    ]


def test_sensitive_values_listed_by_name_only(analyze, request_factory):
    notes = [d for d in build_diagnostics(analyze(request_factory())) if d.category == "sensitive"]
    assert {d.title for d in notes} == {
        "Sensitive value: auth.token",
        "Sensitive value: credentials.password",
        "Sensitive value: credentials.username",
    }
    assert all("masked" in d.detail for d in notes)


def test_no_redact_mode_says_so(analyze, request_factory):
    a = analyze(request_factory(), RedactionPolicy(enabled=False))
    notes = [d for d in build_diagnostics(a) if d.category == "sensitive"]
    assert notes and all("NOT masked" in d.detail for d in notes)


def test_subchart_experimental_notice(analyze, request_factory):
    items = [d for d in build_diagnostics(analyze(request_factory())) if d.category == "subcharts"]
    assert items and "experimental" in items[0].why
