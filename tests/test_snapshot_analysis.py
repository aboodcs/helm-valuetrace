"""Offline BASE/HEAD interface, outcome, budget, and redaction contracts."""

from __future__ import annotations

import copy
import io
import json
import os
import tarfile
from dataclasses import asdict, replace

import pytest
import yaml

from helm_valuetrace.snapshot_analysis import (
    AnalysisLimits,
    AnalysisOutcome,
    AnalysisPolicy,
    SetterInputs,
    SnapshotConfig,
    analyze_snapshots,
)

CANARY = "PR_CANARY_39e2a82fb917"


def write_chart(root, values=None):
    chart = root / "charts" / "app"
    chart.mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: application\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text(
        yaml.safe_dump(
            values
            if values is not None
            else {
                "replicas": 1,
                "image": {"repository": "nginx", "tag": "1.0"},
                "optional": None,
                "ports": [80, 443],
                "empty": {},
            }
        )
    )
    return SnapshotConfig(root, "charts/app")


@pytest.fixture
def snapshots(tmp_path):
    return write_chart(tmp_path / "BASE-private-a"), write_chart(tmp_path / "HEAD-private-b")


def check_safe_failure(result, outcome):
    assert result.outcome is outcome
    assert not result.successful
    assert not result.report.comparison_complete
    assert result.report.summary is None
    assert result.report.changes == ()
    assert not result.report.truncated
    exposed = repr(result) + repr(asdict(result)) + result.report.to_json()
    assert CANARY not in exposed
    return result.report.to_dict()["diagnostics"][0]["code"]


@pytest.mark.parametrize("major", [3, 4])
def test_identical_snapshots_and_reports_are_stable_across_physical_roots(snapshots, major):
    base, head = snapshots
    first = analyze_snapshots(base, head, helm_major_version=major)
    second = analyze_snapshots(head, base, helm_major_version=major)
    assert first.successful and first.outcome is AnalysisOutcome.CLEAN
    assert first.report.to_json() == second.report.to_json()
    assert first.report.changes == ()
    assert first.report.summary.changed_paths == 0
    doc = first.report.to_dict()
    assert doc["schema_version"] == 1
    assert doc["metadata"]["helm_semantics"] == {"base": major, "head": major}
    assert all(
        doc["metadata"][key] for key in ("before_provenance_complete", "after_provenance_complete")
    )
    assert (
        str(base.root) not in first.report.to_json()
        and str(head.root) not in first.report.to_json()
    )


def test_all_value_dimensions_and_atomic_array_paths(snapshots):
    base, head = snapshots
    changed = replace(
        head,
        setters=SetterInputs(
            set=("replicas=3,image.tag=2.0,ports[0]=8080,optional=configured",),
            set_json=('empty={"port":80},new={"enabled":true}',),
        ),
    )
    result = analyze_snapshots(base, changed)
    assert result.outcome is AnalysisOutcome.CHANGED and result.has_changes
    entries = {entry["key"]: entry for entry in result.report.to_dict()["changes"]}
    assert entries["replicas"]["changes"] == [
        "MODIFIED",
        "WINNING_SOURCE_CHANGED",
        "CONTRIBUTING_SOURCES_CHANGED",
    ]
    assert entries["optional"]["changes"] == [
        "MODIFIED",
        "TYPE_CHANGED",
        "WINNING_SOURCE_CHANGED",
        "CONTRIBUTING_SOURCES_CHANGED",
    ]
    # Helm builds a user array, which replaces the default array atomically.
    assert entries["ports"]["after"]["value"] == [8080]
    assert "new.enabled" in entries
    assert "ports[0]" not in entries


def test_ordered_values_source_only_changes_and_stable_relative_labels(snapshots):
    base, head = snapshots
    for config in (base, head):
        (config.root / "env").mkdir()
        (config.root / "env/base.yaml").write_text("replicas: 2\nimage:\n  tag: '2'\n")
        (config.root / "env/prod.yaml").write_text("replicas: 3\n")
    left = replace(base, values=("env/base.yaml", "env/prod.yaml"))
    right = replace(head, values=("env/base.yaml", "env/prod.yaml"))
    assert analyze_snapshots(left, right).outcome is AnalysisOutcome.CLEAN
    source_change = analyze_snapshots(
        base, replace(head, setters=SetterInputs(set=("replicas=1",)))
    )
    assert source_change.report.summary.changed_paths == 1
    assert source_change.report.to_dict()["changes"][0]["changes"] == [
        "WINNING_SOURCE_CHANGED",
        "CONTRIBUTING_SOURCES_CHANGED",
    ]
    changed = analyze_snapshots(left, replace(right, values=("env/prod.yaml", "env/base.yaml")))
    replicas = next(entry for entry in changed.report.changes if entry.key == "replicas")
    assert replicas.before.value == 3 and replicas.after.value == 2
    assert replicas.before.winning_source.source == "snapshot/env/prod.yaml"
    assert replicas.after.winning_source.source == "snapshot/env/base.yaml"


