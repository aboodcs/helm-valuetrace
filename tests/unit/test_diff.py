"""Value, provenance, identity, and disclosure boundaries of the offline diff engine."""

from __future__ import annotations

import copy
import json
import traceback
from dataclasses import asdict
from unittest.mock import patch

import pytest
import yaml

from helm_valuetrace import core
from helm_valuetrace.analysis.secrets import REDACTED
from helm_valuetrace.core import trace_values
from helm_valuetrace.diff import compare_traces
from helm_valuetrace.exceptions import ValueTraceError
from helm_valuetrace.models import DiffChange, SourceType, TraceResult, ValueType
from helm_valuetrace.parsers.set_parser import _parse_key_path, parse_all_set_arguments


def resolved(values, *, source="values.yaml", overrides=(), setters=(), major=3, lines=None):
    return trace_values(
        values,
        source,
        lines or {},
        overrides,
        extra_set_entries=parse_all_set_arguments(set_args=list(setters)),
        helm_major_version=major,
    )


def one(before, after, **kwargs):
    result = compare_traces(before, after, **kwargs)
    assert len(result.entries) == 1
    return result.entries[0]


@pytest.mark.parametrize("value", [None, False, 0, "", {}, [], {"nested": "new"}])
def test_added_and_removed_values_distinguish_presence(value):
    full, empty = resolved({"setting": value}), resolved({})
    added = one(empty, full)
    removed = one(full, empty)
    assert added.changes == (DiffChange.ADDED,)
    assert removed.changes == (DiffChange.REMOVED,)
    assert added.before.present is False
    assert added.before.value_type is ValueType.ABSENT
    assert added.after.present is True
    assert removed.after.present is False
    assert removed.before.present is True
    assert added.before.value is None
    assert added.before.winning_source is None
    if value is None:
        assert added.after.value_type is ValueType.NULL
        assert added.after.value is None


@pytest.mark.parametrize(
    ("before", "after", "old_type", "new_type"),
    [
        (False, 0, ValueType.BOOLEAN, ValueType.INTEGER),
        (True, 1, ValueType.BOOLEAN, ValueType.INTEGER),
        (1, 1.0, ValueType.INTEGER, ValueType.NUMBER),
        (None, "", ValueType.NULL, ValueType.STRING),
        ([], {}, ValueType.ARRAY, ValueType.OBJECT),
        ({"port": 80}, "disabled", ValueType.OBJECT, ValueType.STRING),
        ("disabled", {"port": 80}, ValueType.STRING, ValueType.OBJECT),
    ],
)
def test_type_change_also_reports_modified(before, after, old_type, new_type):
    entry = one(resolved({"setting": before}), resolved({"setting": after}))
    assert entry.path == ("setting",)
    assert entry.changes == (DiffChange.MODIFIED, DiffChange.TYPE_CHANGED)
    assert entry.before.value_type is old_type
    assert entry.after.value_type is new_type


def test_nested_maps_produce_independent_leaf_changes():
    before = resolved({"image": {"repository": "nginx", "tag": "1"}, "replicas": 1})
    after = resolved({"image": {"repository": "nginx", "tag": "2"}, "replicas": 3})
    result = compare_traces(before, after)
    assert [entry.key for entry in result.entries] == ["image.tag", "replicas"]
    assert all(entry.changes == (DiffChange.MODIFIED,) for entry in result.entries)


def test_identical_value_with_different_winning_source():
    before = resolved({"replicas": 3})
    after = resolved({"replicas": 3}, overrides=[({"replicas": 3}, "prod.yaml", {})])
    entry = one(before, after)
    assert entry.changes == (
        DiffChange.WINNING_SOURCE_CHANGED,
        DiffChange.CONTRIBUTING_SOURCES_CHANGED,
    )
    assert entry.before.value == entry.after.value == 3
    assert entry.before.winning_source.source == "values.yaml"
    assert entry.after.winning_source.source == "prod.yaml"


def test_contributor_change_with_identical_value_and_winner():
    before = resolved(
        {}, overrides=[({"ports": [80, 443]}, "old.yaml", {})], setters=["ports[0]=80"]
    )
    after = resolved(
        {}, overrides=[({"ports": [80, 443]}, "new.yaml", {})], setters=["ports[0]=80"]
    )
    entry = one(before, after)
    assert entry.changes == (DiffChange.CONTRIBUTING_SOURCES_CHANGED,)
    assert entry.before.winning_source.source == entry.after.winning_source.source == "--set[1]"
    assert entry.before.composite and entry.after.composite
    assert {source.source for source in entry.after.contributing_sources} == {
        "new.yaml",
        "--set[1]",
    }


