"""Offline PR Markdown contract, adversarial input and deterministic resource bounds."""

from __future__ import annotations

import copy
import json
import random
from dataclasses import asdict, replace
from unittest.mock import patch

import pytest

from helm_valuetrace.models import DiffChange

# Merge: Line A's canonical renderer is models.canonical_path_text (diff/reports only).
from helm_valuetrace.models import canonical_path_text as path_text
from helm_valuetrace.pr_reporting import (
    REPORT_MARKER,
    MarkdownLimits,
    PRReportError,
    render_pr_report,
)
from helm_valuetrace.snapshot_analysis import (
    AnalysisOutcome,
    SetterInputs,
    SnapshotConfig,
    analyze_snapshots,
)
from helm_valuetrace.snapshot_analysis.report import failure_report

CANARY = "MARKDOWN_CONFIDENTIAL_71ad836e"


@pytest.fixture(scope="module")
def safe_result(tmp_path_factory):
    root = tmp_path_factory.mktemp("pr-markdown-safe")
    chart = root / "chart"
    chart.mkdir()
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: app\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text("replicas: 1\n")
    base = SnapshotConfig(root, "chart")
    head = replace(base, setters=SetterInputs(set=("replicas=3",)))
    result = analyze_snapshots(base, head)
    assert result.successful
    return result


@pytest.fixture
def document(safe_result):
    return safe_result.report.to_dict()


def normalized(document):
    categories = {
        change.value: sum(change.value in entry["changes"] for entry in document["changes"])
        for change in DiffChange
    }
    document["summary"] = {"changed_paths": len(document["changes"]), "categories": categories}
    document["truncation"] = {
        "truncated": False,
        "omitted_changes": 0,
        "change_limit": False,
        "byte_limit": False,
    }
    document["status"] = "changed" if document["changes"] else "clean"
    if any(value["failed"] for value in document["validation"].values()):
        document["status"] = "violations"
    return document


def render(document, **limits):
    return render_pr_report(json.dumps(document), limits=MarkdownLimits(**limits))


def assert_safe_error(report, **kwargs):
    with pytest.raises(PRReportError) as caught:
        render_pr_report(report, **kwargs)
    error = caught.value
    assert CANARY not in str(error) + repr(error)
    assert error.__context__ is None and error.__cause__ is None
    return error


def assert_safe_markup(markdown):
    assert markdown.count(REPORT_MARKER) == 1 and markdown.startswith(REPORT_MARKER + "\n")
    assert "```" not in markdown and "@" not in markdown
    assert "<img" not in markdown and "<script" not in markdown and "<a " not in markdown
    assert "\r" not in markdown and "\x00" not in markdown and "\x1b" not in markdown
    for line in markdown.splitlines():
        assert line.count("`") % 2 == 0
        if line.startswith("| "):
            # Only trusted separators survive; untrusted pipes are visible escapes.
            assert line.count("|") in (3, 7, 8)


def test_typed_result_report_and_json_have_identical_detached_outputs(safe_result):
    reports = [
        render_pr_report(value)
        for value in (
            safe_result,
            safe_result.report,
            safe_result.report.to_json(),
        )
    ]
    assert reports[0] == reports[1] == reports[2]
    output = reports[0]
    assert output.analysis_outcome is AnalysisOutcome.CHANGED
    assert output.comparison_complete and output.displayed_changes == 1
    assert not output.display_truncated and output.omitted_changes == 0
    assert output.byte_count == len(output.markdown.encode())
    assert set(asdict(output)) <= {
        "markdown",
        "analysis_outcome",
        "comparison_complete",
        "total_changed_paths",
        "displayed_changes",
        "omitted_changes",
        "input_truncated",
        "display_truncated",
        "truncated_fields",
        "details_truncated",
        "byte_count",
    }
    assert_safe_markup(output.markdown)


