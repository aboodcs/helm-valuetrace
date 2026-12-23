"""CLI diff contract, independently resolved inputs, failure priority, and disclosure tests."""

from __future__ import annotations

import contextlib
import io
import json
from unittest.mock import patch

import pytest
import yaml

from helm_valuetrace.cli import main


def chart(path, values):
    path.mkdir(parents=True, exist_ok=True)
    (path / "Chart.yaml").write_text("apiVersion: v2\nname: cli-diff\nversion: 0.1.0\n")
    (path / "values.yaml").write_text(yaml.safe_dump(values, sort_keys=False))
    return path


@pytest.fixture
def charts(tmp_path):
    return chart(tmp_path / "before" / "chart", {"replicas": 1}), chart(
        tmp_path / "after" / "chart", {"replicas": 3}
    )


def invoke(before, after, *options, major="3"):
    arguments = ["diff", "--before-chart", str(before), "--after-chart", str(after)]
    if major is not None:
        arguments += ["--helm-major-version", major]
    return invoke_args([*arguments, *options])


def invoke_args(arguments):
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        try:
            code = main(arguments)
        except SystemExit as exc:
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def json_report(before, after, *options, major="3", code=0):
    status, stdout, stderr = invoke(before, after, *options, "-o", "json", major=major)
    assert status == code, stderr
    return json.loads(stdout)


@pytest.mark.parametrize("output", ["table", "json", "yaml"])
def test_output_formats_show_values_types_dimensions_summary_and_provenance(charts, output):
    # C4: the full text record is --verbose; the default text is checked below.
    verbose = ("--verbose",) if output == "table" else ()
    status, stdout, stderr = invoke(*charts, "-o", output, *verbose)
    assert status == 0 and stderr == ""
    if output == "table":
        assert "replicas | MODIFIED | 1 (integer) | 3 (integer)" in stdout
        assert "chart/values.yaml" in stdout
        assert "contributors:" in stdout
        assert "1 changed paths" in stdout
        assert "provenance_complete=true" in stdout
        assert "redaction enabled" in stdout
    else:
        report = json.loads(stdout) if output == "json" else yaml.safe_load(stdout)
        entry = report["changes"][0]
        assert entry["path"] == ["replicas"]
        assert entry["changes"] == ["MODIFIED"]
        assert entry["before"]["value"] == 1 and entry["after"]["value"] == 3
        assert entry["before"]["value_type"] == entry["after"]["value_type"] == "integer"
        assert report["summary"]["categories"]["MODIFIED"] == 1
        assert report["metadata"]["before_provenance_complete"]
        assert report["metadata"]["after_provenance_complete"]
        assert report["metadata"]["redaction_enabled"]
        assert report["metadata"]["report_version"] == 1
        assert report["diagnostics"]["before"]["validation_failed"] is False


def test_json_yaml_contract_is_identical_and_deterministic(charts):
    json_a = invoke(*charts, "-o", "json")[1]
    json_b = invoke(*charts, "-o", "json")[1]
    yaml_a = invoke(*charts, "-o", "yaml")[1]
    yaml_b = invoke(*charts, "-o", "yaml")[1]
    assert json_a == json_b and yaml_a == yaml_b
    assert json.loads(json_a) == yaml.safe_load(yaml_a)


@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.parametrize("changed", [False, True])
def test_fail_on_changes_exit_is_opt_in(charts, fail, changed):
    before, after = charts
    if not changed:
        after = before
    options = ["--fail-on-changes"] if fail else []
    report = json_report(before, after, *options, code=5 if fail and changed else 0)
    assert report["summary"]["changed_paths"] == int(changed)


@pytest.mark.parametrize("output", ["table", "json", "yaml"])
def test_source_only_changes_are_displayed_and_gate_exit(charts, output):
    # B7: by default diff compares values; equal values from other sources are no change.
    before, _ = charts
    status, stdout, stderr = invoke(
        before, before, "--after-set", "replicas=1", "--fail-on-changes", "-o", output
    )
    assert status == 0 and stderr == ""
    if output != "table":
        report = json.loads(stdout) if output == "json" else yaml.safe_load(stdout)
        assert report["changes"] == []
        assert report["metadata"]["include_source_changes"] is False
    # With --include-source-changes they are shown and count for --fail-on-changes.
    status, stdout, stderr = invoke(
        before,
        before,
        "--after-set",
        "replicas=1",
        "--fail-on-changes",
        "--include-source-changes",
        "-o",
        output,
    )
    assert status == 5 and stderr == ""
    if output == "table":
        assert "replicas  1  (same value, set elsewhere)" in stdout
    else:
        report = json.loads(stdout) if output == "json" else yaml.safe_load(stdout)
        entry = report["changes"][0]
        assert entry["changes"] == ["WINNING_SOURCE_CHANGED", "CONTRIBUTING_SOURCES_CHANGED"]
        assert entry["before"]["value"] == entry["after"]["value"] == 1
        assert entry["after"]["winning_source"]["source"] == "--set[1]"


