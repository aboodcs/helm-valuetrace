"""Diff independently resolved local charts, with optional real Helm cross-checks."""

from __future__ import annotations

import copy
import json
import os
import subprocess

import pytest
import yaml

from helm_valuetrace.analysis.secrets import DEFAULT_SENSITIVE_PATTERNS, REDACTED
from helm_valuetrace.cli import _result_rows
from helm_valuetrace.core import final_assignment, trace_values
from helm_valuetrace.diff import compare_traces
from helm_valuetrace.models import DiffChange, ValueType
from helm_valuetrace.parsers.set_parser import parse_all_set_arguments
from helm_valuetrace.parsers.yaml_loader import load_values_file
from helm_valuetrace.subcharts import discover_subcharts

DEFAULTS = """replicaCount: 1
image:
  repository: nginx
  tag: stable
service:
  port: 80
database:
  password: initial-canary
workers:
  - name: primary
    token: initial-worker-canary
annotations:
  example.com/team: platform
optional: null
"""


def resolve_files(chart, override, *, major, setters=(), extra=None):
    defaults, lines, columns = load_values_file(chart / "values.yaml")
    values, override_lines, _ = load_values_file(override)
    # The same logical source name in each snapshot avoids temporary checkout paths as identity.
    return trace_values(
        defaults,
        "chart/values.yaml",
        lines,
        [(values, "values-prod.yaml", override_lines)],
        default_cols=columns,
        extra_set_entries=extra or parse_all_set_arguments(set_args=list(setters)),
        helm_major_version=major,
    )


def chart_files(tmp_path):
    chart = tmp_path / "chart"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: diff-fixture\nversion: 0.1.0\n")
    (chart / "values.yaml").write_text(DEFAULTS)
    (chart / "templates" / "dump.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: values\ndata:\n"
        "  values.json: {{ .Values | toJson | quote }}\n"
    )
    before_file, after_file = tmp_path / "before.yaml", tmp_path / "after.yaml"
    before_file.write_text(
        "replicaCount: 2\nimage:\n  tag: v1\ndatabase:\n  password: old-db-canary\n"
        "workers:\n  - name: primary\n    token: old-worker-canary\n"
        "obsolete: enabled\n"
    )
    after_file.write_text(
        "replicaCount: 3\nimage:\n  tag: v2\ndatabase:\n  password: new-db-canary\n"
        "workers:\n  - name: primary\n    token: new-worker-canary\n"
        "optional: configured\nfeatureEnabled: true\n"
    )
    return chart, before_file, after_file


@pytest.mark.parametrize("major", [3, 4])
def test_realistic_chart_diff_preserves_resolver_and_existing_structured_contract(tmp_path, major):
    chart, before_file, after_file = chart_files(tmp_path)
    before = resolve_files(chart, before_file, major=major)
    after = resolve_files(chart, after_file, major=major)
    original_before, original_after = copy.deepcopy(before), copy.deepcopy(after)
    old_rows = _result_rows(before, False, DEFAULT_SENSITIVE_PATTERNS)
    new_rows = _result_rows(after, False, DEFAULT_SENSITIVE_PATTERNS)

    result = compare_traces(before, after)
    entries = {entry.key: entry for entry in result.entries}
    assert list(entries) == [
        "database.password",
        "featureEnabled",
        "image.tag",
        "obsolete",
        "optional",
        "replicaCount",
        "workers",
    ]
    assert entries["database.password"].changes == (DiffChange.MODIFIED,)
    assert entries["featureEnabled"].changes == (DiffChange.ADDED,)
    assert entries["obsolete"].changes == (DiffChange.REMOVED,)
    assert entries["workers"].after.value == [{"name": "primary", "token": REDACTED}]
    assert entries["replicaCount"].before.winning_source.source == "values-prod.yaml"
    assert entries["replicaCount"].after.winning_source.line == 1
    assert entries["optional"].before.value_type is (
        ValueType.NULL if major == 3 else ValueType.ABSENT
    )
    for secret in ("old-db-canary", "new-db-canary", "old-worker-canary", "new-worker-canary"):
        assert secret not in json.dumps(result.to_dict()) + repr(result)
    assert before == original_before and after == original_after
    for trace, original in ((before, original_before), (after, original_after)):
        assert trace.history.winners == original.history.winners
        assert trace.history.contributors == original.history.contributors
        assert trace.history.events == original.history.events
        assert trace.history.origins == original.history.origins
    assert _result_rows(before, False, DEFAULT_SENSITIVE_PATTERNS) == old_rows
    assert _result_rows(after, False, DEFAULT_SENSITIVE_PATTERNS) == new_rows
    assert yaml.safe_load(yaml.safe_dump(result.to_dict())) == result.to_dict()