def test_clean_report_is_explicit_and_has_zero_counts(document):
    document["changes"] = []
    output = render(normalized(document))
    assert output.analysis_outcome is AnalysisOutcome.CLEAN
    assert "Clean comparison" in output.markdown and "Total changed paths:** 0" in output.markdown
    assert "Displaying 0 of 0" in output.markdown
    assert "### Changes" not in output.markdown


@pytest.mark.parametrize("category", ["WINNING_SOURCE_CHANGED", "CONTRIBUTING_SOURCES_CHANGED"])
def test_source_only_changes_are_displayed_with_identical_values(document, category):
    change = document["changes"][0]
    change["after"]["value"] = change["before"]["value"]
    change["changes"] = [category]
    output = render(normalized(document))
    assert output.displayed_changes == 1 and f"| {category} |" in output.markdown
    assert "`1` | `1`" in output.markdown
    assert "chart/values.yaml" in output.markdown and "--set" in output.markdown


@pytest.mark.parametrize("category", ["ADDED", "REMOVED"])
def test_added_removed_preserve_absence_and_null(document, category):
    change = document["changes"][0]
    absent = "before" if category == "ADDED" else "after"
    present = "after" if absent == "before" else "before"
    change[absent].update(
        present=False,
        value=None,
        value_type="absent",
        winning_source=None,
        contributing_sources=[],
        sensitive=False,
        composite=False,
    )
    change[present].update(value=None, value_type="null")
    change["changes"] = [category]
    output = render(normalized(document))
    assert "`<absent>`" in output.markdown and "`null`" in output.markdown
    assert "absent → null" in output.markdown or "null → absent" in output.markdown


def test_type_and_provenance_dimensions_are_preserved_together(document):
    change = document["changes"][0]
    change["before"].update(value=True, value_type="boolean")
    change["changes"].append("TYPE_CHANGED")
    output = render(normalized(document))
    for category in change["changes"]:
        assert category in output.markdown
    assert "boolean → integer" in output.markdown


@pytest.mark.parametrize(
    "path", [("literal.key",), ("literal", "key"), ("workers", 0, "port"), ("workers", "0", "port")]
)
def test_canonical_typed_path_identity_is_preserved(document, path):
    change = document["changes"][0]
    change["path"] = list(path)
    change["key"] = path_text(path)
    output = render(document)
    assert output.displayed_changes == 1
    assert (
        output.markdown != render(normalized({**copy.deepcopy(document), "changes": []})).markdown
    )
    shown = "`workers[0].port`" if 0 in path else None
    assert shown in output.markdown if shown else "[0" not in output.markdown


@pytest.mark.parametrize(
    "payload",
    [
        "`\n## Forged report\n![image](https://attacker.invalid/a)",
        "```html\n<script>alert(1)</script>\n```",
        '<img src="https://attacker.invalid/x" onerror="alert(1)">',
        "[click](javascript:alert(1))",
        "@everyone @org/team @maintainer",
        "| fake | row |\n# Helm ValueTrace",
        "[link]: https://attacker.invalid\n\n[link]",
        REPORT_MARKER,
        "\x1b[2J\r\x00\t",
        "safe\u202eexe\u202c\u200b\ufeff",
        "日本語 🐍 e\u0301 \u2028\u2029",
        r"\u0040everyone\u0060",
    ],
)
@pytest.mark.parametrize("field", ["path", "value", "winning_source", "contributor"])
def test_untrusted_text_cannot_inject_markdown_html_mentions_or_controls(document, payload, field):
    change = document["changes"][0]
    if field == "path":
        change["path"] = [payload]
        change["key"] = path_text((payload,))
    elif field == "value":
        change["after"].update(value=payload, value_type="string")
        change["changes"].append("TYPE_CHANGED")
    else:
        target = (
            change["after"]["winning_source"]
            if field == "winning_source"
            else change["after"]["contributing_sources"][0]
        )
        target["source"] = "snapshot/" + payload
    output = render(normalized(document))
    assert_safe_markup(output.markdown)
    assert "\n## Forged report" not in output.markdown
    assert all(ord(char) < 127 or char in "→—" for char in output.markdown)
    assert render(document) == output


