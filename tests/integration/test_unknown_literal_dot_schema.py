"""Unknown keys under a literal dotted key must be checked against the schema by path.

Bug: display keys do not escape literal dots, and the schema filter re-parsed the
display key, so "literal.map" + "bad" was walked as literal -> map -> bad. An
override "literal.map": {"bad": 2} was then treated as schema-permitted and its
unknown-key warning was dropped, while the same case with a plain key was kept.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from helm_valuetrace.cli import _schema_permits_key, _schema_permits_path

ROOT = Path(__file__).resolve().parents[2]


def _chart(tmp_path: Path, key: str, *, closed: bool) -> Path:
    chart = tmp_path / "chart"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: lit\nversion: 0.1.0\n")
    (chart / "values.yaml").write_text(json.dumps({key: {"ok": 1}}))
    closed_map = {
        "type": "object",
        "properties": {"ok": {"type": "integer"}},
        "additionalProperties": not closed,
    }
    schema = {"type": "object", "properties": {key: closed_map}}
    (chart / "values.schema.json").write_text(json.dumps(schema))
    (chart / "over.yaml").write_text(json.dumps({key: {"bad": 2}}))
    return chart


def _unknown(chart: Path) -> list[str]:
    result = subprocess.run(
        [sys.executable, "-m", "helm_valuetrace.cli", str(chart), "-f", str(chart / "over.yaml")]
        + ["-o", "json"],
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=120,
        check=False,
    )
    document = json.loads(result.stdout)
    assert all(set(row) == {"key", "source", "suggestion"} for row in document["unknown"])
    return [row["key"] for row in document["unknown"]]


@pytest.mark.parametrize("key", ["literal.map", "m"])
def test_unknown_below_closed_mapping_is_reported_for_literal_and_plain_keys(tmp_path, key):
    assert _unknown(_chart(tmp_path, key, closed=True)) == [f"{key}.bad"]


@pytest.mark.parametrize("key", ["literal.map", "m"])
def test_schema_permitted_unknown_is_still_filtered(tmp_path, key):
    assert _unknown(_chart(tmp_path, key, closed=False)) == []


def test_path_form_keeps_literal_dots_as_one_segment():
    schema = {"allOf": [{"properties": {"literal.map": {"additionalProperties": False}}}, {}]}
    assert _schema_permits_path(schema, ("literal.map", "bad")) is False
    assert _schema_permits_key(schema, r"literal\.map.bad") is False
    # Unescaped display text is a different path. The schema does not mention
    # ``literal``, so it does not permit it either (A3: only explicit permission counts).
    assert _schema_permits_path(schema, ("literal", "map", "bad")) is False
    assert _schema_permits_path({"properties": {"list": {"items": False}}}, ("list", 0)) is True