@pytest.mark.parametrize("major", [3, 4])
def test_setter_types_and_source_evidence_are_preserved(tmp_path, major):
    chart, before_file, after_file = chart_files(tmp_path)
    before = resolve_files(
        chart, before_file, major=major, extra=parse_all_set_arguments(set_args=["replicaCount=3"])
    )
    after = resolve_files(
        chart,
        after_file,
        major=major,
        extra=parse_all_set_arguments(set_string_args=["replicaCount=3"]),
    )
    entry = next(
        entry for entry in compare_traces(before, after).entries if entry.key == "replicaCount"
    )
    assert entry.changes == (
        DiffChange.MODIFIED,
        DiffChange.TYPE_CHANGED,
        DiffChange.WINNING_SOURCE_CHANGED,
        DiffChange.CONTRIBUTING_SOURCES_CHANGED,
    )
    assert entry.before.winning_source.source == "--set[1]"
    assert entry.after.winning_source.source == "--set-string[1]"
    assert entry.after.winning_source.column is None
    assert entry.after.winning_source.source == final_assignment(entry.path, after.history).source


@pytest.mark.parametrize("major,variable", [(3, "HELM3_BIN"), (4, "HELM4_BIN")])
def test_diff_inputs_match_real_helm_major(tmp_path, major, variable):
    binary = os.environ.get(variable)
    if not binary:
        pytest.skip(f"requires locally configured {variable}")
    version = subprocess.run(
        [binary, "version", "--template", "{{.Version}}"],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout.strip()
    assert version.lstrip("v").split(".", 1)[0] == str(major)
    chart, before_file, after_file = chart_files(tmp_path)
    traces = []
    for override in (before_file, after_file):
        rendered = subprocess.run(
            [binary, "template", "diff", str(chart), "-f", str(override)],
            check=True,
            capture_output=True,
            text=True,
            timeout=20,
        )
        manifest = yaml.safe_load(rendered.stdout)
        helm_values = json.loads(manifest["data"]["values.json"])
        trace = resolve_files(chart, override, major=major)
        assert trace.values == helm_values
        traces.append(trace)
    result = compare_traces(*traces)
    assert len(result.entries) == 7
    optional = next(entry for entry in result.entries if entry.key == "optional")
    assert optional.before.present is (major == 3)
    assert optional.after.value == "configured"


@pytest.mark.parametrize("major", [3, 4])
def test_dependency_and_propagated_global_provenance_use_existing_resolver(tmp_path, major):
    chart, _, _ = chart_files(tmp_path)
    child = chart / "charts" / "worker"
    child.mkdir(parents=True)
    (child / "Chart.yaml").write_text("apiVersion: v2\nname: worker\nversion: 0.1.0\n")
    (child / "values.yaml").write_text("port: 8080\nglobal: {}\n")
    subcharts = discover_subcharts(chart, displayed_chart=chart)
    before = trace_values(
        {"global": {"region": "east"}},
        "chart/values.yaml",
        {},
        [],
        subcharts=subcharts,
        helm_major_version=major,
    )
    after = trace_values(
        {"global": {"region": "east"}},
        "chart/values.yaml",
        {},
        [({"worker": {"port": 9090}, "global": {"region": "west"}}, "values-prod.yaml", {})],
        subcharts=subcharts,
        helm_major_version=major,
    )
    entries = {entry.path: entry for entry in compare_traces(before, after).entries}
    assert set(entries) == {
        ("global", "region"),
        ("worker", "global", "region"),
        ("worker", "port"),
    }
    assert entries[("worker", "port")].before.winning_source.source_type.value == "default"
    assert entries[("worker", "port")].before.winning_source.source == subcharts[0].source_label
    assert entries[("worker", "port")].after.winning_source.source == "values-prod.yaml"
    for path in (("global", "region"), ("worker", "global", "region")):
        assert entries[path].before.value == "east"
        assert entries[path].after.value == "west"
        assert entries[path].after.winning_source.source == "values-prod.yaml"