def test_multiple_ordered_values_files_per_side_are_independent(charts):
    before, after = charts
    for root, numbers in ((before, (4, 5)), (after, (6, 7))):
        for name, number in zip(("base.yaml", "prod.yaml"), numbers, strict=True):
            (root / name).write_text(f"replicas: {number}\n")
    report = json_report(
        before,
        after,
        "--before-values",
        str(before / "base.yaml"),
        "--before-values",
        str(before / "prod.yaml"),
        "--after-values",
        str(after / "base.yaml"),
        "--after-values",
        str(after / "prod.yaml"),
    )
    entry = report["changes"][0]
    assert entry["before"]["value"] == 5 and entry["after"]["value"] == 7
    assert entry["changes"] == ["MODIFIED"]
    assert entry["before"]["winning_source"]["source"] == "chart/prod.yaml"


@pytest.mark.parametrize(
    "family,before_value,after_value,expected_before,expected_after",
    [
        ("set", "1", "2", 1, 2),
        ("set-string", "1", "2", "1", "2"),
        ("set-json", "[true]", "[1]", [True], [1]),
        ("set-literal", r"one,two\three", r"four,five\six", r"one,two\three", r"four,five\six"),
    ],
)
def test_set_families_per_side(
    charts, family, before_value, after_value, expected_before, expected_after
):
    report = json_report(
        *charts,
        f"--before-{family}",
        f"replicas={before_value}",
        f"--after-{family}",
        f"replicas={after_value}",
    )
    entry = report["changes"][0]
    assert entry["before"]["value"] == expected_before
    assert entry["after"]["value"] == expected_after
    assert entry["before"]["winning_source"]["source_type"] == family
    assert entry["after"]["winning_source"]["source_type"] == family


def test_all_setter_families_follow_existing_precedence_regardless_of_option_order(
    charts, tmp_path
):
    payload = tmp_path / "payload.txt"
    payload.write_text("from-file")
    options = []
    for side in ("before", "after"):
        options += [
            f"--{side}-set-literal",
            f"replicas={side}-literal",
            f"--{side}-set-file",
            f"replicas={payload}",
            f"--{side}-set-string",
            "replicas=string",
            f"--{side}-set",
            "replicas=8",
            f"--{side}-set-json",
            'replicas="json"',
        ]
    entry = json_report(*charts, *options)["changes"][0]
    assert entry["before"]["value"] == "before-literal"
    assert entry["after"]["value"] == "after-literal"
    assert entry["before"]["winning_source"]["source_type"] == "set-literal"


def test_repeatable_set_file_and_set_flags_preserve_side_order(charts, tmp_path):
    one, two = tmp_path / "one.txt", tmp_path / "two.txt"
    one.write_text("first")
    two.write_text("second")
    report = json_report(
        *charts,
        "--before-set-file",
        f"replicas={one}",
        "--before-set-file",
        f"replicas={two}",
        "--after-set",
        "replicas=4",
        "--after-set",
        "replicas=5",
    )
    entry = report["changes"][0]
    assert entry["before"]["value"] == "second"
    assert entry["before"]["winning_source"]["source"] == "--set-file[2]"
    assert entry["after"]["value"] == 5
    assert entry["after"]["winning_source"]["source"] == "--set[2]"


def test_atomic_arrays_and_typed_index_filter(charts):
    before, after = charts
    chart(before, {"servers": [{"port": 80}, {"port": 443}]})
    chart(after, {"servers": [{"port": 8080}, {"port": 443}]})
    report = json_report(before, after, "--path", "servers[0].port")
    assert len(report["changes"]) == 1
    assert report["changes"][0]["path"] == ["servers"]
    assert report["changes"][0]["after"]["value"] == [{"port": 8080}, {"port": 443}]


