from __future__ import annotations

import pytest

from valuetrace_tui.core import engine_api as eng
from valuetrace_tui.core.analysis import (
    MISSING,
    AnalysisError,
    strict_equal,
    validate_chart,
    value_kind,
)
from valuetrace_tui.core.config import AnalysisRequest
from valuetrace_tui.core.trace import build_ladder


def test_engine_is_compatible():
    status = eng.check_engine()
    assert status.ok, status.message
    assert status.version.startswith("0.3.0")


class TestChartValidation:
    def test_valid_chart(self, demo):
        info = validate_chart(demo / "chart")
        assert (info.name, info.version, info.app_version) == ("demo-app", "1.4.0", "2.1.0")

    def test_missing_path(self, tmp_path):
        with pytest.raises(AnalysisError, match="does not exist"):
            validate_chart(tmp_path / "nope")

    def test_file_is_not_a_chart(self, demo):
        with pytest.raises(AnalysisError, match="Not a directory"):
            validate_chart(demo / "staging.yaml")

    def test_directory_without_chart_yaml(self, tmp_path):
        with pytest.raises(AnalysisError, match="not a Helm chart") as exc:
            validate_chart(tmp_path)
        assert exc.value.kind == "chart"

    def test_malformed_chart_yaml(self, tmp_path):
        (tmp_path / "Chart.yaml").write_text("name: x\n")  # apiVersion missing
        with pytest.raises(AnalysisError, match="Malformed Chart.yaml"):
            validate_chart(tmp_path)

    def test_unparseable_chart_yaml(self, tmp_path):
        (tmp_path / "Chart.yaml").write_text("name: [unclosed\n")
        with pytest.raises(AnalysisError, match="Malformed Chart.yaml"):
            validate_chart(tmp_path)


class TestOrderingAndPrecedence:
    def test_layers_are_in_precedence_order(self, analyze, request_factory):
        a = analyze(request_factory(sets=[("set", "image.tag=v9"), ("set-string", "x=1")]))
        kinds = [layer.kind for layer in a.layers]
        assert kinds == ["subchart-default", "default", "values-file", "values-file", "set", "set"]
        assert [la.display for la in a.layers[2:4]] == [
            "examples/demo/staging.yaml",
            "examples/demo/production.yaml",
        ]

    def test_later_file_wins(self, analyze, request_factory):
        a = analyze(request_factory(files=("staging.yaml", "production.yaml")))
        assert a.raw_at(("image", "tag")) == "2.4.1"
        a2 = analyze(request_factory(files=("production.yaml", "staging.yaml")))
        assert a2.raw_at(("image", "tag")) == "2.3.0"

    def test_order_changes_result_and_winner(self, analyze, request_factory):
        fwd = analyze(request_factory(files=("staging.yaml", "production.yaml")))
        rev = analyze(request_factory(files=("production.yaml", "staging.yaml")))
        assert fwd.final_location(("replicaCount",)).endswith("production.yaml:1")
        assert rev.final_location(("replicaCount",)).endswith("staging.yaml:1")

    def test_set_beats_files_and_flag_groups_follow_engine_order(self, analyze, request_factory):
        a = analyze(
            request_factory(
                sets=[("set-string", "image.tag=from-string"), ("set", "image.tag=from-set")]
            )
        )
        # Helm applies --set before --set-string, so --set-string wins.
        assert a.raw_at(("image", "tag")) == "from-string"
        assert [la.source_type for la in a.layers if la.kind == "set"] == ["set", "set-string"]

    def test_same_file_twice_gets_distinct_layers(self, analyze, request_factory):
        a = analyze(request_factory(files=("staging.yaml", "production.yaml", "staging.yaml")))
        labels = [la.label for la in a.layers if la.kind == "values-file"]
        assert len(set(labels)) == 3
        assert a.raw_at(("image", "tag")) == "2.3.0"  # staging re-asserted last
        ladder = build_ladder(a.trace(("image", "tag")), a.layers)
        winners = [r for r in ladder.rows if r.wins]
        assert len(winners) == 1 and winners[0].layer_index == 4

    def test_no_files_is_chart_defaults(self, analyze, request_factory):
        a = analyze(request_factory(files=()))
        assert a.raw_at(("image", "tag")) == "2.1.0"
        assert a.final_location(("image", "tag")).endswith("values.yaml:4")