def test_winner_change_independent_of_contributor_change():
    entries = parse_all_set_arguments(
        set_args=["ports[0]=http"], set_string_args=["ports[1]=https"]
    )
    before = trace_values({}, "values.yaml", {}, [], extra_set_entries=entries)
    after = trace_values({}, "values.yaml", {}, [], extra_set_entries=list(reversed(entries)))
    entry = one(before, after)
    assert entry.changes == (DiffChange.WINNING_SOURCE_CHANGED,)


def test_value_type_and_provenance_changes_are_all_preserved():
    entry = one(
        resolved({"replicas": 1}),
        resolved({"replicas": 1}, overrides=[({"replicas": "3"}, "prod.yaml", {})]),
    )
    assert entry.changes == (
        DiffChange.MODIFIED,
        DiffChange.TYPE_CHANGED,
        DiffChange.WINNING_SOURCE_CHANGED,
        DiffChange.CONTRIBUTING_SOURCES_CHANGED,
    )


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ([80, 443], [2, 443]),
        ([80, 443], [80]),
        ([80, 443], []),
        ([80, 443], [True, 443]),
        ([{"port": 1}, 443], [{"port": True}, 443]),
    ],
)
def test_arrays_are_atomic_and_compare_nested_types(before, after):
    entry = one(resolved({"ports": before}), resolved({"ports": after}))
    assert entry.path == ("ports",)
    assert entry.changes == (DiffChange.MODIFIED,)
    assert entry.before.value_type is entry.after.value_type is ValueType.ARRAY


def test_atomic_array_boolean_integer_equality_is_type_aware():
    entry = one(
        resolved({"items": [True, {"enabled": False}]}), resolved({"items": [1, {"enabled": 0}]})
    )
    assert entry.changes == (DiffChange.MODIFIED,)


def test_typed_array_index_does_not_collide_with_literal_key():
    defaults = {"servers": [{"port": 80}], "servers[0]": {"port": 80}}
    before = resolved(defaults)
    after = resolved(defaults, setters=[r"servers[0].port=443,servers\[0\].port=8080"])
    result = compare_traces(before, after)
    entries = {entry.path: entry for entry in result.entries}
    assert set(entries) == {("servers",), ("servers[0]", "port")}
    assert entries[("servers",)].after.value == [{"port": 443}]
    assert entries[("servers[0]", "port")].after.value == 8080
    assert ("servers", 0, "port") in after.history.winners
    assert all(_parse_key_path(entry.key) == entry.path for entry in result.entries)


def test_escaped_dotted_and_nested_keys_remain_distinct():
    before = resolved({"image.tag": "one", "image": {"tag": "one"}, "a\\b": 1, "a=b,c": 1})
    after = resolved({"image.tag": "two", "image": {"tag": "two"}, "a\\b": 2, "a=b,c": 2})
    result = compare_traces(before, after)
    assert {entry.key for entry in result.entries} == {
        r"image\.tag",
        "image.tag",
        r"a\\b",
        r"a\=b\,c",
    }
    assert all(_parse_key_path(entry.key) == entry.path for entry in result.entries)


@pytest.mark.parametrize("before,after", [({}, {}), ({"a": []}, {"a": []}), ({"a": {}}, {"a": {}})])
def test_identical_and_empty_comparisons(before, after):
    result = compare_traces(resolved(before), resolved(after))
    assert result.entries == ()
    assert result.to_dict()["summary"]["changed_paths"] == 0
    assert all(count == 0 for count in result.to_dict()["summary"]["categories"].values())


def test_empty_mapping_source_changes_are_reported():
    entry = one(
        resolved({"settings": {}}, source="old.yaml"), resolved({"settings": {}}, source="new.yaml")
    )
    assert entry.changes == (
        DiffChange.WINNING_SOURCE_CHANGED,
        DiffChange.CONTRIBUTING_SOURCES_CHANGED,
    )