def test_contributor_change_with_same_value_and_winner(charts):
    before, after = charts
    (before / "a.yaml").write_text("ports: [80, 443]\n")
    (after / "b.yaml").write_text("ports: [80, 443]\n")
    report = json_report(
        before,
        after,
        "--before-values",
        str(before / "a.yaml"),
        "--after-values",
        str(after / "b.yaml"),
        "--before-set",
        "ports[0]=80",
        "--after-set",
        "ports[0]=80",
        "--path",
        "ports",
        "--include-source-changes",  # B7: source-only changes are off by default
    )
    entry = report["changes"][0]
    assert entry["changes"] == ["CONTRIBUTING_SOURCES_CHANGED"]
    assert entry["before"]["value"] == entry["after"]["value"] == [80, 443]
    assert entry["before"]["composite"] and entry["after"]["composite"]


def test_missing_null_boolean_integer_and_type_dimensions(charts):
    before, after = charts
    chart(before, {"removed": None, "enabled": True, "modified": {"port": 80}})
    chart(after, {"added": None, "enabled": 1, "modified": "disabled"})
    entries = {entry["key"]: entry for entry in json_report(before, after)["changes"]}
    assert entries["added"]["changes"] == ["ADDED"]
    assert entries["added"]["before"]["value_type"] == "absent"
    assert entries["added"]["after"]["value_type"] == "null"
    assert entries["removed"]["changes"] == ["REMOVED"]
    assert entries["enabled"]["changes"] == ["MODIFIED", "TYPE_CHANGED"]
    assert entries["modified"]["changes"] == ["MODIFIED", "TYPE_CHANGED"]


def test_repeatable_path_filters_preserve_escaped_key_identity(charts):
    before, after = charts
    chart(before, {"image.tag": "a", "image": {"tag": "a"}, "other": 1})
    chart(after, {"image.tag": "b", "image": {"tag": "b"}, "other": 2})
    report = json_report(
        before, after, "--path", r"image\.tag", "--path", "image.tag", "--path", "image.tag"
    )
    assert {tuple(entry["path"]) for entry in report["changes"]} == {
        ("image.tag",),
        ("image", "tag"),
    }
    assert report["summary"]["changed_paths"] == 2


def test_filter_selects_original_path_before_redaction_collisions(charts):
    before, after = charts
    chart(before, {"credentials": {"alice": 1, "bob": 1}})
    chart(after, {"credentials": {"alice": 2, "bob": "changed-type"}})
    report = json_report(before, after, "--path", "credentials.alice")
    assert len(report["changes"]) == 1
    assert report["changes"][0]["path_redacted"]
    assert report["changes"][0]["changes"] == ["MODIFIED"]
    assert report["summary"]["categories"]["TYPE_CHANGED"] == 0


def test_path_filter_scopes_fail_on_changes_and_handles_removed_paths(charts):
    before, after = charts
    chart(before, {"stable": 1, "removed": None, "changed": 1})
    chart(after, {"stable": 1, "changed": 2})
    report = json_report(before, after, "--path", "stable", "--fail-on-changes")
    assert report["summary"]["changed_paths"] == 0
    report = json_report(before, after, "--path", "removed", "--fail-on-changes", code=5)
    assert report["changes"][0]["changes"] == ["REMOVED"]


def test_filter_under_replaced_object_reports_parent_once(charts):
    before, after = charts
    chart(before, {"service": {"port": 80}})
    chart(after, {"service": "disabled"})
    entry = json_report(before, after, "--path", "service.port")["changes"][0]
    assert entry["path"] == ["service"]


@pytest.mark.parametrize("output", ["table", "json", "yaml"])
def test_canary_secrets_are_protected_in_values_sources_paths_and_diagnostics(charts, output):
    before, after = charts
    old, new = "OLD_CANARY_72cbfe", "NEW_CANARY_319ac5"
    chart(before, {"password": old, "items": [{"token": old}], "credentials": {old: "old-user"}})
    chart(after, {"password": new, "items": [{"token": new}], "credentials": {old: "new-user"}})
    old_file, new_file = before / (old + ".yaml"), after / (new + ".yaml")
    old_file.write_text(f"password: {old}\n{old}: 1\n")
    new_file.write_text(f"password: {new}\n{old}: 2\n")
    status, stdout, stderr = invoke(
        before,
        after,
        "--before-values",
        str(old_file),
        "--after-values",
        str(new_file),
        "-o",
        output,
    )
    assert status == 0
    for canary in (old, new, "old-user", "new-user"):
        assert canary not in stdout + stderr
    assert "<redacted>" in stdout
    assert "diagnostics" in stderr