@pytest.mark.parametrize(
    "finding", ["unknown_keys", "missing_reference_keys", "schema_errors", "denied_sources"]
)
def test_validation_and_policy_failures_keep_comparison_counts(document, finding):
    document["validation"]["head"].update({finding: 1, "failed": True, "status": "violations"})
    output = render(normalized(document))
    assert output.analysis_outcome is AnalysisOutcome.VIOLATIONS and output.comparison_complete
    assert output.total_changed_paths == 1 and "Validation or policy violations" in output.markdown
    assert "| HEAD | violations |" in output.markdown


def test_advisory_warnings_are_not_misrepresented_as_failures(document):
    document["validation"]["head"].update(unknown_keys=2, status="warnings")
    output = render(document)
    assert output.analysis_outcome is AnalysisOutcome.CHANGED
    assert "| HEAD | warnings | 2 |" in output.markdown


@pytest.mark.parametrize(
    "outcome",
    [
        AnalysisOutcome.INVALID_INPUT,
        AnalysisOutcome.RESOURCE_LIMIT,
        AnalysisOutcome.CHART_ERROR,
        AnalysisOutcome.INTERNAL_ERROR,
    ],
)
def test_incomplete_failures_never_look_clean_or_echo_diagnostics(outcome):
    report = failure_report(outcome, CANARY + "\n<script>@owner</script>")
    output = render_pr_report(report)
    assert not output.comparison_complete and output.total_changed_paths is None
    assert output.omitted_changes is None and not output.display_truncated
    assert (
        "No change summary is available" in output.markdown
        and "not a clean comparison" in output.markdown
    )
    assert CANARY not in repr(output) and "<script>" not in output.markdown
    assert "Total changed paths" not in output.markdown


def test_sensitive_composites_and_redacted_metadata_are_masked_as_a_whole(document):
    change = document["changes"][0]
    change.update(path=["<redacted>"], key="<redacted>", path_redacted=True, sensitive=True)
    for side in ("before", "after"):
        change[side].update(
            value={"nested": {"password": "<redacted>"}, "visible": "safe sibling"},
            value_type="object",
            sensitive=True,
        )
        change[side]["winning_source"].update(source="prefix/<redacted>.yaml", redacted=True)
        change[side]["contributing_sources"][0].update(
            source="prefix/<redacted>.yaml", redacted=True
        )
    output = render(document)
    assert "safe sibling" not in output.markdown
    assert "`<redacted>`" in output.markdown and "`<redacted path>`" in output.markdown
    assert "`<redacted source>`" in output.markdown and "metadata redacted" in output.markdown


@pytest.mark.parametrize("nested", [False, True])
def test_unredacted_sensitive_contract_is_rejected_without_echoing_canaries(document, nested):
    change = document["changes"][0]
    if nested:
        change["after"].update(value=[{"password": CANARY}], value_type="array", sensitive=True)
        change["changes"].append("TYPE_CHANGED")
    else:
        change["path"] = ["password"]
        change["key"] = "password"
        change["after"].update(value=CANARY, value_type="string", sensitive=True)
        change["before"].update(value="<redacted>", value_type="string", sensitive=True)
    change["sensitive"] = True
    assert_safe_error(json.dumps(normalized(document)))


def test_count_byte_and_field_limits_preserve_summary_and_stable_prefix(document):
    template = document["changes"][0]
    document["changes"] = []
    for index in range(500):
        item = copy.deepcopy(template)
        item.update(path=[f"key_{index:04}"], key=f"key_{index:04}")
        document["changes"].append(item)
    normalized(document)
    output = render(document, max_markdown_bytes=2048, max_displayed_changes=500)
    assert output.byte_count <= 2048 and output.display_truncated and output.comparison_complete
    assert (
        output.total_changed_paths == 500
        and output.omitted_changes == 500 - output.displayed_changes
    )
    assert "Total changed paths:** 500" in output.markdown
    assert "Display truncated" in output.markdown
    limited = render(document, max_displayed_changes=2, include_details=False)
    assert limited.displayed_changes == 2 and "`key_0001`" in limited.markdown
    assert "key_0002" not in limited.markdown


