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
        # C6: the option is optional now; without a usable Helm the error names it.
        (["impact", CHART, "--helm-executable", "/nonexistent/helm"], 1, "--helm-major-version"),
        (["diagnose", CHART, "--helm-executable", "/nonexistent/helm"], 1, "--helm-major-version"),
        (["whynot", CHART, "--helm-major-version", "4"], 1, "--expect-kind"),
        (["autopsy", CHART, "--helm-major-version", "4"], 1, "--rule"),
        (["diff", "--before-chart", CHART], 1, "arguments are required: --after-chart"),
        (["render-check", CHART, "--samples", "many"], 1, "expected a number"),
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
        ["render-check", CHART, "--samples", SECRET],
        ["impact", CHART, "--helm-major-version", SECRET],
        ["diff", "--before-chart", CHART, "--after-chart", CHART, SECRET],
        ["whynot", CHART, "--unknown", SECRET],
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


def test_every_status_code_is_explained():
    """No command may answer with a bare code; every code has its own sentence."""
    from helm_valuetrace.autopsy.models import Reason as Autopsy
    from helm_valuetrace.diagnostics.models import Reason as Diagnose
    from helm_valuetrace.impact.models import Diagnostic as Impact
    from helm_valuetrace.rendering.contracts import RenderFailure
    from helm_valuetrace.status_help import STATUS_HELP, explain_status
    from helm_valuetrace.subcharts import LOCAL_DEPENDENCY_HINTS
    from helm_valuetrace.whynot.models import Reason as Whynot

    codes = {code.value for group in (Autopsy, Diagnose, Impact, Whynot) for code in group}
    codes |= RenderFailure._CODES
    manifest_codes = {
        code
        for code in codes - STATUS_HELP.keys() - LOCAL_DEPENDENCY_HINTS.keys()
        if not any(word in code for word in ("MANIFEST", "YAML", "RESOURCE"))
    }
    assert manifest_codes == set()
    assert STATUS_HELP.keys() <= codes, "a sentence for a code that does not exist"
    for code in codes:
        assert len(explain_status(code).splitlines()[1]) > 25