@pytest.mark.parametrize("output", ["table", "json", "yaml"])
def test_unselected_secrets_still_protect_source_metadata(charts, output):
    before, after = charts
    canary = "UNSELECTED_CANARY_f95aad"
    chart(before, {"password": canary, "replicas": 1})
    chart(after, {"password": canary, "replicas": 1})
    values = before / (canary + ".yaml")
    values.write_text("replicas: 2\n")
    code, stdout, stderr = invoke(
        before, after, "--before-values", str(values), "--path", "replicas", "-o", output
    )
    assert code == 0
    assert canary not in stdout + stderr


@pytest.mark.parametrize("output", ["table", "json", "yaml"])
def test_overwritten_secret_canary_in_surviving_file_label_is_redacted(charts, output):
    before, after = charts
    canary = "OVERWRITTEN_CANARY_97ac2"
    files = []
    for root, number in ((before, 2), (after, 3)):
        values = root / (canary + ".yaml")
        values.write_text(f"password: {canary}\nreplicas: {number}\n")
        files.append(values)
    status, stdout, stderr = invoke(
        before,
        after,
        "--before-values",
        str(files[0]),
        "--after-values",
        str(files[1]),
        "--before-set",
        "password=current-before",
        "--after-set",
        "password=current-after",
        "--path",
        "replicas",
        "-o",
        output,
    )
    assert status == 0
    assert canary not in stdout + stderr


def test_custom_redaction_paths_and_patterns_are_additive(charts):
    before, after = charts
    chart(
        before,
        {
            "literal.key": "old-canary",
            "literal": {"key": "public-a"},
            "data": "private-a",
            "password": "hidden-a",
        },
    )
    chart(
        after,
        {
            "literal.key": "new-canary",
            "literal": {"key": "public-b"},
            "data": "private-b",
            "password": "hidden-b",
        },
    )
    report = json_report(
        before, after, "--redact-path", r"literal\.key", "--redact-pattern", "data"
    )
    entries = {tuple(entry["path"]): entry for entry in report["changes"]}
    assert entries[("literal.key",)]["before"]["value"] == "<redacted>"
    assert entries[("literal", "key")]["before"]["value"] == "public-a"
    assert entries[("data",)]["before"]["value"] == "<redacted>"
    assert entries[("password",)]["before"]["value"] == "<redacted>"


@pytest.mark.parametrize(
    "options",
    [
        ["--no-redact"],
        ["--helm-major-version", "CANARY_INVALID"],
        ["--output", "CANARY_INVALID"],
        ["--before-set-json", 'password="CANARY_INVALID'],
        ["--before-set", "password=CANARY_INVALID,broken"],
        ["--path", "CANARY_INVALID["],
        ["--redact-path", "CANARY_INVALID["],
        ["--path", "CANARY_INVALID"],
        ["--CANARY_INVALID"],
    ],
)
def test_invalid_arguments_and_paths_return_1_without_echoing_secrets(charts, options):
    code, stdout, stderr = invoke(*charts, *options)
    assert code == 1 and stdout == ""
    assert "CANARY_INVALID" not in stderr


@pytest.mark.parametrize("side", ["before", "after"])
def test_missing_or_malformed_values_have_safe_side_diagnostics(charts, side):
    file = charts[0] / "CANARY_FILENAME.yaml"
    # B8: a missing file is named with its side; its path is not a secret.
    code, stdout, stderr = invoke(*charts, f"--{side}-values", str(file))
    assert code == 1 and stdout == ""
    assert f"{side.upper()}: values file not found: {file}" in stderr
    # A malformed file: its content (which can hold secrets) is never printed.
    file.write_text("password: [CANARY_CONTENT\n")
    code, stdout, stderr = invoke(*charts, f"--{side}-values", str(file))
    assert code == 1 and stdout == ""
    assert side.upper() in stderr
    assert "CANARY_CONTENT" not in stderr


@pytest.mark.parametrize("side", ["before", "after"])
def test_missing_set_file_has_safe_diagnostic(charts, side):
    code, stdout, stderr = invoke(
        *charts, f"--{side}-set-file", f"password={charts[0]}/CANARY_FILENAME"
    )
    assert code == 1 and stdout == ""
    assert "CANARY_FILENAME" not in stderr


def test_help_and_usage_never_echo_supplied_secret_arguments(charts):
    code, stdout, stderr = invoke(*charts, "--before-set", "password=HELP_CANARY", "--help")
    assert code == 0
    assert "HELP_CANARY" not in stdout + stderr
    assert "--before-set-literal" in stdout and "--fail-on-changes" in stdout
    assert "Redaction is always enabled" in " ".join(stdout.split())
    code, stdout, stderr = invoke_args(["diff", "--before-set", "password=HELP_CANARY"])
    assert code == 1 and stdout == "" and "HELP_CANARY" not in stderr


