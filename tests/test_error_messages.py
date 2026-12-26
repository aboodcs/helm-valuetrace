"""Every user mistake: plain English, what to do next, no traceback, no secret."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from helm_valuetrace.cli import main

CHART = str(Path(__file__).resolve().parents[1] / "examples/layered/chart")
SECRET = "hunter2-SECRET"


@pytest.mark.parametrize(
    "arguments,code,fix",
    [
        (["dif"], 1, "Did you mean 'diff'?"),
        (["./missing"], 1, "the folder that contains Chart.yaml"),
        ([CHART, "--vaules", "x.yaml"], 1, "Did you mean '--values'?"),
        ([CHART, "-o", "xml"], 1, "Use one of: table, json, yaml"),
        ([CHART, "--helm-major-version", "5"], 1, "Use one of: 3, 4"),
        ([CHART, "-f"], 1, "expected one argument"),
        ([CHART, "-f", "missing.yaml"], 1, "Check the path after -f"),
        ([CHART, "--explain", "image.tga"], 1, "Did you mean 'image.tag'?"),
        ([CHART, "--path", "imag"], 1, "Did you mean 'image'?"),
        (["diff", "--before-chart", CHART], 1, "arguments are required: --after-chart"),
    ],
)
def test_mistakes_come_with_the_fix(capsys, arguments, code, fix):
    assert main(arguments) == code
    shown = capsys.readouterr()
    assert shown.out == ""
    assert shown.err.startswith("Error: ") and fix in shown.err
    assert "Traceback" not in shown.err and "Internal error" not in shown.err


@pytest.mark.parametrize(
    "arguments",
    [
        [CHART, "--stt", f"db.password={SECRET}"],
        [CHART, f"--password={SECRET}"],
        [CHART, "--set", SECRET],
        [CHART, "-o", SECRET],
        ["diff", "--before-chart", CHART, "--after-chart", CHART, SECRET],
    ],
)
def test_typed_values_are_never_repeated(capsys, arguments):
    assert main(arguments) == 1
    shown = capsys.readouterr()
    assert SECRET not in shown.out + shown.err


@pytest.mark.parametrize(
    "content,fix",
    [
        (b"a: [1\n", "unclosed quote or bracket"),
        (b"a:\n\tb: 1\n", "YAML allows only spaces"),
        (b"- a\n", "Write 'key: value' lines"),
        (b"\xff\xfe\x00", "must be UTF-8"),
        (b"a: " + b"x" * (9 * 1024 * 1024), "Split it into several -f files"),
        (b"a: " + b"[" * 70 + b"]" * 70, "64 levels"),
    ],
    ids=["unclosed", "tab", "list", "binary", "too-big", "too-deep"],
)
def test_broken_values_files(tmp_path, capsys, content, fix):
    file = tmp_path / "user.yaml"
    file.write_bytes(content)
    assert main([CHART, "-f", str(file)]) == 1
    assert fix in capsys.readouterr().err


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_unreadable_file_names_the_permission_problem(tmp_path, capsys):
    file = tmp_path / "user.yaml"
    file.write_text("a: 1\n")
    file.chmod(0)
    assert main([CHART, "-f", str(file)]) == 1
    error = capsys.readouterr().err
    assert "permission denied" in error and "chmod u+r" in error


@pytest.mark.parametrize(
    "content", [b"", b"# only a comment\n", b"\xef\xbb\xbfimage: {tag: bom}\n"]
)
def test_harmless_oddities_are_accepted(tmp_path, capsys, content):
    file = tmp_path / "user.yaml"
    file.write_bytes(content)
    assert main([CHART, "-f", str(file)]) == 0
