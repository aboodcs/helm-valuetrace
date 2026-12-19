"""Run every option of every command for real and check that it changes something."""

from __future__ import annotations

import argparse
import re

import pytest

from helm_valuetrace.cli import main
from tests.feature_cases import all_cases, helm, option_name, parsers, write

CASES = all_cases()
HELM, MAJOR, _ = helm()


def run(capsys, command: str, line: str) -> tuple[int, str]:
    words = line.replace("{major}", MAJOR).split()
    if command != "trace":
        words.insert(0, command)
    capsys.readouterr()
    try:
        code = main(words)
    except SystemExit as stopped:
        code = int(stopped.code or 0)
    shown = capsys.readouterr()
    assert "Traceback" not in shown.err and "Internal error" not in shown.err
    return code, shown.out + shown.err


@pytest.mark.parametrize("case", CASES, ids=lambda case: f"{case.command} {case.option}")
def test_option(case, tmp_path, monkeypatch, capsys):
    if case.command not in ("trace", "diff") and not HELM:
        pytest.skip("this command renders with Helm")
    monkeypatch.chdir(tmp_path)
    if HELM:
        monkeypatch.setenv("HELM_BIN", HELM)
    write(tmp_path)
    code, text = run(capsys, case.command, case.args)
    assert code == case.code, text
    assert re.search(case.shows, text, re.DOTALL), text
    if case.creates:
        assert any((tmp_path / case.creates).iterdir())
    if case.without is not None:
        code, plain = run(capsys, case.command, case.without)
        assert code == case.without_code, plain
        assert plain != text, "the option made no visible difference"
        if case.shows and case.code == case.without_code:
            assert not re.search(case.shows, plain, re.DOTALL), plain


def test_every_option_has_a_row_and_a_help_text():
    covered = {(case.command, case.option) for case in CASES}
    for command, parser in parsers().items():
        for action in parser._actions:
            if isinstance(action, argparse._HelpAction):
                continue
            assert (command, option_name(action)) in covered, f"{command}: {option_name(action)}"
            assert action.help, f"{command}: {option_name(action)} has no help text"
        known = {option_name(action) for action in parser._actions}
        assert {option for name, option in covered if name == command} <= known