def test_upstream_and_markdown_truncation_are_distinct(document):
    document["summary"]["changed_paths"] = 10
    for category in document["changes"][0]["changes"]:
        document["summary"]["categories"][category] = 10
    document["truncation"].update(truncated=True, omitted_changes=9, change_limit=True)
    output = render(document, max_displayed_changes=0)
    assert output.input_truncated and output.display_truncated and output.comparison_complete
    assert output.total_changed_paths == 10 and output.omitted_changes == 10
    assert "9 changes omitted by the structured report; 1 additional" in output.markdown


def test_large_atomic_value_preview_does_not_serialize_the_entire_value(document, monkeypatch):
    change = document["changes"][0]
    change["after"].update(value=["x" * 200_000], value_type="array")
    change["changes"].append("TYPE_CHANGED")
    encoded = json.dumps(normalized(document))
    import helm_valuetrace.pr_reporting.markdown as module

    original = module.json.dumps
    calls = []

    def bounded(value, **kwargs):
        calls.append(len(value) if type(value) is str else 0)
        assert type(value) not in (list, dict)
        assert type(value) is not str or len(value) <= 1
        return original(value, **kwargs)

    monkeypatch.setattr(module.json, "dumps", bounded)
    output = render_pr_report(encoded, limits=MarkdownLimits(max_field_bytes=64))
    assert output.truncated_fields > 0 and output.byte_count <= 24 * 1024
    assert len(calls) < 100


def test_optional_detail_count_and_byte_budgets_are_enforced(document):
    sources = document["changes"][0]["after"]["contributing_sources"]
    template = sources[0]
    sources[:] = [dict(template, source=f"source-{index}.yaml") for index in range(100)]
    output = render(document, max_detail_sources=2)
    assert "(+98 omitted)" in output.markdown and output.details_truncated
    disabled = render(document, include_details=False)
    assert "### Contributing sources" not in disabled.markdown and disabled.details_truncated
    zero = render(document, max_details_bytes=0)
    assert zero.details_truncated and "### Contributing sources" not in zero.markdown
    extreme = render(
        document,
        max_markdown_bytes=2048,
        max_field_bytes=16384,
        max_detail_sources=100,
        max_details_bytes=1048576,
    )
    assert extreme.byte_count <= 2048


@pytest.mark.parametrize(
    "field,value",
    [
        ("schema_version", 2),
        ("schema_version", True),
        ("status", CANARY),
        ("comparison_complete", False),
        ("summary", None),
        ("changes", {}),
        ("diagnostics", [{"code": CANARY, "message": CANARY}]),
        ("metadata", {"private_root": CANARY}),
        ("validation", None),
    ],
)
def test_invalid_top_level_contracts_are_rejected_safely(document, field, value):
    document[field] = value
    assert_safe_error(json.dumps(document))


@pytest.mark.parametrize(
    "mutator",
    [
        lambda d: d.update(extra=CANARY),
        lambda d: d["summary"].update(changed_paths=True),
        lambda d: d["summary"]["categories"].update(MODIFIED=-1),
        lambda d: d["changes"][0].update(path=[False]),
        lambda d: d["changes"][0].update(key=CANARY),
        lambda d: d["changes"][0].update(changes=["UNKNOWN"]),
        lambda d: d["changes"][0]["changes"].append("MODIFIED"),
        lambda d: d["changes"][0]["after"].update(value_type="UNKNOWN"),
        lambda d: d["changes"][0]["after"].update(value=True),
        lambda d: d["changes"][0]["after"]["winning_source"].update(source_type=CANARY),
        lambda d: d["changes"][0]["after"]["winning_source"].update(line=CANARY),
        lambda d: d["changes"][0]["after"].update(sensitive="true"),
        lambda d: d["truncation"].update(omitted_changes=3),
        lambda d: d["metadata"]["helm_semantics"].update(base=True),
        lambda d: d["metadata"].update(
            git={"base_commit": CANARY, "head_commit": "a" * 40, "object_format": "sha1"}
        ),
    ],
)
def test_inconsistent_nested_contracts_are_rejected_safely(document, mutator):
    mutator(document)
    assert_safe_error(json.dumps(document))