def test_all_setter_families_use_existing_precedence_and_relative_set_file(snapshots):
    base, head = snapshots
    (head.root / "payload,part.txt").write_text("file-content")
    inputs = SetterInputs(
        set=("replicas=2,target=set",),
        set_string=("target=string,number=003",),
        set_json=('target="json",object={"enabled":true}',),
        set_file=(r"target=payload\,part.txt,file=payload\,part.txt",),
        set_literal=("target=literal,commas",),
    )
    result = analyze_snapshots(base, replace(head, setters=inputs))
    assert result.successful
    entries = {entry.key: entry for entry in result.report.changes}
    assert entries["target"].after.value == "literal,commas"
    assert entries["file"].after.value == "file-content"
    assert entries["file"].after.winning_source.source == "--set-file[1]"
    assert entries["number"].after.value == "003"


def test_secrets_history_private_roots_and_detached_models(snapshots):
    base, head = snapshots
    for config in snapshots:
        (config.root / config.chart / "values.yaml").write_text(
            yaml.safe_dump(
                {
                    "password": CANARY + "_HISTORY",
                    "numeric_password": 927481763201,
                    "items": [{"token": CANARY + "_OLD", "copied_number": 927481763201}],
                    "private_location": str(config.root / "private/data"),
                }
            )
        )
        (config.root / (CANARY + "_HISTORY.yaml")).write_text(
            yaml.safe_dump({"password": CANARY + "_NEW", "replicas": 3})
        )
    changed = replace(
        head,
        values=(CANARY + "_HISTORY.yaml",),
        setters=SetterInputs(set=(f"items[0].token={CANARY}_NEW,items[0].copied_number=0",)),
    )
    result = analyze_snapshots(base, changed)
    assert result.successful
    exposed = (
        repr(result)
        + repr(asdict(result))
        + result.report.to_json()
        + yaml.safe_dump(result.report.to_dict())
    )
    assert CANARY not in exposed and "927481763201" not in exposed
    assert str(base.root) not in exposed and str(head.root) not in exposed
    assert "TraceResult" not in exposed and "Assignment(" not in exposed
    document = result.report.to_dict()
    document["changes"].clear()
    assert result.report.changes


def test_filtering_escaped_keys_and_array_indexes(snapshots):
    base, head = snapshots
    for config in snapshots:
        (config.root / config.chart / "values.yaml").write_text(
            yaml.safe_dump({"a.b": 1, "a": {"b": 1}, "items": [{"port": 80}]})
        )
    changed = replace(head, setters=SetterInputs(set=(r"a\.b=2,a.b=3,items[0].port=443",)))
    result = analyze_snapshots(base, changed, paths=(r"a\.b", "items[0].port"))
    assert {entry.path for entry in result.report.changes} == {("a.b",), ("items",)}
    assert analyze_snapshots(base, changed, paths=("a.b",)).report.changes[0].after.value == 3
    check_safe_failure(
        analyze_snapshots(base, changed, paths=(CANARY,)), AnalysisOutcome.INVALID_INPUT
    )


def test_helm_null_semantics_and_environment_independence(snapshots, monkeypatch):
    base, head = snapshots
    monkeypatch.setenv("HELM_BIN", "/missing/" + CANARY)
    monkeypatch.setenv("GITHUB_WORKSPACE", "/missing/" + CANARY)
    result = analyze_snapshots(
        replace(base, helm_major_version=3), replace(head, helm_major_version=4)
    )
    assert result.successful
    assert result.report.changes[0].key == "optional"
    assert result.report.to_dict()["changes"][0]["changes"] == ["REMOVED"]
    assert result.report.to_dict()["metadata"]["helm_semantics"] == {"base": 3, "head": 4}


@pytest.mark.parametrize(
    "policy", [AnalysisPolicy(strict_unknown=True), AnalysisPolicy(deny_cli_overrides=True)]
)
def test_policy_violations_override_changes_even_with_no_displayed_entries(snapshots, policy):
    base, head = snapshots
    changed = replace(head, setters=SetterInputs(set=("unknown=3",)))
    result = analyze_snapshots(
        base, changed, policy=policy, limits=replace(AnalysisLimits(), max_reported_changes=0)
    )
    assert result.outcome is AnalysisOutcome.VIOLATIONS and not result.successful
    assert result.report.comparison_complete and result.has_changes and result.report.truncated
    assert result.report.changes == ()
    assert result.report.to_dict()["validation"]["head"]["failed"]