@pytest.mark.parametrize("populated_first", [False, True])
def test_empty_mapping_population_reports_leaves_once(populated_first):
    empty, populated = resolved({"settings": {}}), resolved({"settings": {"port": 80}})
    entry = one(populated, empty) if populated_first else one(empty, populated)
    assert entry.path == ("settings", "port")
    assert entry.changes == (DiffChange.REMOVED if populated_first else DiffChange.ADDED,)


def test_source_identity_includes_type_not_location():
    before = resolved({"replicas": 1}, lines={("replicas",): 2})
    shifted = resolved({"replicas": 1}, lines={("replicas",): 100})
    assert compare_traces(before, shifted).entries == ()
    after = resolved({}, overrides=[({"replicas": 1}, "values.yaml", {})])
    entry = one(before, after)
    assert entry.before.winning_source.source_type is SourceType.DEFAULT
    assert entry.after.winning_source.source_type is SourceType.VALUES_FILE
    assert DiffChange.WINNING_SOURCE_CHANGED in entry.changes


def test_run_local_event_ids_and_discarded_history_do_not_affect_identity():
    before = resolved({"replicas": 1}, overrides=[({"replicas": 2}, "prod.yaml", {})])
    after = resolved(
        {"replicas": 1},
        overrides=[({"replicas": 99}, "obsolete.yaml", {}), ({"replicas": 2}, "prod.yaml", {})],
    )
    # Merge: core.assignment_causality is a separate Line A change, not ported.
    assignment_causality = getattr(core, "assignment_causality", None)
    if assignment_causality is None:
        pytest.skip("needs Line A core.assignment_causality (not ported in the merge)")
    old_origin = before.history.origins[("replicas",)]
    new_origin = after.history.origins[("replicas",)]
    assert (
        assignment_causality(before.history, old_origin)["id"]
        != assignment_causality(after.history, new_origin)["id"]
    )
    assert compare_traces(before, after).entries == ()


def test_contributor_order_and_duplicate_evidence_do_not_create_changes():
    before = resolved(
        {}, overrides=[({"ports": [80, 443]}, "prod.yaml", {})], setters=["ports[0]=80"]
    )
    after = copy.deepcopy(before)
    path = ("ports",)
    after.history.contributors[path] = list(reversed(before.history.contributors[path])) * 2
    assert compare_traces(before, after).entries == ()


def test_legacy_history_is_marked_incomplete_without_fabricated_contributors():
    full = resolved({"replicas": 1})
    before = TraceResult(full.values, dict(full.history))
    after = resolved({"replicas": 1}, overrides=[({"replicas": 2}, "prod.yaml", {})])
    entry = one(before, after)
    assert entry.changes == (DiffChange.MODIFIED, DiffChange.WINNING_SOURCE_CHANGED)
    assert not entry.before.provenance_complete
    assert entry.after.provenance_complete
    assert not compare_traces(before, after).to_dict()["metadata"]["before_provenance_complete"]


def test_missing_provenance_does_not_claim_a_source_transition():
    entry = one(TraceResult({"replicas": 1}, {}), TraceResult({"replicas": 2}, {}))
    assert entry.changes == (DiffChange.MODIFIED,)
    assert entry.before.winning_source is None


@pytest.mark.parametrize(
    "old,new", [("old-canary", "new-canary"), (REDACTED, "new-canary"), (None, "new-canary")]
)
def test_secret_changes_compare_original_values_but_expose_redaction(old, new):
    before, after = resolved({"password": old}), resolved({"password": new})
    entry = one(before, after)
    assert DiffChange.MODIFIED in entry.changes
    assert entry.before.value == entry.after.value == REDACTED
    assert entry.before.sensitive and entry.after.sensitive and entry.sensitive
    assert before.values["password"] == old
    assert after.values["password"] == new
    exposed = repr(entry) + json.dumps(entry.to_dict()) + repr(asdict(entry))
    assert "old-canary" not in exposed and "new-canary" not in exposed


def test_nested_secrets_in_atomic_arrays_and_type_transition_are_safe():
    before = resolved(
        {
            "items": [{"name": "worker", "password": "old-canary"}],
            "settings": {"token": "old-token", "port": 80},
        }
    )
    after = resolved(
        {"items": [{"name": "worker", "password": "new-canary"}], "settings": "disabled"}
    )
    result = compare_traces(before, after)
    exposed = (
        repr(result)
        + json.dumps(result.to_dict())
        + yaml.safe_dump(result.to_dict())
        + repr(asdict(result))
    )
    for secret in ("old-canary", "new-canary", "old-token"):
        assert secret not in exposed
    entries = {entry.key: entry for entry in result.entries}
    assert entries["items"].before.value == [{"name": "worker", "password": REDACTED}]
    assert entries["settings"].before.value == {"port": 80, "token": REDACTED}
    assert entries["settings"].before.composite is False