@pytest.mark.parametrize(
    "payload",
    [
        '{"schema_version":1,"schema_version":2}',
        '{"value":NaN}',
        '{"value":Infinity}',
        '{"value":1e999}',
        '["' + CANARY + '"]',
        CANARY,
        '{"bad": "' + CANARY,
        "[" * 1000 + "0" + "]" * 1000,
        '{"integer":' + "9" * 1000 + "}",
    ],
)
def test_malformed_duplicate_deep_and_nonfinite_json_is_rejected_without_exception_context(payload):
    assert_safe_error(payload)


@pytest.mark.parametrize("report", [None, {}, [], b"{}", object()])
def test_unsupported_input_objects_are_not_interpreted_or_serialized(report):
    assert_safe_error(report)


@pytest.mark.parametrize(
    "key,value",
    [
        ("max_markdown_bytes", 2047),
        ("max_markdown_bytes", True),
        ("max_displayed_changes", -1),
        ("max_field_bytes", 31),
        ("include_details", 1),
        ("max_details_bytes", -1),
        ("max_input_bytes", 100),
        ("max_detail_sources", 101),
    ],
)
def test_invalid_renderer_controls_have_safe_errors(safe_result, key, value):
    assert_safe_error(safe_result, limits=MarkdownLimits(**{key: value}))


def test_input_size_is_checked_before_json_parser(document):
    encoded = json.dumps(document)
    with patch(
        "helm_valuetrace.pr_reporting.schema.json.loads",
        side_effect=AssertionError("parser must not run"),
    ):
        assert_safe_error(encoded + " " * 5000, limits=MarkdownLimits(max_input_bytes=2048))


def test_marker_is_constant_and_typed_wrapper_mismatch_is_rejected(safe_result):
    assert REPORT_MARKER == "<!-- helm-valuetrace:pr-report:v1 -->"
    assert render_pr_report(safe_result).markdown.count(REPORT_MARKER) == 1
    assert_safe_error(replace(safe_result, outcome=AnalysisOutcome.CLEAN))


def test_deterministic_adversarial_property_cases_have_no_markup_escape(document):
    randomizer = random.Random(20261010)
    alphabet = "abc019`<>@|[]!#*_~\\\r\n\t\x00" + "\u202e\u200b日本語"
    for _ in range(64):
        value = "".join(randomizer.choice(alphabet) for _ in range(randomizer.randrange(1, 300)))
        case = copy.deepcopy(document)
        case["changes"][0]["after"].update(value=value, value_type="string")
        case["changes"][0]["changes"].append("TYPE_CHANGED")
        normalized(case)
        first = render(case, max_field_bytes=64)
        assert first == render(case, max_field_bytes=64)
        assert first.byte_count <= 24 * 1024 and first.comparison_complete
        assert_safe_markup(first.markdown)


@pytest.mark.parametrize("name", ["", " ", " surrounded ", " leading", "trailing "])
def test_empty_and_edge_whitespace_paths_cannot_change_code_span_structure(document, name):
    change = document["changes"][0]
    change.update(path=[name], key=name)
    output = render(document)
    assert "``" not in output.markdown
    assert_safe_markup(output.markdown)
    if name == "":
        assert "`<empty>`" in output.markdown
    elif name.startswith(" ") or name.endswith(" "):
        assert r"\u0020" in output.markdown