@pytest.mark.parametrize("stage", ["_resolve_side", "compare_traces", "render_diff"])
def test_internal_failures_return_4_without_exception_contents(charts, stage):
    with patch("helm_valuetrace.diff_cli." + stage, side_effect=RuntimeError("INTERNAL_CANARY")):
        code, stdout, stderr = invoke(*charts, "--fail-on-changes")
    assert code == 4 and stdout == ""
    assert "INTERNAL_CANARY" not in stderr and "Internal error" in stderr


def test_strict_validation_takes_precedence_over_filtered_changes(charts):
    report = json_report(
        *charts,
        "--after-set",
        "CANARY_UNKNOWN=2",
        "--strict-unknown",
        "--path",
        "replicas",
        "--fail-on-changes",
        code=2,
    )
    assert report["diagnostics"]["after"]["validation_failed"]
    assert "CANARY_UNKNOWN" not in json.dumps(report)


def test_denied_sources_and_cli_overrides_return_policy_exit_2(charts):
    before, after = charts
    values = before / "denied.yaml"
    values.write_text("replicas: 4\n")
    report = json_report(
        before,
        after,
        "--before-values",
        str(values),
        "--before-deny-source",
        "*denied*",
        "--fail-on-changes",
        code=2,
    )
    assert report["diagnostics"]["before"]["denied_sources"] == 1
    report = json_report(before, after, "--after-set", "replicas=5", "--deny-cli-overrides", code=2)
    assert report["diagnostics"]["after"]["denied_sources"] == 1


def test_schema_warnings_are_safe_and_strict_schema_uses_exit_2(charts):
    for root in charts:
        (root / "values.schema.json").write_text(
            json.dumps({"type": "object", "properties": {"replicas": {"type": "string"}}})
        )
    report = json_report(*charts)
    assert report["diagnostics"]["before"]["schema_errors"] == 1
    report = json_report(*charts, "--strict-schema", "--fail-on-changes", code=2)
    assert report["diagnostics"]["after"]["validation_failed"]


def test_strict_schema_requires_both_schemas_and_invalid_helm_configuration_is_input_error(
    charts, monkeypatch
):
    code, stdout, stderr = invoke(*charts, "--strict-schema", "--fail-on-changes")
    assert code == 1 and stdout == ""
    assert "BEFORE" in stderr
    monkeypatch.setenv("HELM_BIN", "/CANARY_MISSING/helm")
    code, stdout, stderr = invoke(*charts, major=None)
    assert code == 1 and stdout == ""
    assert "CANARY_MISSING" not in stderr


def test_strict_reference_reuses_existing_validation(charts, tmp_path):
    reference = tmp_path / "reference.yaml"
    reference.write_text("replicas: 1\nrequired: 1\n")
    report = json_report(
        *charts,
        "--before-reference-values",
        str(reference),
        "--after-reference-values",
        str(reference),
        "--strict-reference",
        code=2,
    )
    assert report["diagnostics"]["before"]["missing_reference_keys"] == 1
    assert invoke(*charts, "--strict-reference")[0] == 1


def test_stable_source_roots_avoid_checkout_path_noise(charts, tmp_path):
    before, after = charts
    roots = [before.parent, after.parent]
    for root in roots:
        (root / "env.yaml").write_text("replicas: 7\n")
    report = json_report(
        before,
        after,
        "--before-values",
        str(roots[0] / "env.yaml"),
        "--after-values",
        str(roots[1] / "env.yaml"),
        "--before-source-root",
        str(roots[0]),
        "--after-source-root",
        str(roots[1]),
    )
    assert report["changes"] == []
    for root in (tmp_path / "missing", before):
        code, stdout, _ = invoke(
            before,
            after,
            "--before-values",
            str(roots[0] / "env.yaml"),
            "--before-source-root",
            str(root),
        )
        assert code == 1 and stdout == ""