def test_schema_validation_reference_and_relative_source_policies(snapshots):
    base, head = snapshots
    for config in snapshots:
        (config.root / config.chart / "values.schema.json").write_text(
            json.dumps({"type": "object", "properties": {"replicas": {"minimum": 2}}})
        )
        (config.root / "override.yaml").write_text("replicas: 3\n")
        (config.root / "reference.yaml").write_text("replicas: 1\nrequired: true\n")
    result = analyze_snapshots(base, head, policy=AnalysisPolicy(strict_schema=True))
    assert result.outcome is AnalysisOutcome.VIOLATIONS and result.report.summary.changed_paths == 0
    assert result.report.to_dict()["validation"]["base"]["schema_errors"] == 1
    denied = analyze_snapshots(
        base,
        replace(head, values=("override.yaml",)),
        policy=AnalysisPolicy(deny_sources=("override.yaml",)),
    )
    assert denied.outcome is AnalysisOutcome.VIOLATIONS
    assert denied.report.to_dict()["validation"]["head"]["denied_sources"] == 1
    reference = analyze_snapshots(
        replace(base, reference_values="reference.yaml"),
        replace(head, reference_values="reference.yaml"),
        policy=AnalysisPolicy(strict_reference=True),
    )
    assert reference.outcome is AnalysisOutcome.VIOLATIONS
    assert reference.report.to_dict()["validation"]["base"]["missing_reference_keys"] == 1


@pytest.mark.parametrize(
    "field,value,code",
    [
        ("max_input_files", 3, "INPUT_FILES_LIMIT"),
        ("max_file_bytes", 10, "FILE_BYTES_LIMIT"),
        ("max_total_input_bytes", 100, "TOTAL_INPUT_BYTES_LIMIT"),
        ("max_resolved_keys", 2, "RESOLVED_KEYS_LIMIT"),
        ("max_assignment_events", 2, "ASSIGNMENT_EVENTS_LIMIT"),
        ("max_nesting_depth", 1, "NESTING_DEPTH_LIMIT"),
        ("execution_seconds", 0.001, "EXECUTION_TIME_LIMIT"),
    ],
)
def test_hard_budgets_never_return_complete_or_clean_comparisons(snapshots, field, value, code):
    result = analyze_snapshots(*snapshots, limits=replace(AnalysisLimits(), **{field: value}))
    assert check_safe_failure(result, AnalysisOutcome.RESOURCE_LIMIT) == code


def test_large_layered_history_is_bounded_before_resolution_finishes(snapshots):
    base, head = snapshots
    for number in range(30):
        (head.root / f"layer{number}.yaml").write_text("replicas: 1\nimage:\n  tag: unchanged\n")
    changed = replace(head, values=tuple(f"layer{number}.yaml" for number in range(30)))
    result = analyze_snapshots(
        base, changed, limits=replace(AnalysisLimits(), max_assignment_events=25)
    )
    assert check_safe_failure(result, AnalysisOutcome.RESOURCE_LIMIT) == "ASSIGNMENT_EVENTS_LIMIT"


@pytest.mark.parametrize("max_changes", [0, 1, 2])
def test_display_change_limit_preserves_complete_full_summary(snapshots, max_changes):
    base, head = snapshots
    changed = replace(head, setters=SetterInputs(set=("replicas=2,image.tag=2,ports[0]=90",)))
    result = analyze_snapshots(
        base, changed, limits=replace(AnalysisLimits(), max_reported_changes=max_changes)
    )
    assert result.successful and result.outcome is AnalysisOutcome.CHANGED and result.has_changes
    assert result.report.comparison_complete and result.report.truncated
    assert result.report.summary.changed_paths == 3
    assert len(result.report.changes) == max_changes
    assert result.report.omitted_changes == 3 - max_changes


def test_byte_limit_discards_large_atomic_change_without_claiming_clean(snapshots):
    base, head = snapshots
    for config, port in ((base, 80), (head, 81)):
        (config.root / config.chart / "values.yaml").write_text(
            yaml.safe_dump({"workers": [{"port": port, "name": f"worker-{i}"} for i in range(500)]})
        )
    result = analyze_snapshots(base, head, limits=replace(AnalysisLimits(), max_report_bytes=2048))
    assert result.outcome is AnalysisOutcome.CHANGED and result.successful and result.has_changes
    assert result.report.comparison_complete and result.report.truncated
    assert result.report.changes == () and result.report.omitted_changes == 1
    assert result.report.to_dict()["truncation"]["byte_limit"]
    assert len(result.report.to_json().encode()) <= 2048


