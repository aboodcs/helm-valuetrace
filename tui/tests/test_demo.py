"""``vt demo``: the built-in example is the same on every computer and leaves nothing behind."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from helpers import make_options, plain_app, press, run, screen_text, settle, wait_for_text
from textual.widgets import OptionList

from valuetrace_tui import cli
from valuetrace_tui.core import demo
from valuetrace_tui.core.session import SessionStore


def git(folder: Path, *words: str) -> str:
    return subprocess.run(
        ["git", "-C", str(folder), *words], capture_output=True, text=True, check=True
    ).stdout


def test_the_commits_have_the_same_names_everywhere(tmp_path, monkeypatch):
    """Whatever Git is told by the user's own settings."""
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "pre-commit").write_text(f"#!/bin/sh\ntouch {tmp_path}/ran\nexit 1\n")
    (hooks / "pre-commit").chmod(0o755)
    settings = tmp_path / "gitconfig"
    settings.write_text(
        f"[core]\nhooksPath = {hooks}\nautocrlf = true\n[commit]\ngpgSign = true\n"
        "[init]\ndefaultBranch = trunk\n[user]\nname = Me\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(settings))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Somebody")
    shop = demo.build(tmp_path / "shop")
    monkeypatch.undo()
    assert git(shop, "log", "--format=%h %an %s").splitlines() == [
        "60ca210 Sara Open the shop in Norway",
        "e8b48cb Lina Release 1.27",
        "7922b31 Omar Clean up prod values",
        "86fcd94 Sara Release 1.26",
        "bd8fa45 Lina Raise the default replicas",
        "9bef39b Sara Add the shop chart",
    ]
    assert git(shop, "branch", "--show-current") == "main\n"
    assert git(shop, "status", "--porcelain") == ""
    assert not (tmp_path / "ran").exists() and not (tmp_path / "elsewhere").exists()
    for name in ("values.yaml", "prod.yaml", "Chart.yaml"):
        assert (shop / name).read_bytes() == (demo.SHOP / name).read_bytes()


@pytest.mark.parametrize("problem", ["no git", "git fails"])
def test_without_a_working_git_the_demo_still_has_its_files(tmp_path, monkeypatch, problem):
    if problem == "no git":
        monkeypatch.setattr(demo.shutil, "which", lambda name: None)
    else:
        monkeypatch.setattr(demo.shutil, "which", lambda name: "/bin/false")
    shop = demo.build(tmp_path / "shop")
    assert not (shop / ".git").exists()
    assert (shop / "prod.yaml").read_bytes() == (demo.SHOP / "prod.yaml").read_bytes()


@pytest.mark.parametrize(
    "typed, runs",
    [
        ("", ". -f prod.yaml --no-session"),
        ("--report", "--report -f prod.yaml --no-session"),
        ("history", "history -f prod.yaml"),
        ("history image -o json", "history image -o json -f prod.yaml"),
        ("--usage -f values.yaml", "--usage -f values.yaml --no-session"),
        ("--usage --values=values.yaml", "--usage --values=values.yaml --no-session"),
    ],
)
def test_the_production_file_is_added_when_none_is_given(typed, runs):
    assert demo.words(typed.split()) == runs.split()


def test_every_command_works_on_the_demo_and_you_stay_where_you_are(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["demo", "history", "replicaCount"]) == 0
    assert "Omar  Clean up prod values" in capsys.readouterr().out
    assert cli.main(["demo", "--where", "country"]) == 0
    assert "prod.yaml:6" in capsys.readouterr().out
    assert cli.main(["demo", "--report", "--fail-on", "warning"]) == 2
    assert cli.main(["demo", "--no-such-option"]) == 1
    assert Path.cwd() == tmp_path
    assert list(tmp_path.iterdir()) == []


def test_a_folder_called_demo_opens_with_a_path(tmp_path, monkeypatch, capsys):
    chart = tmp_path / "demo"
    chart.mkdir()
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: mine\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text("a: 1\n")
    monkeypatch.chdir(tmp_path)
    assert cli.main(["./demo", "--report", "--no-session"]) == 0
    assert "mine 1.0.0" in capsys.readouterr().out


def test_the_start_screen_opens_the_case_and_does_not_remember_it(tmp_path):
    session = SessionStore(tmp_path / "session.json")

    async def scenario():
        async with plain_app(session=session) as (app, pilot):
            await settle(pilot, 1.0)
            assert "Try the built-in demo: who broke production?" in screen_text(app)
            box = app.screen.query_one("#p-found", OptionList)
            box.focus()
            box.highlighted = 0
            await press(pilot, "enter")
            await wait_for_text(app, pilot, "git blame says it was Lina")
            await press(pilot, "5")
            await wait_for_text(app, pilot, "Omar    replicaCount  5 -> 2")

    run(scenario)
    assert session.recent == []


def test_another_key_only_closes_the_case():
    shop = demo.folder()

    options = make_options(chart=shop, files=(str(shop / "prod.yaml"),))

    async def scenario():
        async with plain_app(options) as (app, pilot):
            await wait_for_text(app, pilot, "the case")
            await press(pilot, "2")
            assert app.screen.current == "values"
            assert "the case" not in screen_text(app)

    run(scenario)