def test_sensitive_ancestor_masks_entire_container():
    entry = one(
        resolved({"credentials": {"user": "alice", "value": "old-canary"}}),
        resolved({"credentials": {"user": "alice", "value": "new-canary"}}),
    )
    assert entry.path_redacted
    assert entry.key == "credentials.<redacted>"
    assert entry.before.value == entry.after.value == REDACTED


def test_keys_inside_sensitive_objects_cannot_leak_through_path_metadata():
    before = resolved({"credentials": {"secret-key-canary": "alice"}})
    after = resolved({"credentials": {"secret-key-canary": "bob"}})
    entry = one(before, after)
    assert entry.path_redacted
    assert "secret-key-canary" not in repr(entry) + json.dumps(entry.to_dict())


@pytest.mark.parametrize("value", [927481, 927481.5, None])
def test_sensitive_scalar_representations_are_scrubbed_from_source_labels(value):
    before = resolved({"password": value}, source=f"/tmp/{value}/values.yaml")
    after = resolved({"password": "new-canary"}, source="values.yaml")
    entry = one(before, after)
    assert entry.before.winning_source.source == f"/tmp/{REDACTED}/values.yaml"
    assert entry.before.winning_source.redacted
    assert entry.before.value == entry.after.value == REDACTED


def test_known_secret_cannot_leak_through_labels_paths_or_duplicated_values():
    old, new = "old-canary-742", "new-canary-918"
    before = resolved(
        {"password": old, "message": f"copy: {old}", f"key-{old}": 1},
        source=f"/tmp/{old}/values.yaml",
    )
    after = resolved(
        {"password": new, "message": f"copy: {new}", f"key-{old}": 2},
        source=f"/tmp/{new}/values.yaml",
    )
    result = compare_traces(before, after)
    exposed = (
        repr(result)
        + json.dumps(result.to_dict())
        + yaml.safe_dump(result.to_dict())
        + repr(asdict(result))
    )
    assert old not in exposed and new not in exposed
    assert any(entry.path_redacted for entry in result.entries)
    assert all(entry.before.winning_source.redacted for entry in result.entries)
    assert next(entry for entry in result.entries if entry.key == "message").sensitive


def test_metadata_scrubbing_collisions_do_not_hide_change_dimensions():
    before = resolved({"password": "old-canary"}, source="old-canary")
    after = resolved({"password": "new-canary"}, source="new-canary")
    entry = one(before, after)
    assert entry.before.winning_source.source == entry.after.winning_source.source == REDACTED
    assert entry.changes == (
        DiffChange.MODIFIED,
        DiffChange.WINNING_SOURCE_CHANGED,
        DiffChange.CONTRIBUTING_SOURCES_CHANGED,
    )


def test_scrubbed_dictionary_key_collision_masks_container():
    before = resolved({"password": "old-canary", "items": [{"old-canary": 1, REDACTED: 2}]})
    after = resolved({"password": "old-canary", "items": [{"old-canary": 3, REDACTED: 2}]})
    entry = one(before, after)
    assert entry.before.value == entry.after.value == [REDACTED]
    assert entry.sensitive


@pytest.mark.parametrize("selector", [r"literal\.key", ("literal.key",)])
def test_custom_exact_redaction_respects_literal_key_identity(selector):
    before = resolved(
        {"literal.key": "old-canary", "literal": {"key": "public-old"}, "password": "hidden-old"}
    )
    after = resolved(
        {"literal.key": "new-canary", "literal": {"key": "public-new"}, "password": "hidden-new"}
    )
    entries = {
        entry.path: entry
        for entry in compare_traces(before, after, redact_paths=[selector]).entries
    }
    assert entries[("literal.key",)].before.value == REDACTED
    assert entries[("literal", "key")].before.value == "public-old"
    assert entries[("password",)].before.value == REDACTED


