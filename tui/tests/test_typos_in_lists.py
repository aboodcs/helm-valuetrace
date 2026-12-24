"""vt reports the same typos in lists and short names as helm-valuetrace."""

from valuetrace_tui.cli import main


def test_the_report_names_a_typo_in_a_list_and_in_a_short_name(tmp_path, capsys):
    (tmp_path / "templates").mkdir()
    (tmp_path / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (tmp_path / "values.yaml").write_text("image: {tag: a}\nextraEnv: []\n")
    (tmp_path / "templates" / "a.yaml").write_text("a: {{ toYaml .Values.extraEnv }}\n")
    (tmp_path / "o.yaml").write_text("image: {tga: b}\nextraEnv:\n- nmae: A\n  value: b\n")
    main([str(tmp_path), "-f", str(tmp_path / "o.yaml"), "--report", "--no-session"])
    shown = " ".join(capsys.readouterr().out.split())
    assert "extraEnv[0].nmae" in shown and "extraEnv[0].name" in shown, shown
    assert "image.tga" in shown and "image.tag" in shown, shown
