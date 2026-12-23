from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from helm_valuetrace.core import (  # noqa: E402
    assignment_causality,
    parse_set_arguments,
    trace_values,
)


class TraceValuesTests(unittest.TestCase):
    def test_last_override_wins_and_history_is_preserved(self) -> None:
        result = trace_values(
            default_values={"replicaCount": 1, "image": {"tag": "old"}},
            default_source="values.yaml",
            default_lines={("replicaCount",): 1, ("image", "tag"): 3},
            overrides=[
                (
                    {"replicaCount": 2, "image": {"tag": "dev"}},
                    "values-dev.yaml",
                    {("replicaCount",): 1, ("image", "tag"): 3},
                ),
                (
                    {"replicaCount": 5},
                    "values-prod.yaml",
                    {("replicaCount",): 1},
                ),
            ],
        )

        self.assertEqual(result.values["replicaCount"], 5)
        history = result.history[("replicaCount",)]
        self.assertEqual([assignment.value for assignment in history], [1, 2, 5])
        self.assertEqual(history[-1].location, "values-prod.yaml:1")

    def test_typo_is_reported_with_suggestion(self) -> None:
        result = trace_values(
            default_values={"image": {"repository": "nginx"}},
            default_source="values.yaml",
            default_lines={("image", "repository"): 2},
            overrides=[
                (
                    {"image": {"repostory": "custom"}},
                    "values-prod.yaml",
                    {("image", "repostory"): 2},
                )
            ],
        )

        self.assertEqual(len(result.unknown), 1)
        self.assertEqual(result.unknown[0].key, "image.repostory")
        self.assertEqual(result.unknown[0].suggestion, "image.repository")

    def test_empty_default_mapping_accepts_arbitrary_children(self) -> None:
        result = trace_values(
            default_values={"podAnnotations": {}},
            default_source="values.yaml",
            default_lines={("podAnnotations",): 1},
            overrides=[
                (
                    {"podAnnotations": {"team": "platform"}},
                    "values-prod.yaml",
                    {("podAnnotations", "team"): 2},
                )
            ],
        )

        self.assertEqual(result.unknown, [])
        self.assertEqual(result.values["podAnnotations"]["team"], "platform")

    def test_empty_override_mapping_does_not_clear_default_children(self) -> None:
        result = trace_values(
            default_values={"resources": {"limits": {"cpu": "500m"}}},
            default_source="values.yaml",
            default_lines={("resources", "limits", "cpu"): 3},
            overrides=[
                (
                    {"resources": {"limits": {}}},
                    "values-production.yaml",
                    {("resources", "limits"): 2},
                )
            ],
        )

        self.assertEqual(result.values["resources"]["limits"]["cpu"], "500m")
        self.assertEqual(
            result.history[("resources", "limits", "cpu")][-1].source,
            "values.yaml",
        )

    def test_set_arguments_support_multiple_values(self) -> None:
        parsed = parse_set_arguments(["image.tag=v2,replicaCount=4", "feature.enabled=true"])

        self.assertEqual(parsed[0][0], ("image", "tag"))
        self.assertEqual(parsed[0][1], "v2")
        self.assertEqual(parsed[1][1], 4)
        self.assertIs(parsed[2][1], True)

    def test_set_scalar_types_match_helm_strvals(self) -> None:
        parsed = parse_set_arguments(
            [
                "word=yes,leadingZero=0123,floatValue=1.0,empty=",
                "enabled=TRUE,disabled=false,removed=null,zero=0",
                "positive=42,negative=-7,overflow=9223372036854775808",
            ]
        )
        values = {path[0]: value for path, value, _ in parsed}

        self.assertEqual(values["word"], "yes")
        self.assertEqual(values["leadingZero"], "0123")
        self.assertEqual(values["floatValue"], "1.0")
        self.assertEqual(values["empty"], "")
        self.assertIs(values["enabled"], True)
        self.assertIs(values["disabled"], False)
        self.assertIsNone(values["removed"])
        self.assertEqual(values["zero"], 0)
        self.assertEqual(values["positive"], 42)
        self.assertEqual(values["negative"], -7)
        self.assertEqual(values["overflow"], "9223372036854775808")

    def test_null_removes_existing_defaults_but_preserves_user_only_nulls(self) -> None:
        result = trace_values(
            default_values={
                "nullable": "original",
                "nested": {"removed": "original", "kept": "default"},
            },
            default_source="values.yaml",
            default_lines={
                ("nullable",): 1,
                ("nested", "removed"): 3,
                ("nested", "kept"): 4,
            },
            overrides=[
                (
                    {
                        "nullable": None,
                        "nested": {"removed": None, "userOnlyNull": None},
                    },
                    "override.yaml",
                    {
                        ("nullable",): 1,
                        ("nested", "removed"): 3,
                        ("nested", "userOnlyNull"): 4,
                    },
                )
            ],
        )

        self.assertNotIn("nullable", result.values)
        self.assertNotIn("removed", result.values["nested"])
        self.assertEqual(result.values["nested"]["kept"], "default")
        self.assertIsNone(result.values["nested"]["userOnlyNull"])
        self.assertEqual(
            [assignment.value for assignment in result.history[("nullable",)]],
            ["original", None],
        )

    def test_defaults_are_recoalesced_after_user_value_type_changes(self) -> None:
        result = trace_values(
            default_values={"service": {"port": 80, "type": "ClusterIP"}},
            default_source="values.yaml",
            default_lines={("service", "port"): 2, ("service", "type"): 3},
            overrides=[
                (
                    {"service": "disabled"},
                    "first.yaml",
                    {("service",): 1},
                ),
                (
                    {"service": {"port": 8080}},
                    "second.yaml",
                    {("service", "port"): 2},
                ),
            ],
        )

        self.assertEqual(
            result.values["service"],
            {"port": 8080, "type": "ClusterIP"},
        )
        self.assertEqual(result.unknown, [])

    def test_chart_default_null_handling_tracks_helm_major_version(self) -> None:
        common = {
            "default_values": {"defaultNull": None, "present": "value"},
            "default_source": "values.yaml",
            "default_lines": {("defaultNull",): 1, ("present",): 2},
            "overrides": [],
        }

        helm3 = trace_values(**common, helm_major_version=3)
        helm4 = trace_values(**common, helm_major_version=4)

        self.assertIn("defaultNull", helm3.values)
        self.assertIsNone(helm3.values["defaultNull"])
        self.assertNotIn("defaultNull", helm4.values)
        self.assertEqual(helm4.values["present"], "value")

    def test_reference_values_are_not_merged_and_missing_keys_are_reported(self) -> None:
        result = trace_values(
            default_values={},
            default_source="chart/values.yaml",
            default_lines={},
            overrides=[
                (
                    {"image": {"tag": "staging"}, "autoscaling": {"enabled": True}},
                    "values-staging.yaml",
                    {("image", "tag"): 2, ("autoscaling", "enabled"): 5},
                )
            ],
            reference_values={"image": {"repository": "nginx", "tag": "stable"}},
            reference_source="values-production.yaml",
        )

        self.assertNotIn("repository", result.values["image"])
        self.assertEqual([item.key for item in result.unknown], ["autoscaling.enabled"])
        self.assertEqual([item.key for item in result.missing], ["image.repository"])
        self.assertEqual(result.missing[0].reference, "values-production.yaml")

    def test_set_json_container_flattens_into_leaf_keys_and_overrides_provenance(self) -> None:
        from helm_valuetrace.core import final_assignment
        from helm_valuetrace.parsers.set_parser import parse_all_set_arguments

        result = trace_values(
            default_values={"image": {"repository": "nginx", "tag": "1.0"}},
            default_source="values.yaml",
            default_lines={("image", "repository"): 1, ("image", "tag"): 2},
            overrides=[],
            extra_set_entries=parse_all_set_arguments(set_json_args=['image={"tag": "3.0"}']),
        )

        self.assertEqual(result.values["image"]["tag"], "3.0")
        self.assertEqual(result.values["image"]["repository"], "nginx")

        tag_history = result.history[("image", "tag")]
        self.assertEqual(len(tag_history), 2)
        self.assertEqual(tag_history[0].source, "values.yaml")
        self.assertEqual(tag_history[1].source, "--set-json[1]")
        self.assertEqual(tag_history[1].value, "3.0")

        winner = final_assignment(("image", "tag"), result.history)
        self.assertIsNotNone(winner)
        self.assertEqual(winner.source, "--set-json[1]")
        self.assertEqual(winner.value, "3.0")

    def test_final_assignment_child_precedence_on_container(self) -> None:
        from helm_valuetrace.core import final_assignment
        from helm_valuetrace.parsers.set_parser import parse_all_set_arguments

        result = trace_values(
            default_values={"image": {"repository": "nginx", "tag": "1.0"}},
            default_source="values.yaml",
            default_lines={("image", "repository"): 1, ("image", "tag"): 2},
            overrides=[],
            extra_set_entries=parse_all_set_arguments(set_args=["image.tag=2.0"]),
        )

        container_winner = final_assignment(("image",), result.history)
        self.assertIsNotNone(container_winner)
        self.assertEqual(container_winner.source, "--set[1]")

    def test_scalar_replacement_identifies_the_superseding_assignment(self) -> None:
        result = trace_values(
            default_values={"foo": "one"},
            default_source="values.yaml",
            default_lines={("foo",): 1},
            overrides=[({"foo": "two"}, "override.yaml", {("foo",): 1})],
        )

        old, final = result.history[("foo",)]
        causal = assignment_causality(result.history, old)
        self.assertEqual(result.values["foo"], "two")
        self.assertEqual(causal["id"], 0)
        self.assertEqual(causal["superseded_by"]["id"], 1)
        self.assertEqual(causal["superseded_by"]["source"], "override.yaml:1")
        self.assertEqual(causal["superseded_reason"], "replaced")
        self.assertEqual(assignment_causality(result.history, final), {"id": 1})

    def test_multiple_replacements_form_a_causal_chain(self) -> None:
        result = trace_values(
            default_values={"foo": "one"},
            default_source="values.yaml",
            default_lines={("foo",): 1},
            overrides=[
                ({"foo": "two"}, "first.yaml", {("foo",): 1}),
                ({"foo": "three"}, "second.yaml", {("foo",): 1}),
            ],
        )

        first, second, third = result.history[("foo",)]
        self.assertEqual(assignment_causality(result.history, first)["superseded_by"]["id"], 1)
        self.assertEqual(assignment_causality(result.history, second)["superseded_by"]["id"], 2)
        self.assertEqual(assignment_causality(result.history, third), {"id": 2})

    def test_cli_setters_replacement_preserves_source_metadata(self) -> None:
        from helm_valuetrace.parsers.set_parser import parse_all_set_arguments

        with tempfile.TemporaryDirectory() as directory:
            payload = Path(directory) / "payload.txt"
            payload.write_text("from-file")
            cases = [
                ({"set_args": ["image.tag=v2"]}, "--set[1]", "set", "v2"),
                ({"set_string_args": ["image.tag=v2"]}, "--set-string[1]", "set-string", "v2"),
                ({"set_json_args": ['image.tag="v2"']}, "--set-json[1]", "set-json", "v2"),
                (
                    {"set_file_args": [f"image.tag={payload}"]},
                    "--set-file[1]",
                    "set-file",
                    "from-file",
                ),
                (
                    {"set_literal_args": ["image.tag=v2"]},
                    "--set-literal[1]",
                    "set-literal",
                    "v2",
                ),
            ]
            for arguments, source, source_type, value in cases:
                result = trace_values(
                    default_values={"image": {"tag": "latest"}},
                    default_source="values.yaml",
                    default_lines={("image", "tag"): 2},
                    overrides=[],
                    extra_set_entries=parse_all_set_arguments(**arguments),
                )

                old, final = result.history[("image", "tag")]
                causal = assignment_causality(result.history, old)
                self.assertEqual(causal["superseded_by"]["source"], source)
                self.assertEqual(causal["superseded_by"]["source_type"], source_type)
                self.assertEqual(final.value, value)

    def test_raw_set_replacement_preserves_source_metadata(self) -> None:
        result = trace_values(
            default_values={"image": {"tag": "latest"}},
            default_source="values.yaml",
            default_lines={("image", "tag"): 2},
            overrides=[],
            set_arguments=["image.tag=v2"],
        )

        old, final = result.history[("image", "tag")]
        causal = assignment_causality(result.history, old)
        self.assertEqual(causal["superseded_by"]["source"], "--set[1]")
        self.assertEqual(causal["superseded_by"]["source_type"], "set")
        self.assertEqual(final.value, "v2")

    def test_parent_scalar_replacement_supersedes_default_descendants(self) -> None:
        result = trace_values(
            default_values={"service": {"annotations": {"team": "platform"}, "port": 80}},
            default_source="values.yaml",
            default_lines={("service", "annotations", "team"): 3, ("service", "port"): 4},
            overrides=[({"service": "disabled"}, "override.yaml", {("service",): 1})],
        )

        replacement = result.history[("service",)][0]
        for path in (("service", "annotations", "team"), ("service", "port")):
            causal = assignment_causality(result.history, result.history[path][0])
            self.assertEqual(causal["superseded_by"]["id"], 2)
            self.assertEqual(causal["superseded_by"]["key"], "service")
            self.assertEqual(causal["superseded_reason"], "replaced_by_parent")
        self.assertEqual(replacement.value, "disabled")
        self.assertEqual(result.values["service"], "disabled")

    def test_merged_maps_do_not_create_false_causal_replacement(self) -> None:
        result = trace_values(
            default_values={"service": {"port": 80}},
            default_source="values.yaml",
            default_lines={("service", "port"): 2},
            overrides=[
                (
                    {"service": {"annotations": {"team": "platform"}}},
                    "override.yaml",
                    {("service", "annotations", "team"): 3},
                )
            ],
        )

        self.assertEqual(result.values["service"]["port"], 80)
        self.assertEqual(
            assignment_causality(result.history, result.history[("service", "port")][0]), {"id": 0}
        )

    def test_set_json_mapping_supersedes_only_written_descendants(self) -> None:
        from helm_valuetrace.parsers.set_parser import parse_all_set_arguments

        result = trace_values(
            default_values={"image": {"repository": "nginx", "tag": "1.0"}},
            default_source="values.yaml",
            default_lines={("image", "repository"): 2, ("image", "tag"): 3},
            overrides=[],
            extra_set_entries=parse_all_set_arguments(set_json_args=['image={"tag":"2.0"}']),
        )

        repository = result.history[("image", "repository")][0]
        tag_default, tag_json = result.history[("image", "tag")]
        self.assertEqual(result.values["image"], {"repository": "nginx", "tag": "2.0"})
        self.assertEqual(assignment_causality(result.history, repository), {"id": 0})
        self.assertEqual(
            assignment_causality(result.history, tag_default)["superseded_by"]["id"], 2
        )
        self.assertEqual(tag_json.value, "2.0")

    def test_null_replacement_records_a_null_causal_event(self) -> None:
        result = trace_values(
            default_values={"foo": "one"},
            default_source="values.yaml",
            default_lines={("foo",): 1},
            overrides=[({"foo": None}, "override.yaml", {("foo",): 1})],
        )

        old, null_assignment = result.history[("foo",)]
        causal = assignment_causality(result.history, old)
        self.assertNotIn("foo", result.values)
        self.assertEqual(causal["superseded_by"]["source"], "override.yaml:1")
        self.assertEqual(causal["superseded_reason"], "removed_by_null")
        self.assertIsNone(null_assignment.value)

    def test_list_and_indexed_override_have_distinct_causal_paths(self) -> None:
        list_result = trace_values(
            default_values={"items": ["one", "two"]},
            default_source="values.yaml",
            default_lines={("items",): 1},
            overrides=[({"items": ["three"]}, "override.yaml", {("items",): 1})],
        )
        old_list, replacement_list = list_result.history[("items",)]
        self.assertEqual(
            assignment_causality(list_result.history, old_list)["superseded_by"]["id"], 1
        )
        self.assertEqual(replacement_list.value, ["three"])

        indexed_result = trace_values(
            default_values={"items": ["one"]},
            default_source="values.yaml",
            default_lines={("items",): 1},
            overrides=[],
            set_arguments=["items[0]=three"],
        )
        old_list = indexed_result.history[("items",)][0]
        indexed = indexed_result.history[("items", 0)][0]
        causal = assignment_causality(indexed_result.history, old_list)
        self.assertEqual(causal["superseded_by"]["path"], ["items", 0])
        self.assertEqual(causal["superseded_reason"], "replaced_by_descendant")
        self.assertEqual(indexed.value, "three")


if __name__ == "__main__":
    unittest.main()


def test_values_file_columns_reach_the_history(tmp_path):
    # B17: columns of -f files were loaded and dropped, so "column" was always null.
    import contextlib
    import io
    import json

    from helm_valuetrace.cli import main

    chart = tmp_path / "c"
    chart.mkdir()
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text("a: 1\n")
    (tmp_path / "o.yaml").write_text("a:   2\n")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert main([str(chart), "-f", str(tmp_path / "o.yaml"), "-o", "json"]) == 0
    row = json.loads(out.getvalue())["values"][0]
    assert row["contributors"][0]["column"] == 6
    assert [a["column"] for a in row["assignments"]] == [4, 6]


def test_three_part_override_tuples_still_work():
    result = trace_values({"a": 1}, "values.yaml", {("a",): 1}, [({"a": 2}, "o.yaml", {("a",): 1})])
    assert result.values == {"a": 2}
    assert result.history[("a",)][-1].column is None
