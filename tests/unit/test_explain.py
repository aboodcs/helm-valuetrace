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


def test_unknown_key_with_a_misspelt_section_gets_the_section(tmp_path, capsys):
    # E6: "imaage.pullPolicy" matched no whole name, so it had no suggestion.
    import json

    from helm_valuetrace.cli import main

    chart = tmp_path / "c"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text(
        "image:\n  repository: nginx\n  tag: '1'\nservice:\n  port: 80\n"
    )
    (tmp_path / "u.yaml").write_text(
        "imaage:\n  pullPolicy: Always\nzzz:\n  a: 1\nimage:\n  tga: x\n"
    )
    assert main([str(chart), "-f", str(tmp_path / "u.yaml"), "-o", "json"]) == 0
    found = {u["key"]: u["suggestion"] for u in json.loads(capsys.readouterr().out)["unknown"]}
    assert found == {"imaage.pullPolicy": "image", "zzz.a": None, "image.tga": "image.tag"}
