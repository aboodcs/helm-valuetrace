"""Which unknown keys a values.schema.json allows (A3).

Only an explicit permission counts: ``properties``, a ``patternProperties`` match, or
``additionalProperties`` that is ``true`` or a schema. Everything else keeps the
unknown-key warning, which is based on the chart defaults.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from helm_valuetrace.cli import _schema_permits_path, main

IMAGE = {"type": "object", "properties": {"tag": {"type": "string"}}}


@pytest.mark.parametrize(
    ("schema", "path", "allowed"),
    [
        ({"properties": {"a": {}}}, ("a",), True),
        ({"properties": {"a": {}}}, ("b",), False),  # not mentioned: no default permission
        ({"type": "object"}, ("b",), False),  # no properties at all
        ({"additionalProperties": True}, ("b",), True),
        ({"additionalProperties": {"type": "string"}}, ("b",), True),
        ({"additionalProperties": {}}, ("b",), True),
        # Below an allowed key the same rule applies: ``{}`` lists no keys, so ``b.c`` falls
        # back to the chart defaults (still unknown there).
        ({"additionalProperties": {}}, ("b", "c"), False),
        ({"additionalProperties": {"additionalProperties": True}}, ("b", "c"), True),
        ({"additionalProperties": False}, ("b",), False),
        ({"patternProperties": {"^x-": {}}}, ("x-a",), True),
        ({"patternProperties": {"^x-": {}}}, ("y",), False),
        ({"patternProperties": {"^x-": {"additionalProperties": False}}}, ("x-a", "z"), False),
        ({"patternProperties": {"(": {}}}, ("x",), False),  # a broken regex permits nothing
        ({"properties": {"a": {"properties": {"b": {}}}}}, ("a", "c"), False),
        ({"properties": {"a": True}}, ("a", "anything"), True),
        ({"properties": {"a": False}}, ("a", "x"), False),
        ({"properties": {"list": {"type": "array"}}}, ("list", 0, "x"), True),
        ({"properties": {"list": {"items": {"properties": {"n": {}}}}}}, ("list", 0, "n"), True),
        ({"properties": {"list": {"items": {"properties": {"n": {}}}}}}, ("list", 0, "m"), False),
    ],
)
def test_explicit_permission_only(schema, path, allowed):
    assert _schema_permits_path(schema, path) is allowed


def test_local_refs_are_followed():
    schema = {
        "properties": {"image": {"$ref": "#/$defs/image"}, "old": {"$ref": "#/definitions/o"}},
        "$defs": {"image": IMAGE},
        "definitions": {"o": {"additionalProperties": True}},
    }
    assert _schema_permits_path(schema, ("image", "tag")) is True
    assert _schema_permits_path(schema, ("image", "tga")) is False
    assert _schema_permits_path(schema, ("old", "x")) is True


def test_json_pointer_escapes_in_refs():
    schema = {"properties": {"a": {"$ref": "#/$defs/x~1y"}}, "$defs": {"x/y": IMAGE}}
    assert _schema_permits_path(schema, ("a", "tag")) is True


@pytest.mark.parametrize("combinator", ["allOf", "anyOf", "oneOf"])
def test_combinator_branches_are_searched(combinator):
    schema = {
        combinator: [{"properties": {"a": {}}}, {"$ref": "#/$defs/b"}],
        "$defs": {"b": {"properties": {"b": {}}}},
    }
    assert _schema_permits_path(schema, ("a",)) is True
    assert _schema_permits_path(schema, ("b",)) is True
    assert _schema_permits_path(schema, ("c",)) is False


@pytest.mark.parametrize(
    "ref", ["https://example.com/schema.json", "other.json#/x", "#/$defs/missing", "#/nope/0"]
)
def test_remote_or_broken_refs_permit_nothing(ref):
    assert _schema_permits_path({"properties": {"a": {"$ref": ref}}}, ("a", "b")) is False


def test_reference_loops_end():
    schema = {
        "$ref": "#/$defs/a",
        "$defs": {"a": {"$ref": "#/$defs/b"}, "b": {"$ref": "#/$defs/a"}},
    }
    assert _schema_permits_path(schema, ("x",)) is False
    deep = {"properties": {"a": {"$ref": "#"}}}
    assert _schema_permits_path(deep, ("a",) * 200) is False  # bounded depth


def _chart(tmp_path: Path, schema: dict) -> Path:
    chart = tmp_path / "chart"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: s\nversion: 0.1.0\n")
    (chart / "values.yaml").write_text('image:\n  tag: "1"\n')
    (chart / "values.schema.json").write_text(json.dumps(schema))
    (tmp_path / "o.yaml").write_text('image:\n  tga: "2"\ntypo: 1\nextra:\n  free: x\n')
    return chart


def test_typos_are_reported_with_a_schema_that_does_not_mention_them(tmp_path, capsys):
    schema = {
        "type": "object",
        "properties": {
            "image": {"$ref": "#/$defs/image"},
            "extra": {"type": "object", "additionalProperties": {"type": "string"}},
        },
        "$defs": {"image": IMAGE},
    }
    chart = _chart(tmp_path, schema)
    code = main([str(chart), "-f", str(tmp_path / "o.yaml"), "--strict-unknown", "-o", "json"])
    unknown = [row["key"] for row in json.loads(capsys.readouterr().out)["unknown"]]
    assert unknown == ["image.tga", "typo"]
    assert code == 2


def test_open_schema_still_allows_extra_keys(tmp_path, capsys):
    chart = _chart(tmp_path, {"type": "object", "additionalProperties": True})
    code = main([str(chart), "-f", str(tmp_path / "o.yaml"), "--strict-unknown", "-o", "json"])
    assert json.loads(capsys.readouterr().out)["unknown"] == []
    assert code == 0
