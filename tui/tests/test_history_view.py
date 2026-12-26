"""The History view: which Git commits changed a value, seen in the app."""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path

import pytest
from helpers import (
    command,
    main_screen,
    make_options,
    press,
    run,
    screen_text,
    select,
    unwrapped,
    wait_for_text,
)

from valuetrace_tui.cli import main as tui_main
from valuetrace_tui.core import background, history
from valuetrace_tui.core.config import SetOption
from valuetrace_tui.core.engine_api import path_text


def commit(folder: Path, author: str, subject: str, files: dict[str, str]) -> None:
    for name, text in files.items():
        (folder / name).write_text(text)
    git = ["git", "-C", str(folder), "-c", f"user.name={author}", "-c", "user.email=a@example.test"]
    git += ["-c", "commit.gpgSign=false", "-c", "init.defaultBranch=main"]
    for words in (["init", "-q"], ["add", "-A"], ["commit", "-qm", subject]):
        subprocess.run([*git, *words], check=True, capture_output=True, timeout=30)


@pytest.fixture
def shop(tmp_path) -> Path:
    folder = tmp_path / "shop"
    folder.mkdir()
    chart = "apiVersion: v2\nname: shop\nversion: 1.0.0\n"
    defaults = "replicas: 1\nimage: {tag: one, name: web}\npassword: canary-old\n"
    commit(
        folder,
        "Sara",
        "Add the shop",
        {"Chart.yaml": chart, "values.yaml": defaults, "prod.yaml": "replicas: 5\n"},
    )
    commit(folder, "Omar", "Clean up", {"prod.yaml": "image: {tag: two}\n"})
    commit(
        folder,
        "Lina",
        "New password",
        {"values.yaml": defaults.replace("canary-old", "canary-new")},
    )
    return folder


def options(folder: Path, **more):
    return make_options(chart=folder, files=(str(folder / "prod.yaml"),), **more)


def rows(app) -> list[tuple[str, ...]]:
    return [tuple(cell.plain for cell in row) for row in app.screen.query_one("#hist-table").items]


async def open_history(app, pilot) -> None:
    await press(pilot, "5")
    await wait_for_text(app, pilot, "New password")


def test_the_list_and_the_reason(shop):
    async def scenario():
        async with main_screen(options(shop)) as (app, pilot):
            await open_history(app, pilot)
            assert [(author, what) for _, author, what in rows(app)] == [
                ("Lina", "password  <redacted> (changed)"),
                ("Omar", "image.tag and 1 more"),
                ("Sara", "first version, 4 values"),
            ]
            await press(pilot, "down")
            text = unwrapped(screen_text(app))
            assert "Clean up" in text and "Changed 2 values" in text
            assert "prod.yaml:1 sets it now, instead of the chart's default" in text
            await press(pilot, "tab", "down")
            text = unwrapped(screen_text(app))
            assert "prod.yaml no longer sets it, so the chart's default is used" in text
            assert "Before 5 prod.yaml:1" in text and "After 1 values.yaml:1" in text
            await press(pilot, "enter")  # the value as it is now
            assert app.screen.current == "values"
            assert app.screen.query_one("#values").shown == ("replicas",)
            await press(pilot, "escape")
            assert app.screen.current == "history"

    run(scenario)


def test_h_follows_one_value_from_any_view(shop):
    async def scenario():
        async with main_screen(options(shop)) as (app, pilot):
            await select(app, pilot, "replicas")
            await press(pilot, "h")
            await wait_for_text(app, pilot, "History of replicas, 2")
            assert [what for *_, what in rows(app)] == ["5 -> 1", "5"]
            await press(pilot, "escape")
            assert app.screen.current == "values"
            await press(pilot, "5")  # its number shows every value again
            assert len(rows(app)) == 3
            await press(pilot, "tab", "h")  # on a value of a commit
            assert "History of password, 2" in screen_text(app)
            await press(pilot, "escape", "escape")
            assert len(rows(app)) == 3 and app.screen.current == "history"
            await press(pilot, "6", "h")
            await wait_for_text(app, pilot, "Select a value first")

    run(scenario)


