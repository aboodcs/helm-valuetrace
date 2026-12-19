"""First-run help and artifact metadata contracts; no network needed."""

from pathlib import Path

import pytest

from helm_valuetrace.cli import main


@pytest.mark.parametrize(
    "command", [None, "render-check", "impact", "diagnose", "whynot", "autopsy"]
)
def test_command_help_is_safe_and_actionable(command, capsys):
    args = ([command] if command else []) + ["--help"]
    with pytest.raises(SystemExit) as exc:
        main(args)
    assert exc.value.code == 0
    output = capsys.readouterr().out
    assert "--output" in output
    assert "--help" in output
    assert "Exit" in output or "EXIT" in output or "exit" in output
    if command is None:
        assert "COMMAND SELECTION" in output
        assert "Default trace analysis does not render" in output
        # Merge: the diff subcommand (Line A) is now listed; trace stays implicit.
        assert "no standalone 'trace' subcommand" in output
        assert "diff                  Compare two resolved configurations" in output
    if command in {"whynot", "autopsy"}:
        assert "2-5" in output
        assert "--max-renders" in output
        assert "--total-timeout" in output


def test_installation_versions_and_dependencies_agree():
    import helm_valuetrace

    root = Path(__file__).resolve().parents[2]
    version = helm_valuetrace.__version__
    assert f'version = "{version}"' in (root / "pyproject.toml").read_text()
    assert f"version: {version.replace('rc', '-rc.')}" in (root / "plugin.yaml").read_text()
    for requirement in (root / "requirements.txt").read_text().splitlines():
        if requirement.strip() and not requirement.startswith("#"):
            assert f'"{requirement}"' in (root / "pyproject.toml").read_text()
