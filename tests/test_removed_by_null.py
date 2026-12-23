"""Keys removed by null are shown with the file and line that removed them (B5)."""

from __future__ import annotations

import json

import pytest
import yaml

from helm_valuetrace.cli import main


@pytest.fixture
def chart(tmp_path):
    root = tmp_path / "c"
    (root / "templates").mkdir(parents=True)
    (root / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (root / "values.yaml").write_text(
        "db:\n  host: x\n  port: 5432\nkeep: 1\nlist: [1, 2]\nchartNull: null\n"
    )
    (tmp_path / "o.yaml").write_text("keep: 2\ndb: null\nlist: null\n")
    return root


def run(capsys, *argv):
    code = main(list(argv))
    out = capsys.readouterr().out
    assert code == 0
    return out


def test_table_lists_removed_keys_with_file_and_line(chart, capsys):
    out = run(capsys, str(chart), "-f", str(chart.parent / "o.yaml"), "--set", "keep=null")
    assert "REMOVED BY NULL" in out
    o = str(chart.parent / "o.yaml")
    lines = out.splitlines()
    assert any(line.split() == ["db", f"{o}:2"] for line in lines)
    assert any(line.split() == ["list", f"{o}:3"] for line in lines)
    assert any(line.split() == ["keep", "--set[1]"] for line in lines)
    assert "3 removed by null" in out
    assert "db.host" not in out  # only the top-most removed key
    # A null in the chart's own defaults removes nothing the user set. (Helm 3 keeps it as
    # a value row; Helm 4 drops it.) It is never listed as removed.
    removed_section = out.split("REMOVED BY NULL", 1)[1].split("\n\n", 1)[0]
    assert "chartNull" not in removed_section


@pytest.mark.parametrize("output", ["json", "yaml"])
def test_structured_output_has_a_new_field(chart, capsys, output):
    out = run(capsys, str(chart), "-f", str(chart.parent / "o.yaml"), "-o", output)
    document = json.loads(out) if output == "json" else yaml.safe_load(out)
    assert [row["key"] for row in document["removed_by_null"]] == ["db", "list"]
    db = document["removed_by_null"][0]
    expected = (str(chart.parent / "o.yaml"), 2, "values-file")
    assert (db["file"], db["line"], db["source_type"]) == expected
    assert set(document) >= {"values", "unknown", "missing", "denied_sources", "schema_errors"}


def test_nothing_removed_keeps_the_summary_unchanged(chart, capsys):
    out = run(capsys, str(chart))
    assert "REMOVED BY NULL" not in out and "removed by null" not in out