@pytest.mark.parametrize(
    "path",
    [
        "../outside.yaml",
        "/etc/passwd",
        r"C:\outside.yaml",
        "missing/../../outside.yaml",
        "bad\x00name",
    ],
)
def test_traversal_and_absolute_paths_are_invalid_without_echoing_paths(snapshots, path):
    base, head = snapshots
    result = analyze_snapshots(base, replace(head, values=(path,)))
    check_safe_failure(result, AnalysisOutcome.INVALID_INPUT)


@pytest.mark.parametrize(
    "kind", ["values", "directory", "default", "set-file", "root", "hardlink", "fifo"]
)
def test_unsupported_snapshot_links_and_files_never_follow_outside_data(snapshots, tmp_path, kind):
    base, head = snapshots
    outside = tmp_path / (CANARY + ".yaml")
    outside.write_text("password: " + CANARY)
    link = head.root / "outside.yaml"
    if kind == "values":
        link.symlink_to(outside)
        head = replace(head, values=("outside.yaml",))
    elif kind == "directory":
        (head.root / head.chart / "linked").symlink_to(tmp_path, target_is_directory=True)
    elif kind == "default":
        target = head.root / head.chart / "values.yaml"
        target.unlink()
        target.symlink_to(outside)
    elif kind == "set-file":
        link.symlink_to(outside)
        head = replace(head, setters=SetterInputs(set_file=("password=outside.yaml",)))
    elif kind == "root":
        alias = tmp_path / "root-alias"
        alias.symlink_to(head.root, target_is_directory=True)
        head = replace(head, root=alias)
    elif kind == "hardlink":
        os.link(outside, link)
        head = replace(head, values=("outside.yaml",))
    else:
        os.mkfifo(link)
        head = replace(head, values=("outside.yaml",))
    check_safe_failure(analyze_snapshots(base, head), AnalysisOutcome.INVALID_INPUT)


@pytest.mark.parametrize(
    "kind,outcome",
    [
        ("values", AnalysisOutcome.INVALID_INPUT),
        ("chart", AnalysisOutcome.CHART_ERROR),
        ("archive", AnalysisOutcome.CHART_ERROR),
        ("missing", AnalysisOutcome.INVALID_INPUT),
    ],
)
def test_malformed_and_missing_inputs_produce_safe_explicit_failures(snapshots, kind, outcome):
    base, head = snapshots
    if kind == "values":
        (head.root / "invalid.yaml").write_text("password: [" + CANARY)
        head = replace(head, values=("invalid.yaml",))
    elif kind == "chart":
        (head.root / head.chart / "Chart.yaml").write_text("name: [" + CANARY)
    elif kind == "archive":
        (head.root / "invalid.tgz").write_bytes(CANARY.encode())
        head = replace(head, chart="invalid.tgz")
    else:
        head = replace(head, values=(CANARY + ".yaml",))
    check_safe_failure(analyze_snapshots(base, head), outcome)


@pytest.mark.parametrize("kind", ["traversal", "absolute", "symlink", "hardlink", "device"])
def test_unsafe_archives_are_rejected_without_outside_writes(snapshots, tmp_path, kind):
    base, head = snapshots
    outside = tmp_path / (CANARY + "-outside")
    archive = head.root / "attack.tgz"
    with tarfile.open(archive, "w:gz") as stream:
        entry = tarfile.TarInfo(
            "../" + outside.name
            if kind == "traversal"
            else str(outside)
            if kind == "absolute"
            else "chart/" + CANARY
        )
        if kind in ("symlink", "hardlink", "device"):
            entry.type = {
                "symlink": tarfile.SYMTYPE,
                "hardlink": tarfile.LNKTYPE,
                "device": tarfile.CHRTYPE,
            }[kind]
            entry.linkname = str(outside)
            stream.addfile(entry)
        else:
            entry.size = 1
            stream.addfile(entry, io.BytesIO(b"x"))
    check_safe_failure(
        analyze_snapshots(base, replace(head, chart="attack.tgz")), AnalysisOutcome.CHART_ERROR
    )
    assert not outside.exists()


def test_directory_and_safe_archive_have_identical_provenance(snapshots):
    base, head = snapshots
    with tarfile.open(head.root / "chart.tgz", "w:gz") as stream:
        stream.add(head.root / head.chart, arcname="application")
    result = analyze_snapshots(base, replace(head, chart="chart.tgz"))
    assert result.outcome is AnalysisOutcome.CLEAN