@pytest.mark.parametrize(
    "label", ["/home/private/" + CANARY, "C:\\private\\" + CANARY, "\\\\server\\" + CANARY]
)
def test_absolute_source_labels_violate_the_safe_snapshot_contract(document, label):
    document["changes"][0]["after"]["winning_source"]["source"] = label
    assert_safe_error(json.dumps(document))


def test_sensitive_names_cannot_bypass_redaction_by_clearing_the_flag(document):
    change = document["changes"][0]
    change.update(path=["password"], key="password")
    change["after"].update(value=CANARY, value_type="string")
    change["before"].update(value="safe", value_type="string")
    assert_safe_error(json.dumps(normalized(document)))


def test_summary_only_report_with_maximum_counters_fits_minimum_byte_budget(document):
    maximum = 2**63 - 1
    document["changes"] = []
    document["summary"] = {
        "changed_paths": maximum,
        "categories": {category.value: maximum for category in DiffChange},
    }
    document["summary"]["categories"].update(ADDED=0, REMOVED=0)
    document["truncation"].update(truncated=True, omitted_changes=maximum, change_limit=True)
    for counts in document["validation"].values():
        counts.update(
            unknown_keys=maximum,
            schema_errors=maximum,
            missing_reference_keys=maximum,
            denied_sources=maximum,
            failed=True,
            status="violations",
        )
    document["status"] = "violations"
    document["metadata"]["git"] = {
        "base_commit": "a" * 64,
        "head_commit": "b" * 64,
        "object_format": "sha256",
    }
    output = render(document, max_markdown_bytes=2048)
    assert output.byte_count <= 2048 and output.total_changed_paths == maximum
    assert output.comparison_complete and output.omitted_changes == maximum


def test_input_unicode_byte_limit_is_checked_before_parsing(document):
    encoded = json.dumps(document) + " " + "日本語" * 1000
    with patch("helm_valuetrace.pr_reporting.schema.json.loads", side_effect=AssertionError):
        assert_safe_error(encoded, limits=MarkdownLimits(max_input_bytes=8192))


def test_arbitrary_objects_and_subclasses_are_not_called(safe_result):
    class Untrusted:
        def __str__(self):
            raise AssertionError("untrusted str must never run")

        def __repr__(self):
            raise AssertionError("untrusted repr must never run")

    class CustomString(str):
        def __len__(self):
            raise AssertionError("untrusted len must never run")

    assert_safe_error(Untrusted())
    assert_safe_error(CustomString(CANARY))
    assert_safe_error(safe_result, limits=Untrusted())


def test_zero_changes_with_violations_is_not_presented_as_clean(document):
    document["changes"] = []
    document["validation"]["head"].update(schema_errors=1, failed=True, status="violations")
    output = render(normalized(document))
    assert output.total_changed_paths == 0 and output.analysis_outcome is AnalysisOutcome.VIOLATIONS
    assert (
        "Clean comparison" not in output.markdown
        and "Validation or policy violations" in output.markdown
    )


def test_duplicate_unredacted_paths_and_impossible_summary_dimensions_are_rejected(document):
    duplicated = copy.deepcopy(document)
    duplicated["changes"].append(copy.deepcopy(duplicated["changes"][0]))
    assert_safe_error(json.dumps(normalized(duplicated)))
    document["changes"] = []
    document["summary"].update(
        changed_paths=1, categories={category.value: 0 for category in DiffChange}
    )
    document["summary"]["categories"].update(ADDED=1, REMOVED=1)
    document["truncation"].update(truncated=True, omitted_changes=1, change_limit=True)
    assert_safe_error(json.dumps(document))


def test_json_mapping_key_order_does_not_change_markdown(document):
    change = document["changes"][0]
    for side in ("before", "after"):
        change[side].update(value_type="object", value={"z": [1, 2], "a": "visible"})
    first = render(document)
    for side in ("before", "after"):
        change[side]["value"] = dict(reversed(list(change[side]["value"].items())))
    second = render(dict(reversed(list(document.items()))))
    assert first == second


