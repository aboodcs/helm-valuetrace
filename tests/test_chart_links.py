"""Links inside a chart are followed; links that leave it, loops and special files are not (B12)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from helm_valuetrace.cli import main


def make_chart(root: Path) -> Path:
    chart = root / "c"
    (chart / "templates").mkdir(parents=True)
    (chart / "shared").mkdir()
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (chart / "shared" / "base.yaml").write_text("a: 1\n")
    (chart / "shared" / "cm.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: c}\n"
        "data:\n  a: {{ .Values.a | quote }}\n"
    )
    (root / "outside.yaml").write_text("a: 2\n")
    return chart


def inside(chart: Path) -> None:
    (chart / "values.yaml").symlink_to("shared/base.yaml")
    (chart / "templates" / "cm.yaml").symlink_to("../shared/cm.yaml")


def inside_folder(chart: Path) -> None:
    (chart / "values.yaml").write_text("a: 1\n")
    (chart / "templates" / "sub").symlink_to("../shared")


def leaves(chart: Path) -> None:
    (chart / "values.yaml").write_text("a: 1\n")
    (chart / "templates" / "x.yaml").symlink_to("../../outside.yaml")


def leaves_through_second_link(chart: Path) -> None:
    # templates/x.yaml -> ../hop (inside) -> ../outside.yaml (outside)
    (chart / "values.yaml").write_text("a: 1\n")
    (chart / "hop").symlink_to("../outside.yaml")
    (chart / "templates" / "x.yaml").symlink_to("../hop")


def loop(chart: Path) -> None:
    (chart / "values.yaml").write_text("a: 1\n")
    (chart / "templates" / "one").symlink_to("two")
    (chart / "templates" / "two").symlink_to("one")


def parent_folder(chart: Path) -> None:
    (chart / "values.yaml").write_text("a: 1\n")
    (chart / "templates" / "up").symlink_to("..")


def dangling(chart: Path) -> None:
    (chart / "values.yaml").write_text("a: 1\n")
    (chart / "templates" / "gone.yaml").symlink_to("../shared/missing.yaml")


def special_file(chart: Path) -> None:
    # Folders are read in name order, so the link (p.yaml) is met before the pipe it
    # points to (z-pipe); the pipe itself is named in test_special_file_in_the_chart_is_named.
    (chart / "values.yaml").write_text("a: 1\n")
    os.mkfifo(chart / "templates" / "z-pipe")
    (chart / "templates" / "p.yaml").symlink_to("z-pipe")


def values_leave(chart: Path) -> None:
    (chart / "values.yaml").symlink_to("../outside.yaml")


@pytest.mark.parametrize("layout", [inside, inside_folder], ids=["files", "folder"])
@pytest.mark.parametrize("variable", ["HELM3_BIN", "HELM4_BIN"])
def test_links_inside_the_chart_are_followed_like_helm(tmp_path, capsys, layout, variable):
    helm = os.environ.get(variable)
    if not helm:
        pytest.skip(f"{variable} is not set")
    chart = make_chart(tmp_path)
    layout(chart)
    done = subprocess.run(
        [helm, "template", str(chart)], capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stderr
    maps = [d for d in yaml.safe_load_all(done.stdout) if d and d.get("kind") == "ConfigMap"]
    assert maps and all(d["data"]["a"] == "1" for d in maps)
    assert main([str(chart), "-o", "json"]) == 0
    rows = json.loads(capsys.readouterr().out)["values"]
    assert [(r["key"], r["value"]) for r in rows] == [("a", 1)]


@pytest.mark.parametrize(
    ("layout", "message"),
    [
        (leaves, "templates/x.yaml points outside the chart folder"),
        (leaves_through_second_link, "points outside the chart folder"),
        (loop, "is a loop of links"),
        (parent_folder, "templates/up points to a folder that contains it (a loop)"),
        (dangling, "templates/gone.yaml points to nothing"),
        (special_file, "templates/p.yaml points to a special file"),
        (values_leave, "values.yaml points outside the chart folder"),
    ],
    ids=lambda v: getattr(v, "__name__", "")[:30],
)
def test_unsafe_links_are_refused_and_named(tmp_path, capsys, layout, message):
    chart = make_chart(tmp_path)
    layout(chart)
    assert main([str(chart)]) == 1
    err = capsys.readouterr().err
    assert "Link not followed: " in err and message in err
    assert "a: 2" not in err  # nothing from outside is read or shown


def test_special_file_in_the_chart_is_named(tmp_path, capsys):
    # A pipe that is not a link is refused too, and named, not with a bare error code.
    chart = make_chart(tmp_path)
    (chart / "values.yaml").write_text("a: 1\n")
    os.mkfifo(chart / "shared" / "pipe")
    assert main([str(chart)]) == 1
    err = capsys.readouterr().err
    assert "File not read: shared/pipe is a special file" in err, err


def test_the_same_entry_is_refused_whatever_the_folder_order(tmp_path, capsys):
    # A pipe in shared/ and a link to it in templates/: the scan reads folders in name
    # order, so every machine names shared/pipe first, whatever order its file system uses.
    chart = make_chart(tmp_path)
    (chart / "values.yaml").write_text("a: 1\n")
    os.mkfifo(chart / "shared" / "pipe")
    (chart / "templates" / "p.yaml").symlink_to("../shared/pipe")
    assert main([str(chart)]) == 1
    err = capsys.readouterr().err
    assert "File not read: shared/pipe is a special file" in err, err


def test_second_link_is_named_when_it_leaves(tmp_path, capsys):
    # The scan reaches "hop" or "templates/x.yaml" first; either way the one named leaves.
    chart = make_chart(tmp_path)
    leaves_through_second_link(chart)
    assert main([str(chart)]) == 1
    err = capsys.readouterr().err
    assert ("hop points outside" in err) or ("templates/x.yaml points outside" in err)


def test_render_check_follows_inside_links_and_explains_refusals(tmp_path, capsys):
    if not os.environ.get("HELM_BIN"):
        pytest.skip("HELM_BIN is not set")
    chart = make_chart(tmp_path)
    inside(chart)
    assert main(["render-check", str(chart), "--helm-executable", os.environ["HELM_BIN"]]) == 0
    capsys.readouterr()
    leaves(chart)
    assert main(["render-check", str(chart), "--helm-executable", os.environ["HELM_BIN"]]) == 3
    out = capsys.readouterr().out
    assert "UNSUPPORTED_INPUT_SYMLINK" in out
    assert "points outside the chart folder" in out and "names the link" in out


def test_a_folder_larger_than_the_file_budget_is_refused(tmp_path):
    # Entries are sorted before the scan; a folder is read into memory only up to the budget.
    from helm_valuetrace.rendering.contracts import ExecutionLimits, RenderFailure
    from helm_valuetrace.rendering.inputs import capture_inputs

    chart = make_chart(tmp_path)
    for n in range(8):
        (chart / "shared" / f"f{n}.yaml").write_text("{}\n")
    with (
        pytest.raises(RenderFailure) as caught,
        capture_inputs(chart, ((),), ExecutionLimits(max_files=5)),
    ):
        pass
    assert str(caught.value) == "INPUT_FILE_LIMIT"
    with capture_inputs(chart, ((),), ExecutionLimits(max_files=64)) as captured:
        names = sorted(p.name for p in (captured.chart / "shared").iterdir())
    assert names == ["base.yaml", "cm.yaml"] + [f"f{n}.yaml" for n in range(8)]