def test_explicit_major_is_offline_and_per_side_override_wins(charts, monkeypatch):
    before, after = charts
    chart(before, {"optional": None})
    chart(after, {"optional": None})
    monkeypatch.setenv("HELM_BIN", "/CANARY_MISSING/helm")
    with patch(
        "helm_valuetrace.cli.subprocess.run", side_effect=AssertionError("Helm must not run")
    ):
        report = json_report(before, after, "--after-helm-major-version", "4")
        assert report["changes"][0]["changes"] == ["REMOVED"]
        assert report["metadata"]["before_helm_major_version"] == 3
        assert report["metadata"]["after_helm_major_version"] == 4
        report = json_report(
            before,
            after,
            "--before-helm-major-version",
            "3",
            "--after-helm-major-version",
            "4",
            major=None,
        )
        assert report["summary"]["changed_paths"] == 1


def test_default_is_helm3_without_path_probe(charts, monkeypatch):
    monkeypatch.delenv("HELM_BIN", raising=False)
    monkeypatch.setenv("PATH", "")
    with patch(
        "helm_valuetrace.cli.subprocess.run", side_effect=AssertionError("No executable needed")
    ):
        report = json_report(*charts, major=None)
    assert (
        report["metadata"]["before_helm_major_version"]
        == report["metadata"]["after_helm_major_version"]
        == 3
    )


def test_legacy_trace_explain_and_chart_named_diff_remain_available(charts, monkeypatch):
    before, _ = charts
    code, stdout, stderr = invoke_args([str(before), "--helm-major-version", "3", "-o", "json"])
    assert code == 0 and stderr == ""
    report = json.loads(stdout)
    assert "values" in report and "changes" not in report
    assert invoke_args([str(before), "explain", "replicas"])[0] == 0
    assert invoke_args([str(before), "--explain", "replicas"])[0] == 0
    named = chart(before.parent / "diff", {"replicas": 1})
    monkeypatch.chdir(named.parent)
    assert invoke_args(["./diff", "-o", "json"])[0] == 0
    # Merge: B-style dispatch makes bare "diff" the subcommand; a chart named diff uses ./diff.
    code, stdout, _ = invoke_args(["./diff", "-o", "json"])
    assert code == 0 and "values" in json.loads(stdout)
    report = json_report(before, named)
    assert report["metadata"]["command"] == "diff"


@pytest.mark.parametrize(
    ("option", "target", "message"),
    [
        ("--before-values", "nope.yaml", "BEFORE: values file not found: {path} (--before-values)"),
        ("--after-values", "nope.yaml", "AFTER: values file not found: {path} (--after-values)"),
        (
            "--after-values",
            "folder",
            "AFTER: --after-values {path} is a folder; give a values file",
        ),
        (
            "--before-reference-values",
            "nope.yaml",
            "BEFORE: values file not found: {path} (--before-reference-values)",
        ),
    ],
)
def test_diff_names_the_missing_path_and_side(tmp_path, capsys, option, target, message):
    # B8: the message said only "configuration input is invalid (details omitted)".
    from helm_valuetrace.cli import main

    chart = tmp_path / "c"
    chart.mkdir()
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text("secretish: do-not-print\n")
    (tmp_path / "folder").mkdir()
    path = tmp_path / target
    code = main(
        ["diff", "--before-chart", str(chart), "--after-chart", str(chart), option, str(path)]
    )
    err = capsys.readouterr().err
    assert code == 1
    assert message.format(path=path) in err
    assert "do-not-print" not in err


def test_text_output_is_two_lines_a_key_and_verbose_is_the_full_record(tmp_path, capsys):
    # C4: five lines a key, three of them internal flags.
    from helm_valuetrace.cli import main

    chart = tmp_path / "c"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text("port: 80\nname: web\nold: 1\n")
    (tmp_path / "a.yaml").write_text("port: '80'\nnew: x\nold: null\n")
    argv = ["diff", "--before-chart", str(chart), "--after-chart", str(chart)]
    argv += ["--after-values", str(tmp_path / "a.yaml"), "--helm-major-version", "4"]
    assert main(argv) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "HELM VALUETRACE DIFF (Helm 4 rules)"
    body = lines[1 : lines.index("")]
    assert len(body) == 2 * 3
    assert body[0].split() == ["+", "new", '"x"']
    assert body[1].strip().endswith("/a.yaml:2")
    assert body[2].split()[:2] == ["-", "old"]
    assert body[4].split() == [
        "~",
        "port",
        "80",
        "->",
        '"80"',
        "(type:",
        "integer",
        "->",
        "string)",
    ]
    assert "provenance_complete" not in "\n".join(lines)
    assert main([*argv, "--verbose"]) == 0
    verbose = capsys.readouterr().out
    assert "KEY | CHANGES" in verbose and "provenance_complete=true" in verbose