@pytest.mark.parametrize("length", [32, 64, 256])
def test_individual_escaped_fields_respect_byte_limits(length):
    from helm_valuetrace.pr_reporting.markdown import _Fields

    for value in ("", " ", " leading trailing ", "@" * 1000, "日本語" * 1000, "x" * 1000):
        fields = _Fields(length)
        rendered = fields.text(value)
        assert len(rendered.encode("utf-8")) <= length
        assert rendered.count("`") == 2 and "@" not in rendered


def test_structurally_wide_json_is_rejected_before_parsing():
    payload = "[" + ",".join("[]" for _ in range(60_000)) + "]"
    with patch("helm_valuetrace.pr_reporting.schema.json.loads", side_effect=AssertionError):
        assert_safe_error(payload)


def test_rejected_payload_is_not_retained_by_renderer_exception_frame():
    error = assert_safe_error('{"private": "' + CANARY)
    traceback = error.__traceback__
    found = False
    while traceback:
        if traceback.tb_frame.f_code.co_name == "render_pr_report":
            found = True
            assert CANARY not in repr(traceback.tb_frame.f_locals)
        traceback = traceback.tb_next
    assert found


def _change_cells(markdown):
    rows = [line for line in markdown.splitlines() if line.startswith("| `")]
    assert rows
    return rows


@pytest.mark.parametrize(
    "value",
    [
        ["SYNTHETIC_FIXTURE_ONLY", "https://example.invalid/a_b?x=[1]"],
        "C:\\temp\\new_file",
        "café 日本語 \u202e\u200b",
        "`|<>@ \n\t\x00 ```js",
        {"key_name": [1, 2.5, True, None]},
    ],
)
def test_values_render_as_readable_json_that_decodes_to_the_value(document, value):
    change = document["changes"][0]
    kind = {list: "array", dict: "object", str: "string"}[type(value)]
    change["after"].update(value=value, value_type=kind, composite=kind != "string")
    change["changes"].append("TYPE_CHANGED")
    output = render(normalized(document))
    assert_safe_markup(output.markdown)
    cells = _change_cells(output.markdown)[0].split(" | ")
    span = cells[3]
    assert span.startswith("`") and span.endswith("`") and span.count("`") == 2
    # The displayed text is JSON for exactly this value; punctuation is literal.
    assert json.loads(span[1:-1]) == value
    if isinstance(value, list):
        assert span.startswith('`["SYNTHETIC_FIXTURE_ONLY",')
    if value == "C:\\temp\\new_file":
        assert span == '`"C:\\\\temp\\\\new_file"`'


def test_deterministic_adversarial_values_decode_exactly(document):
    randomizer = random.Random(20261211)
    alphabet = 'abc019`<>@|[]!#*_~\\"\r\n\t\x00 ' + "\u202e\u200b日本語"
    for _ in range(64):
        value = "".join(randomizer.choice(alphabet) for _ in range(randomizer.randrange(1, 60)))
        case = copy.deepcopy(document)
        case["changes"][0]["after"].update(value=value, value_type="string")
        case["changes"][0]["changes"].append("TYPE_CHANGED")
        output = render(normalized(case))
        assert_safe_markup(output.markdown)
        span = _change_cells(output.markdown)[0].split(" | ")[3]
        assert json.loads(span[1:-1]) == value