def test_the_commands_history_and_value(shop):
    async def scenario():
        async with main_screen(options(shop)) as (app, pilot):
            await command(app, pilot, "history image")
            await wait_for_text(app, pilot, "History of image, 2")
            assert rows(app)[0][2] == 'image.tag  "one" -> "two"'
            await command(app, pilot, "value image.tag")
            assert app.screen.current == "values"
            await command(app, pilot, "history")
            assert app.screen.current == "history" and len(rows(app)) == 3
            await command(app, pilot, "history no.such.key.zzz")
            assert "No value matches" in screen_text(app)

    run(scenario)


def test_the_filter_finds_people_messages_and_values(shop):
    async def scenario():
        async with main_screen(options(shop)) as (app, pilot):
            await open_history(app, pilot)
            for text, authors in (
                ("omar", ["Omar"]),
                ("ADD THE", ["Sara"]),
                ("tag", ["Omar", "Sara"]),
            ):
                keys = ["space" if letter == " " else letter for letter in text]
                await press(pilot, "slash", *keys, "enter")
                assert [author for _, author, _ in rows(app)] == authors
                await press(pilot, "escape")
                assert len(rows(app)) == 3
            # A secret cannot be found by typing it.
            await press(pilot, "slash", *"canary-old", "enter")
            assert rows(app) == [] and "Nothing matches" in screen_text(app)

    run(scenario)


def test_secrets_never_reach_the_screen(shop):
    async def scenario():
        async with main_screen(options(shop)) as (app, pilot):
            await open_history(app, pilot)
            for key in ("tab", "tab", "down", "down", "tab", "down", "down", "down"):
                assert "canary" not in screen_text(app)
                await press(pilot, key, wait=0.1)
            assert "canary" not in screen_text(app)

    run(scenario)


def test_changes_that_are_not_committed(shop):
    (shop / "prod.yaml").write_text("replicas: 9\nimage: {tag: two}\n")

    async def scenario():
        async with main_screen(options(shop)) as (app, pilot):
            await press(pilot, "5")
            await wait_for_text(app, pilot, "Not committed yet")
            assert rows(app)[0] == ("now", "not committed", "replicas  1 -> 9")

    run(scenario)


def test_set_options_are_part_of_the_setup(shop):
    async def scenario():
        opts = options(shop, sets=(SetOption("set", "replicas=3"),))
        async with main_screen(opts) as (app, pilot):
            await select(app, pilot, "replicas")
            await press(pilot, "h")
            await wait_for_text(app, pilot, "History of replicas, 1")
            assert rows(app)[0][2] == "3"

    run(scenario)


