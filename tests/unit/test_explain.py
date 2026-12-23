"""Text output of --explain."""

from __future__ import annotations


def test_final_winner_lists_each_location_once(tmp_path, capsys):
    # C5: a flow map on one line printed the same location twice under "Final winner".
    import json

    from helm_valuetrace.cli import main

    chart = tmp_path / "c"
    chart.mkdir()
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text('image: {tag: "1", repository: x}\n')
    assert main([str(chart), "--explain", "image"]) == 0
    text = capsys.readouterr().out
    winner = text.split("Final winner:\n", 1)[1].split("\n\n", 1)[0]
    assert winner.splitlines() == [f"  {chart}/values.yaml:1"]
    assert main([str(chart), "--explain", "image", "-o", "json"]) == 0
    columns = [c["column"] for c in json.loads(capsys.readouterr().out)["contributors"]]
    assert columns == [14, 31]  # JSON still has both values, told apart by column