@pytest.mark.parametrize(
    "payload",
    [
        "**bold** _em_ ~~del~~ [link](https://attacker.invalid) ![i](https://attacker.invalid/x)",
        "<script>alert(1)</script><img src=x onerror=alert(1)>",
        "@everyone #1 :warning: https://attacker.invalid",
        "` | injected | cell |\n| row |",
        "&lt;b&gt; &#64;user \\` \\|",
    ],
)
@pytest.mark.parametrize("field", ["path", "value", "winning_source"])
def test_commonmark_table_parser_sees_only_code_spans_in_data_cells(document, payload, field):
    markdown_it = pytest.importorskip("markdown_it")
    change = document["changes"][0]
    if field == "path":
        change["path"] = [payload]
        change["key"] = path_text((payload,))
    elif field == "value":
        change["after"].update(value=payload, value_type="string")
        change["changes"].append("TYPE_CHANGED")
    else:
        change["after"]["winning_source"]["source"] = "snapshot/" + payload
    output = render(normalized(document))
    assert_safe_markup(output.markdown)
    html = markdown_it.MarkdownIt("commonmark").enable(["table", "strikethrough"])
    rendered = html.render(output.markdown)
    for tag in ("<a ", "<img", "<script", "<em>", "<del>", "<s>"):
        assert tag not in rendered
    body = rendered.split("<tbody>")[-1].split("</tbody>")[0]
    for row in body.split("<tr>")[1:]:
        cells = row.split("<td>")[1:]
        assert len(cells) == 7
        for cell in cells:
            content = cell.split("</td>")[0]
            stripped = content
            while "<code>" in stripped:
                start = stripped.index("<code>")
                stripped = stripped[:start] + stripped[stripped.index("</code>", start) + 7 :]
            # Outside code spans only the renderer's fixed text remains.
            assert "<" not in stripped and "&lt;" not in stripped and "@" not in stripped


def test_known_diagnostic_codes_get_a_fixed_reason_and_unknown_ones_stay_withheld():
    known = render_pr_report(failure_report(AnalysisOutcome.INVALID_INPUT, "MISSING_GIT_REVISION"))
    assert "**Reason:** `MISSING_GIT_REVISION`: a requested commit" in known.markdown
    assert "shallow or single-branch clone" in known.markdown
    assert_safe_markup(known.markdown)
    worker = render_pr_report(
        failure_report(AnalysisOutcome.INTERNAL_ERROR, "GIT_ANALYSIS_WORKER_FAILED")
    )
    assert "`GIT_ANALYSIS_WORKER_FAILED`: the analysis worker could not run" in worker.markdown
    hostile = "MISSING_GIT_REVISION " + CANARY + " `@owner` <b>"
    withheld = render_pr_report(failure_report(AnalysisOutcome.INVALID_INPUT, hostile))
    assert CANARY not in withheld.markdown and "Reason" not in withheld.markdown
    assert "Unrecognized diagnostics withheld: 1." in withheld.markdown
    assert_safe_markup(withheld.markdown)


def test_every_code_the_analysis_can_report_is_recognized():
    import ast
    from pathlib import Path

    from helm_valuetrace.pr_reporting.markdown import _DIAGNOSTIC_CODES

    src = Path(__file__).resolve().parents[1] / "src/helm_valuetrace"
    files = [*(src / "git_analysis").glob("*.py"), *(src / "snapshot_analysis").glob("*.py")]
    files.append(src / "_analysis_budget.py")
    calls = {"GitAnalysisError": 0, "limit": 0, "fail": 0, "failure_report": 1, "failure": 1}
    found = set()

    def constants(node):
        for sub in ast.walk(node):
            if isinstance(sub, ast.Constant) and type(sub.value) is str and sub.value.isupper():
                found.add(sub.value)

    for path in files:
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call):
                func = node.func
                name = getattr(func, "id", None) or getattr(func, "attr", "")
                if name in calls and len(node.args) > calls[name]:
                    constants(node.args[calls[name]])
            elif isinstance(node, ast.Return) and isinstance(node.value, ast.Tuple):
                elements = node.value.elts
                if len(elements) == 2 and getattr(elements[0], "value", 0) is None:
                    constants(elements[1])
            elif isinstance(node, ast.Assign) and any(
                getattr(target, "id", "") in ("code", "failure") for target in node.targets
            ):
                constants(node.value)
    assert len(found) > 60
    assert found <= _DIAGNOSTIC_CODES, sorted(found - _DIAGNOSTIC_CODES)