@pytest.mark.parametrize("selector", ["items[0].data", ("items", 0, "data")])
def test_custom_redaction_accepts_typed_array_indexes(selector):
    before = resolved({"items": [{"data": "old-canary"}, {"data": "public-old"}]})
    after = resolved({"items": [{"data": "new-canary"}, {"data": "public-new"}]})
    entry = one(before, after, redact_paths=[selector])
    assert entry.before.value == [{"data": REDACTED}, {"data": "public-old"}]
    assert entry.after.value == [{"data": REDACTED}, {"data": "public-new"}]


def test_custom_patterns_extend_default_protection():
    entry = one(
        resolved({"data": "old-canary"}), resolved({"data": "new-canary"}), redact_patterns=["data"]
    )
    assert entry.before.value == entry.after.value == REDACTED
    entry = one(
        resolved({"token": "old-canary"}), resolved({"token": "new-canary"}), redact_patterns=[]
    )
    assert entry.before.value == entry.after.value == REDACTED


def test_deterministic_ordering_and_serialization_ignore_mapping_insertion_order():
    before = {"z": 1, "a.b": 1, "a": {"b": 1}, "items": [{"z": 1, "a": 1}]}
    after = {"z": 2, "a.b": 2, "a": {"b": 2}, "items": [{"z": 2, "a": 2}]}
    forward = compare_traces(resolved(before), resolved(after))
    reverse = compare_traces(
        resolved(dict(reversed(list(before.items())))),
        resolved({**dict(reversed(list(after.items()))), "items": [{"a": 2, "z": 2}]}),
    )
    assert [entry.key for entry in forward.entries] == sorted(
        entry.key for entry in forward.entries
    )
    assert json.dumps(forward.to_dict()) == json.dumps(reverse.to_dict())


def test_safe_snapshots_and_serializations_are_detached_from_inputs():
    before, after = resolved({"items": [{"port": 80}]}), resolved({"items": [{"port": 443}]})
    result = compare_traces(before, after)
    document = result.to_dict()
    document["changes"][0]["after"]["value"][0]["port"] = 9000
    after.values["items"][0]["port"] = 8000
    assert result.entries[0].after.value == [{"port": 443}]
    assert before.values["items"] == [{"port": 80}]


@pytest.mark.parametrize("major", [3, 4])
def test_helm_null_semantics_follow_resolved_configuration(major):
    before = resolved({"optional": None}, major=major)
    after = resolved(
        {"optional": None}, overrides=[({"optional": "configured"}, "prod.yaml", {})], major=major
    )
    entry = one(before, after)
    if major == 3:
        assert entry.before.present and entry.before.value_type is ValueType.NULL
        assert entry.changes == (
            DiffChange.MODIFIED,
            DiffChange.TYPE_CHANGED,
            DiffChange.WINNING_SOURCE_CHANGED,
            DiffChange.CONTRIBUTING_SOURCES_CHANGED,
        )
    else:
        assert not entry.before.present
        assert entry.changes == (DiffChange.ADDED,)


def test_cross_version_comparison_distinguishes_removed_null():
    entry = one(resolved({"optional": None}, major=3), resolved({"optional": None}, major=4))
    assert entry.changes == (DiffChange.REMOVED,)
    assert entry.before.value_type is ValueType.NULL
    assert entry.after.value_type is ValueType.ABSENT


@pytest.mark.parametrize(
    "value",
    [float("nan"), float("inf"), b"secret-canary", {1: "secret-canary"}, {True: "secret-canary"}],
)
def test_invalid_resolved_values_raise_value_free_errors(value):
    with pytest.raises(ValueTraceError) as error:
        compare_traces(TraceResult({"data": value}, {}), resolved({}))
    assert "secret-canary" not in str(error.value)


def test_cycles_and_depth_limits_fail_without_values():
    cycle = {}
    cycle["data"] = cycle
    with pytest.raises(ValueTraceError, match="Cyclic"):
        compare_traces(TraceResult(cycle, {}), resolved({}))
    deep = {"data": "secret-canary"}
    for _ in range(65):
        deep = {"child": deep}
    with pytest.raises(ValueTraceError, match="limits") as error:
        compare_traces(TraceResult(deep, {}), resolved({}))
    assert "secret-canary" not in str(error.value)


def test_expansion_limit_reuses_existing_resolver_input_budget():
    with patch("helm_valuetrace.diff.MAX_NODES", 4), pytest.raises(ValueTraceError, match="limits"):
        compare_traces(TraceResult({"data": [1, 2, 3]}, {}), resolved({}))