def test_archive_expansion_counts_against_file_and_byte_budgets(snapshots):
    base, head = snapshots
    with tarfile.open(head.root / "chart.tgz", "w:gz") as stream:
        for name, content in (
            ("Chart.yaml", b"apiVersion: v2\nname: archive\nversion: 1.0.0\n"),
            ("values.yaml", b"padding: " + b"x" * 5000),
        ):
            entry = tarfile.TarInfo("chart/" + name)
            entry.size = len(content)
            stream.addfile(entry, io.BytesIO(content))
    head = replace(head, chart="chart.tgz")
    result = analyze_snapshots(base, head, limits=replace(AnalysisLimits(), max_file_bytes=1024))
    assert check_safe_failure(result, AnalysisOutcome.RESOURCE_LIMIT) == "FILE_BYTES_LIMIT"


@pytest.mark.parametrize(
    "payload", ["value: &cycle [*cycle]", "data: " + "[" * 40 + "1" + "]" * 40]
)
def test_cyclic_and_excessively_deep_inputs_never_succeed(snapshots, payload):
    base, head = snapshots
    (head.root / "adversarial.yaml").write_text(payload)
    result = analyze_snapshots(base, replace(head, values=("adversarial.yaml",)))
    expected = (
        AnalysisOutcome.INVALID_INPUT if "cycle" in payload else AnalysisOutcome.RESOURCE_LIMIT
    )
    check_safe_failure(result, expected)


def test_snapshot_scripts_hooks_and_modules_are_never_executed(snapshots):
    base, head = snapshots
    marker = head.root / "EXECUTED"
    for name in ("script.py", "hook.sh", "sitecustomize.py"):
        (head.root / head.chart / name).write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
        )
    (head.root / head.chart / "helm_valuetrace").mkdir()
    (head.root / head.chart / "helm_valuetrace/__init__.py").write_text(
        "raise RuntimeError('" + CANARY + "')"
    )
    result = analyze_snapshots(base, head)
    assert result.outcome is AnalysisOutcome.CLEAN
    assert not marker.exists()


def test_advisory_diagnostics_do_not_expose_schema_paths_or_sensitive_names(snapshots):
    base, head = snapshots
    (head.root / head.chart / "values.schema.json").write_text(
        json.dumps({"type": "object", "required": [CANARY]})
    )
    result = analyze_snapshots(base, head)
    assert result.outcome is AnalysisOutcome.CLEAN
    assert result.report.to_dict()["validation"]["head"]["status"] == "warnings"
    assert CANARY not in result.report.to_json()


def test_external_schema_references_cannot_fetch_data(snapshots):
    base, head = snapshots
    (head.root / head.chart / "values.schema.json").write_text(
        json.dumps({"$ref": "https://example.invalid/" + CANARY})
    )
    check_safe_failure(analyze_snapshots(base, head), AnalysisOutcome.INVALID_INPUT)


def test_dependency_paths_cannot_escape_staged_chart(snapshots):
    base, head = snapshots
    (head.root / head.chart / "Chart.yaml").write_text(
        "apiVersion: v2\nname: app\nversion: 1.0.0\ndependencies:\n  - name: ../../" + CANARY + "\n"
    )
    check_safe_failure(
        analyze_snapshots(base, head, experimental_subcharts=True), AnalysisOutcome.CHART_ERROR
    )


@pytest.mark.parametrize(
    "options",
    [
        {"helm_major_version": True},
        {"helm_major_version": 5},
        {"paths": "password"},
        {"limits": replace(AnalysisLimits(), max_report_bytes=1)},
        {"limits": replace(AnalysisLimits(), execution_seconds=float("nan"))},
        {"policy": AnalysisPolicy(deny_sources=(CANARY, 1))},
    ],
)
def test_invalid_control_configuration_is_safe(snapshots, options):
    check_safe_failure(analyze_snapshots(*snapshots, **options), AnalysisOutcome.INVALID_INPUT)


def test_report_order_is_deterministic_and_inputs_are_preserved(snapshots):
    base, head = snapshots
    original = (head.root / head.chart / "values.yaml").read_bytes()
    changed = replace(head, setters=SetterInputs(set=("z=3,a=1,replicas=2",)))
    first, second = analyze_snapshots(base, changed), analyze_snapshots(base, changed)
    assert first.report.to_json() == second.report.to_json()
    assert [entry.key for entry in first.report.changes] == sorted(
        entry.key for entry in first.report.changes
    )
    assert original == (head.root / head.chart / "values.yaml").read_bytes()
    detached = copy.deepcopy(first.report.to_dict())
    detached["summary"]["changed_paths"] = 0
    assert first.report.summary.changed_paths == 3
