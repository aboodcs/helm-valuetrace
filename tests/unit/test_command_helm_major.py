"""C6: impact, diagnose, whynot and autopsy find the Helm version themselves."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from helm_valuetrace.cli import helm_major_for_program, main
from helm_valuetrace.exceptions import ValueTraceError

DEMO = Path(__file__).resolve().parents[2] / "tui/src/valuetrace_tui/demo/shop"


def _helm(variable: str) -> str:
    helm = os.environ.get(variable)
    if not helm:
        pytest.skip(f"{variable} is not set")
    return helm


@pytest.mark.parametrize(("variable", "major"), [("HELM3_BIN", 3), ("HELM4_BIN", 4)])
def test_the_version_of_the_program_that_renders(variable, major):
    assert helm_major_for_program(None, _helm(variable)) == major


def test_the_option_wins():
    assert helm_major_for_program(3, "/nonexistent/helm") == 3


def test_no_helm_says_what_to_do():
    with pytest.raises(ValueTraceError, match="--helm-major-version 3 or 4"):
        helm_major_for_program(None, "/nonexistent/helm")
    with pytest.raises(ValueTraceError, match="Helm was not found"):
        helm_major_for_program(None, "")


def test_a_helm_from_a_relative_path_entry_is_not_run(tmp_path, monkeypatch):
    fake = tmp_path / "bin" / "helm"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\necho v4.0.0\n")
    fake.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", "bin")
    assert shutil.which("helm") == "bin/helm"
    with pytest.raises(ValueTraceError, match="Helm was not found"):
        helm_major_for_program(None, "helm")


@pytest.mark.parametrize("variable", ["HELM3_BIN", "HELM4_BIN"])
@pytest.mark.parametrize("command", ["impact", "diagnose"])
def test_commands_run_without_the_option(variable, command, monkeypatch, capsys):
    monkeypatch.setenv("HELM_BIN", _helm(variable))
    argv = [command, str(DEMO), "--after-values", str(DEMO / "prod.yaml"), "--samples", "2"]
    code = main(argv)
    out = capsys.readouterr()
    assert code == 0, out.err
    assert ("CONFIGURATION IMPACT:" if command == "impact" else "DIAGNOSTICS:") in out.out
