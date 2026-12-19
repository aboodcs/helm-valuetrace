"""Packaged dependencies are untrusted archives: every limit must still apply."""

from __future__ import annotations

import io
import tarfile

import pytest

from helm_valuetrace.cli import main
from helm_valuetrace.parsers import chart_loader


def parent(tmp_path):
    chart = tmp_path / "parent"
    (chart / "charts").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: parent\nversion: 1.0.0\n")
    return chart


def archive(chart, entries, name="child-1.0.0.tgz"):
    with tarfile.open(chart / "charts" / name, "w:gz") as tar:
        for path, content in entries:
            info = tarfile.TarInfo(path)
            if isinstance(content, bytes):
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
            else:
                info.type, info.linkname = content
                tar.addfile(info)


GOOD = ("child/Chart.yaml", b"apiVersion: v2\nname: child\nversion: 1.0.0\n")


@pytest.mark.parametrize(
    "bad",
    [
        ("../escape.yaml", b"x: 1\n"),
        ("/tmp/vt-absolute.yaml", b"x: 1\n"),
        ("child/values.yaml", (tarfile.SYMTYPE, "/etc/passwd")),
        ("child/values.yaml", (tarfile.LNKTYPE, "child/Chart.yaml")),
        ("child/pipe", (tarfile.FIFOTYPE, "")),
        ("second/Chart.yaml", GOOD[1]),
    ],
    ids=["traversal", "absolute", "symlink", "hardlink", "fifo", "two-roots"],
)
def test_hostile_archives_are_refused(tmp_path, capsys, bad):
    chart = parent(tmp_path)
    archive(chart, [GOOD, bad])
    assert main([str(chart)]) == 3
    shown = capsys.readouterr()
    assert shown.out == "" and "Traceback" not in shown.err
    assert not (tmp_path / "escape.yaml").exists()


def test_corrupt_and_oversized_archives_are_refused(tmp_path, capsys, monkeypatch):
    chart = parent(tmp_path)
    (chart / "charts/child-1.0.0.tgz").write_bytes(b"not an archive")
    assert main([str(chart)]) == 3
    assert "Cannot open chart archive" in capsys.readouterr().err
    archive(chart, [GOOD, ("child/values.yaml", b"a: " + b"b" * 5000)])
    monkeypatch.setattr(chart_loader, "MAX_EXTRACT_SIZE", 4096)
    assert main([str(chart)]) == 3
    assert "too large" in capsys.readouterr().err


def test_too_many_archives_are_refused(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("helm_valuetrace.subcharts.MAX_PACKAGES", 2)
    chart = parent(tmp_path)
    for index in range(3):
        meta = f"apiVersion: v2\nname: c{index}\nversion: 1.0.0\n".encode()
        archive(chart, [(f"c{index}/Chart.yaml", meta)], name=f"c{index}-1.0.0.tgz")
    assert main([str(chart)]) == 3
    assert "More than 2 packaged dependencies" in capsys.readouterr().err


def test_tar_gz_gets_the_fix_in_the_message(tmp_path, capsys):
    chart = parent(tmp_path)
    archive(chart, [GOOD], name="child-1.0.0.tar.gz")
    assert main([str(chart)]) == 3
    assert "helm dependency update" in capsys.readouterr().err


def test_nothing_is_left_in_the_temp_folder(tmp_path, monkeypatch, capsys):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(scratch))
    chart = parent(tmp_path)
    archive(chart, [GOOD, ("child/values.yaml", b"a: 1\n")])
    assert main([str(chart)]) == 0
    assert list(scratch.iterdir()) == []
