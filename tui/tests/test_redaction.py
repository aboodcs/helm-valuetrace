"""Sensitive values must not reach any display-facing API (trees, traces, diffs,
diagnostics, source views, search) unless redaction was explicitly disabled."""

from __future__ import annotations

import json

from conftest import SECRETS

from valuetrace_tui.core.analysis import REDACTED_TEXT
from valuetrace_tui.core.config import RedactionPolicy
from valuetrace_tui.core.diagnostics import build_diagnostics
from valuetrace_tui.core.diff import diff_analyses
from valuetrace_tui.core.engine_api import path_text
from valuetrace_tui.core.search import search_paths
from valuetrace_tui.core.source import load_source

CLI_SECRET = "cli-secret-777"


def display_surface(a, other=None) -> str:
    """Everything the UI can show about an analysis, concatenated."""
    chunks: list[str] = []
    for path in a.all_paths:
        chunks.append(path_text(path))
        chunks.append(a.preview(path, 500))
        chunks.append(json.dumps(a.show(path), default=str))
        doc = a.trace(path)
        chunks.append(json.dumps([doc.final_value, doc.final_source, doc.reason], default=str))
        chunks.append(json.dumps([(e.value, e.source, e.key) for e in doc.events], default=str))
        chunks.append(json.dumps(doc.contributors, default=str))
    for child_path in [()] + [p for p in a.all_paths if isinstance(a.raw_at(p), (dict, list))]:
        chunks.extend(c.preview for c in a.children(child_path))
    for d in build_diagnostics(a):
        chunks.append(f"{d.title} {d.detail} {d.why} {d.source}")
    for layer in a.layers:
        chunks.append(layer.display + layer.detail + layer.label)
        if layer.file:
            chunks.append(load_source(layer.file, lambda p: a.is_sensitive(p), layer.stamp).text)
    for q in ("password", "token", "secret", "=", "=prod", "=change", "=staging", "=cli"):
        chunks.extend(path_text(p) + a.preview(p) for p in search_paths(a, q))
    if other is not None:
        for e in diff_analyses(a, other).entries:
            chunks.append(f"{e.key} {e.a_shown} {e.b_shown} {e.a_source} {e.b_source}")
    return "\n".join(chunks)


def test_no_secret_in_any_display_api(analyze, request_factory):
    req = request_factory(sets=[("set", f"credentials.password={CLI_SECRET}")])
    a = analyze(req)
    other = analyze(request_factory(files=("production.yaml", "staging.yaml")))
    surface = display_surface(a, other)
    for secret in [*SECRETS, CLI_SECRET]:
        assert secret not in surface, f"leaked {secret!r}"
    assert REDACTED_TEXT in surface


def test_sensitivity_of_the_test_itself(analyze, request_factory):
    """Prove the leak scan can fail: with redaction off the same strings appear."""
    req = request_factory(sets=[("set", f"credentials.password={CLI_SECRET}")])
    a = analyze(req, RedactionPolicy(enabled=False))
    surface = display_surface(a)
    assert CLI_SECRET in surface
    assert "production-password-XYZ" in surface


def test_keys_remain_visible_values_do_not(analyze, request_factory):
    a = analyze(request_factory())
    kids = {c.segment: c for c in a.children(("credentials",))}
    assert set(kids) == {"password", "username"}  # structure visible, as in the CLI table
    assert all(c.preview == REDACTED_TEXT for c in kids.values())
    assert a.trace(("credentials", "password")).final_value == REDACTED_TEXT


def test_every_assignment_in_a_secret_history_is_redacted(analyze, request_factory):
    a = analyze(request_factory(sets=[("set", f"credentials.password={CLI_SECRET}")]))
    doc = a.trace(("credentials", "password"))
    assert len(doc.events) >= 4  # defaults, staging, production, --set
    assert {e.value for e in doc.events} == {REDACTED_TEXT}


def test_custom_pattern_and_path_redaction(analyze, request_factory):
    a = analyze(
        request_factory(),
        RedactionPolicy(extra_patterns=("*host*",), extra_paths=("image.repository",)),
    )
    assert a.preview(("ingress", "host")) == REDACTED_TEXT
    assert a.preview(("image", "repository")) == REDACTED_TEXT
    assert a.trace(("ingress", "host")).final_value == REDACTED_TEXT


def test_container_under_sensitive_key_hides_children_values(analyze, request_factory):
    a = analyze(request_factory())
    assert a.show(("credentials",)) == REDACTED_TEXT


def test_changed_secret_is_reported_as_changed_without_values(analyze, request_factory):
    a = analyze(request_factory(files=("staging.yaml",)))
    b = analyze(request_factory(files=("production.yaml",)))
    entry = next(e for e in diff_analyses(a, b).entries if e.key == "credentials.password")
    assert entry.status == "modified" and entry.sensitive
    assert entry.a_shown == entry.b_shown == REDACTED_TEXT


def test_unchanged_secret_is_unchanged(analyze, request_factory):
    a = analyze(request_factory(files=("production.yaml",)))
    b = analyze(request_factory(files=("production.yaml",)))
    entry = next(e for e in diff_analyses(a, b).entries if e.key == "credentials.password")
    assert entry.status == "unchanged"


def test_value_search_cannot_be_used_as_a_secret_oracle(analyze, request_factory):
    a = analyze(request_factory())
    assert search_paths(a, "=production-password") == []
    assert search_paths(a, "=password-XYZ") == []
    assert ("replicaCount",) in search_paths(a, "=4")


def test_leak_via_trace_of_parent_path(analyze, request_factory):
    a = analyze(request_factory())
    for path in [("credentials",), ("auth",)]:
        text = json.dumps(a.trace(path).__dict__, default=str)
        for secret in SECRETS:
            assert secret not in text


def test_sensitive_count_is_by_name_not_value(analyze, request_factory):
    stats = analyze(request_factory()).compute_stats()
    assert stats.sensitive == 3  # auth.token, credentials.password, credentials.username