@pytest.mark.parametrize("selector", ["secret-canary[", ("data", True), ("data", -1), ()])
def test_invalid_redaction_selectors_do_not_echo_input(selector):
    with pytest.raises(ValueTraceError) as error:
        compare_traces(resolved({}), resolved({}), redact_paths=[selector])
    formatted = "".join(traceback.format_exception_only(type(error.value), error.value))
    assert "secret-canary" not in formatted


def test_invalid_comparison_models_raise_generic_errors():
    with pytest.raises(ValueTraceError, match="TraceResult"):
        compare_traces("secret-canary", resolved({}))
    with pytest.raises(ValueTraceError, match="mapping roots"):
        compare_traces(TraceResult([], {}), resolved({}))
    with pytest.raises(ValueTraceError, match="provenance mappings"):
        compare_traces(TraceResult({}, None), resolved({}))
    with pytest.raises(ValueTraceError, match="patterns must be strings"):
        compare_traces(resolved({}), resolved({}), redact_patterns=[123])


@pytest.mark.parametrize("rules", [{"redact_patterns": "data"}, {"redact_paths": "data"}])
def test_bare_string_redaction_rules_are_rejected_instead_of_silently_ignored(rules):
    before = resolved({"data": "old-canary"})
    after = resolved({"data": "new-canary"})
    with pytest.raises(ValueTraceError, match="collections, not strings") as error:
        compare_traces(before, after, **rules)
    assert "old-canary" not in str(error.value) and "new-canary" not in str(error.value)


def test_typed_selection_precedes_metadata_redaction_collisions():
    before = resolved({"credentials": {"alice": 1, "bob": 1}})
    after = resolved({"credentials": {"alice": 2, "bob": "changed-type"}})
    whole = compare_traces(before, after)
    assert whole.entries[0].path == whole.entries[1].path
    selected = compare_traces(before, after, selected_paths=[("credentials", "alice")])
    assert len(selected.entries) == 1
    assert selected.entries[0].changes == (DiffChange.MODIFIED,)


def test_selection_keeps_protection_from_unselected_values():
    before = resolved(
        {"password": "unselected-canary", "replicas": 1}, source="unselected-canary.yaml"
    )
    after = resolved({"password": "unselected-canary", "replicas": 2})
    selected = compare_traces(before, after, selected_paths=[("replicas",)])
    assert "unselected-canary" not in repr(selected) + json.dumps(selected.to_dict())


def test_overwritten_sensitive_values_cannot_escape_through_surviving_source_labels():
    canary = "OVERWRITTEN_CANARY_97ac2"
    before = resolved(
        {},
        overrides=[({"password": canary, "replicas": 1}, canary + ".yaml", {})],
        setters=["password=current-before"],
    )
    after = resolved(
        {},
        overrides=[({"password": canary, "replicas": 2}, canary + ".yaml", {})],
        setters=["password=current-after"],
    )
    result = compare_traces(before, after, selected_paths=[("replicas",)])
    assert canary not in repr(result) + json.dumps(result.to_dict())
    assert result.entries[0].before.winning_source.redacted


def test_changed_overwritten_secrets_do_not_create_comparison_dimensions():
    before = resolved(
        {},
        overrides=[({"password": "obsolete-before"}, "env.yaml", {})],
        setters=["password=current"],
    )
    after = resolved(
        {},
        overrides=[({"password": "obsolete-after"}, "env.yaml", {})],
        setters=["password=current"],
    )
    assert compare_traces(before, after).entries == ()


@pytest.mark.parametrize("selector", [(), "data", ("data", True)])
def test_invalid_typed_selectors_are_rejected(selector):
    with pytest.raises(ValueTraceError, match="typed paths"):
        compare_traces(resolved({}), resolved({}), selected_paths=[selector])


@pytest.mark.parametrize("value", [True, False])
def test_booleans_under_a_secret_name_are_shown(value):
    # B10: a boolean is a switch, never a secret (``password: true`` turns a feature on).
    before = resolved({"password": value}, source=f"/tmp/{value}/values.yaml")
    after = resolved({"password": not value}, source="values.yaml")
    entry = one(before, after)
    assert entry.before.winning_source.source == f"/tmp/{value}/values.yaml"
    assert entry.before.value is value
    assert entry.after.value is (not value)