class TestProvenanceAccuracy:
    def test_ladder_matches_engine_history(self, analyze, request_factory):
        a = analyze(request_factory(sets=[("set", "image.tag=v9")]))
        doc = a.trace(("image", "tag"))
        ladder = build_ladder(doc, a.layers)
        got = [
            (r.layer_display, r.event.value if r.event else None, r.event.line if r.event else None)
            for r in ladder.rows
        ]
        assert got == [
            ("subchart cache defaults", None, None),
            ("chart defaults (values.yaml)", "2.1.0", 4),
            ("examples/demo/staging.yaml", "2.3.0", 3),
            ("examples/demo/production.yaml", "2.4.1", 3),
            ("--set[1]", "v9", None),
        ]
        assert [r.wins for r in ladder.rows] == [False, False, False, False, True]
        assert doc.final_source == "--set[1]"
        assert doc.replaced_value.value == "2.4.1"
        assert not ladder.unmatched

    def test_layer_that_did_not_assign_is_not_set(self, analyze, request_factory):
        a = analyze(request_factory())
        ladder = build_ladder(a.trace(("service", "type")), a.layers)
        by_name = {r.layer_display: r.event for r in ladder.rows}
        assert by_name["examples/demo/staging.yaml"] is None  # staging never touches service.type
        assert by_name["examples/demo/production.yaml"].value == "LoadBalancer"

    def test_unset_key_reports_no_assignment(self, analyze, request_factory):
        a = analyze(request_factory())
        doc = a.trace(("does", "not", "exist"))
        assert not doc.present and doc.events == ()
        assert build_ladder(doc, a.layers).unmatched == []

    def test_container_trace_does_not_invent_a_single_origin(self, analyze, request_factory):
        a = analyze(request_factory())
        doc = a.trace(("resources",))
        assert doc.final_source in ("multiple sources", None) or "resources" in str(doc.events)

    def test_trace_is_cached_and_stable(self, analyze, request_factory):
        a = analyze(request_factory())
        assert a.trace(("image", "tag")) is a.trace(("image", "tag"))


class TestSetOptions:
    @pytest.mark.parametrize(
        ("kind", "raw", "path", "expected"),
        [
            ("set", "replicaCount=7", ("replicaCount",), 7),
            ("set", "ingress.enabled=false", ("ingress", "enabled"), False),
            ("set-string", "replicaCount=7", ("replicaCount",), "7"),
            ("set-json", 'resources={"limits":{"cpu":"1"}}', ("resources", "limits", "cpu"), "1"),
            ("set-literal", "image.tag=a,b", ("image", "tag"), "a,b"),
            ("set", "legacyMode=null", ("legacyMode",), MISSING),
        ],
    )
    def test_each_kind_matches_helm_semantics(
        self, analyze, request_factory, kind, raw, path, expected
    ):
        a = analyze(request_factory(files=(), sets=[(kind, raw)]))
        value = a.raw_at(path)
        assert (
            strict_equal(value, expected) if expected is not MISSING else value in (MISSING, None)
        )

    def test_set_file_reads_file_contents(self, analyze, request_factory, tmp_path):
        f = tmp_path / "motd.txt"
        f.write_text("hello")
        a = analyze(request_factory(files=(), sets=[("set-file", f"image.tag={f}")]))
        assert a.raw_at(("image", "tag")) == "hello"

    def test_invalid_set_json_is_a_clean_error(self, analyze, request_factory):
        with pytest.raises(AnalysisError) as exc:
            analyze(request_factory(sets=[("set-json", "a={bad")]))
        assert exc.value.kind == "input"


class TestInvalidInput:
    def test_missing_values_file(self, analyze, request_factory, tmp_path):
        req = AnalysisRequest(request_factory().chart, (tmp_path / "missing.yaml",))
        with pytest.raises(AnalysisError, match="not found"):
            analyze(req)

    def test_invalid_yaml_reports_line(self, analyze, request_factory, tmp_path):
        f = tmp_path / "bad.yaml"
        f.write_text("a: 1\nb: [oops\n")
        with pytest.raises(AnalysisError, match="Cannot parse YAML"):
            analyze(AnalysisRequest(request_factory().chart, (f,)))

    def test_non_mapping_values_file(self, analyze, request_factory, tmp_path):
        f = tmp_path / "list.yaml"
        f.write_text("- a\n- b\n")
        with pytest.raises(AnalysisError, match="must be a mapping"):
            analyze(AnalysisRequest(request_factory().chart, (f,)))

    def test_declared_but_missing_subchart_is_a_chart_error(self, analyze, tmp_path):
        (tmp_path / "Chart.yaml").write_text(
            "apiVersion: v2\nname: x\nversion: 1.0.0\ndependencies:\n  - name: gone\n    version: 1.0.0\n"
        )
        (tmp_path / "charts").mkdir()
        with pytest.raises(AnalysisError, match="missing in charts") as exc:
            analyze(AnalysisRequest(tmp_path))
        assert exc.value.kind == "chart"

    def test_chart_without_values_yaml(self, analyze, tmp_path):
        (tmp_path / "Chart.yaml").write_text("apiVersion: v2\nname: x\nversion: 1.0.0\n")
        a = analyze(AnalysisRequest(tmp_path))
        assert a.leaf_paths == []

    def test_empty_values_file_is_valid(self, analyze, request_factory, tmp_path):
        f = tmp_path / "empty.yaml"
        f.write_text("")
        a = analyze(AnalysisRequest(request_factory().chart, (f,)))
        assert a.raw_at(("image", "tag")) == "2.1.0"