def test_a_chart_without_git_says_so(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    (tmp_path / "Chart.yaml").write_text("apiVersion: v2\nname: plain\nversion: 1.0.0\n")
    (tmp_path / "values.yaml").write_text("a: 1\n")

    async def scenario():
        async with main_screen(make_options(chart=tmp_path, files=())) as (app, pilot):
            await press(pilot, "5")
            await wait_for_text(app, pilot, "history reads")
            assert "is not in a Git repository" in unwrapped(screen_text(app))
            await press(pilot, "enter", "tab", "slash", "x", "enter", "escape", "1")
            assert app.screen.current == "values"

    run(scenario)


def test_git_is_read_only_when_somebody_looks_and_only_once(shop, monkeypatch):
    calls = []
    real = history.load
    monkeypatch.setattr(history, "load", lambda *a: calls.append(1) or real(*a))

    async def scenario():
        async with main_screen(options(shop)) as (app, pilot):
            await press(pilot, "2", "3", "4", "1")
            assert calls == []
            await open_history(app, pilot)
            await press(pilot, "1", "5", "1", "h")
            assert calls == [1]

    run(scenario)


def test_h_on_a_list_item_and_on_a_copy_of_global(shop):
    """Neither is among the values that are read together, so each is read alone."""
    sub = "apiVersion: v2\nname: db\nversion: 1.0.0\n"
    (shop / "charts/db").mkdir(parents=True)
    base = "global: {region: eu}\nhosts: [{name: a}, {name: b}]\n"
    files = {"charts/db/Chart.yaml": sub, "charts/db/values.yaml": "size: 1\n"}
    commit(shop, "Sam", "Lists", {**files, "values.yaml": base})
    commit(
        shop, "Eva", "Edit", {"values.yaml": base.replace("eu", "us").replace("name: b", "name: c")}
    )

    async def scenario():
        async with main_screen(options(shop)) as (app, pilot):
            for name, expected in (
                ("hosts[1].name", '"b" -> "c"'),
                ("db.global.region", '"eu" -> "us"'),
            ):
                await command(app, pilot, f"history {name}")
                await wait_for_text(app, pilot, f"History of {name}, 2")
                assert rows(app)[0][1:] == ("Eva", expected)
            await press(pilot, "5")
            await wait_for_text(app, pilot, "History 5")
            assert "db.global.region" not in screen_text(app)

    run(scenario)


@pytest.mark.parametrize("size", [(80, 24), (60, 14)])
def test_the_reason_can_be_read_on_a_small_screen(shop, size):
    many = "".join(f"value{n}: {n}\n" for n in range(40))
    commit(shop, "Sam", "Many", {"prod.yaml": many})

    async def scenario():
        async with main_screen(options(shop), size=size) as (app, pilot):
            assert "6 Help" in screen_text(app).splitlines()[1]
            await press(pilot, "5")
            await wait_for_text(app, pilot, "History 4")
            seen = ""
            await press(pilot, "tab", *["down"] * 20)  # value 20 or so of 42
            chosen = path_text(app.screen.query_one("#history").selected_path())
            await press(pilot, "tab")
            for _ in range(30):
                seen += unwrapped(screen_text(app)) + "\n"
                await press(pilot, "down", wait=0.02)
            assert chosen.startswith("value") and chosen in seen
            assert "sets it now" in seen
            await press(pilot, "tab")
            assert app.focused.id == "hist-table"

    run(scenario)


def test_quitting_ends_a_long_search(shop, monkeypatch):
    started, ended = threading.Event(), threading.Event()

    def slow(request, stopped):
        started.set()
        while not stopped():
            ended.wait(0.02)
        ended.set()
        raise history.eng.ValueTraceError("stopped")

    monkeypatch.setattr(history.eng, "read_history", slow)

    async def scenario():
        async with main_screen(options(shop)) as (app, pilot):
            await press(pilot, "5")
            assert started.wait(5) and "One moment" in screen_text(app)
            await press(pilot, "q")

    try:
        run(scenario)
        assert ended.wait(5)
    finally:
        background.stop_all()


def test_an_unexpected_error_shows_no_details(shop, monkeypatch):
    def broken(request, stopped):
        raise RuntimeError("canary")

    monkeypatch.setattr(history.eng, "read_history", broken)

    async def scenario():
        async with main_screen(options(shop)) as (app, pilot):
            await press(pilot, "5")
            text = await wait_for_text(app, pilot, "could not be read")
            assert "canary" not in text

    run(scenario)


def test_two_files_with_the_same_name_can_be_told_apart(shop):
    (shop / "eu").mkdir()
    commit(shop, "Sam", "Europe", {"eu/prod.yaml": "replicas: 7\n"})

    async def scenario():
        files = (str(shop / "prod.yaml"), str(shop / "eu/prod.yaml"))
        async with main_screen(make_options(chart=shop, files=files)) as (app, pilot):
            await select(app, pilot, "replicas")
            await press(pilot, "h")
            await wait_for_text(app, pilot, "History of replicas")
            assert "eu/prod.yaml:1 sets it now" in unwrapped(screen_text(app))

    run(scenario)


def test_vt_history_is_the_engines_command(shop, monkeypatch, capsys):
    from helm_valuetrace.cli import main as engine_main

    monkeypatch.chdir(shop)
    words = ["history", "replicas", "-f", "prod.yaml", "--helm-major-version", "4"]
    assert tui_main(words) == 0
    ours = capsys.readouterr().out
    assert engine_main(words) == 0
    assert capsys.readouterr().out == ours and "5 -> 1" in ours
    assert tui_main(["history", "nope", "--helm-major-version", "4"]) == 1
    assert "No commit has a value named 'nope'" in capsys.readouterr().err