class TestValueTypes:
    def test_type_names(self):
        assert [value_kind(v) for v in ("s", 1, 1.5, True, None, {}, [])] == [
            "string",
            "integer",
            "float",
            "boolean",
            "null",
            "object",
            "array",
        ]

    def test_bool_is_not_integer(self):
        assert value_kind(True) == "boolean"

    def test_strict_equal_distinguishes_types(self):
        assert not strict_equal(1, True)
        assert not strict_equal(1, 1.0)
        assert not strict_equal("1", 1)
        assert strict_equal({"a": [1, {"b": None}]}, {"a": [1, {"b": None}]})
        assert not strict_equal([1, 2], [1, 2, 3])

    def test_tree_exposes_all_yaml_types(self, analyze, request_factory):
        a = analyze(request_factory(files=()))
        kinds = {c.segment: c.kind for c in a.children(())}
        assert kinds["replicaCount"] == "integer"
        assert kinds["image"] == "object"
        assert kinds["env"] == "array"
        assert a.child_info((), "legacyMode").kind == "boolean"
        assert a.child_info(("featureFlags",), "beta").kind == "boolean"
        assert a.child_info(("image",), "tag").kind == "string"


class TestUnknownKeysUnderLiteralDottedKeys:
    """The schema filter for unknown keys must use the structured path.

    Display keys do not escape literal dots; re-parsing "literal.map.bad" walked the
    schema as literal -> map -> bad and dropped a real unknown-key warning.
    """

    @staticmethod
    def _chart(tmp_path, key):
        import json

        (tmp_path / "Chart.yaml").write_text("apiVersion: v2\nname: lit\nversion: 0.1.0\n")
        (tmp_path / "values.yaml").write_text(json.dumps({key: {"ok": 1}}))
        schema = {
            "type": "object",
            "properties": {key: {"type": "object", "additionalProperties": False}},
        }
        (tmp_path / "values.schema.json").write_text(json.dumps(schema))
        over = tmp_path / "over.yaml"
        over.write_text(json.dumps({key: {"bad": 2}}))
        return over

    @pytest.mark.parametrize("key", ["literal.map", "m"])
    def test_unknown_is_kept_for_literal_and_plain_keys(self, analyze, tmp_path, key):
        over = self._chart(tmp_path, key)
        a = analyze(AnalysisRequest(tmp_path, (over,)))
        assert [u.key for u in a.result.unknown] == [f"{key}.bad"]

    def test_wrapper_prefers_the_structured_path(self):
        # The root allows other keys, so only the structured path can be refused.
        schema = {
            "allOf": [
                {
                    "properties": {"literal.map": {"additionalProperties": False}},
                    "additionalProperties": True,
                }
            ]
        }
        assert eng.schema_permits_key(schema, "literal.map.bad", ("literal.map", "bad")) is False
        assert eng.schema_permits_key(schema, "literal.map.bad") is True


@pytest.mark.parametrize(("major", "ok"), [(4, True), (3, False), (None, False)])
def test_set_json_object_follows_the_helm_in_use(tmp_path, major, ok):
    # B2: Helm 4 merges --set-json '{...}'; Helm 3 refuses it.
    from valuetrace_tui.core.analysis import AnalysisError, run_analysis
    from valuetrace_tui.core.config import AnalysisRequest, SetOption
    from valuetrace_tui.core.helm import HelmInfo

    chart = tmp_path / "c"
    chart.mkdir()
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text("a:\n  b: 1\n  c: 3\n")
    request = AnalysisRequest(chart, (), (SetOption("set-json", '{"a":{"b":2}}'),))
    helm = HelmInfo(major, None, None)
    if ok:
        assert run_analysis(request, helm=helm).result.values == {"a": {"b": 2, "c": 3}}
    else:
        with pytest.raises(AnalysisError, match="works only with Helm 4"):
            run_analysis(request, helm=helm)


def test_chart_links_follow_the_engine_rule(tmp_path):
    # B12: values.yaml as a link inside the chart is read; one leaving it is named.
    from valuetrace_tui.core.analysis import AnalysisError, run_analysis
    from valuetrace_tui.core.config import AnalysisRequest

    chart = tmp_path / "c"
    (chart / "shared").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (chart / "shared" / "base.yaml").write_text("a: 1\n")
    (chart / "values.yaml").symlink_to("shared/base.yaml")
    assert run_analysis(AnalysisRequest(chart)).result.values == {"a": 1}
    (tmp_path / "outside.yaml").write_text("a: 2\n")
    (chart / "values.yaml").unlink()
    (chart / "values.yaml").symlink_to("../outside.yaml")
    with pytest.raises(AnalysisError, match="values.yaml points outside the chart folder"):
        run_analysis(AnalysisRequest(chart))
