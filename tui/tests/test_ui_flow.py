"""Keyboard-driven end-to-end tests of the TUI against the real ValueTrace engine."""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

import pytest
from conftest import SECRETS
from helpers import (
    DEMO,
    SIZE,
    command,
    main_screen,
    make_options,
    plain_app,
    press,
    run,
    screen_text,
    select,
    settle,
    unwrapped,
    used_colors,
    wait_for,
    wait_for_text,
)
from textual.widgets import DataTable, Input, Static

from valuetrace_tui.core.config import SetOption
from valuetrace_tui.core.engine_api import path_text
from valuetrace_tui.core.helm import HelmInfo
from valuetrace_tui.core.session import SessionStore
from valuetrace_tui.ui import keys as keymap
from valuetrace_tui.ui.app import LaunchOptions, ValueTraceApp
from valuetrace_tui.ui.views import UnusedView, ValuesView
from valuetrace_tui.ui.widgets import SourceLines, ValueTree

CHART = str(DEMO / "chart")


# ----------------------------------------------------------------------------- startup
def test_startup_shows_project_selection():
    async def scenario():
        async with plain_app() as (app, _pilot):
            assert type(app.screen).__name__ == "ProjectScreen"
            text = screen_text(app)
            assert "choose your Helm chart" in text
            assert app.screen.query_one("#p-path", Input).has_focus
            assert "Recent projects" not in text  # nothing saved yet

    run(scenario)


def test_project_validation_messages():
    async def scenario():
        async with plain_app() as (app, pilot):
            box = app.screen.query_one("#p-path", Input)

            async def status(path: str) -> str:
                box.value = path
                await settle(pilot)
                return str(app.screen.query_one("#p-status", Static).render())

            assert "does not exist" in await status("/definitely/not/here")
            assert "not a Helm chart" in await status(str(DEMO))
            assert "Not a directory" in await status(str(DEMO / "staging.yaml"))
            assert "OK: chart demo-app 1.4.0" in await status(CHART)
            assert "Enter a path" in await status("")

    run(scenario)


def test_enter_on_invalid_path_does_not_proceed():
    async def scenario():
        async with plain_app() as (app, pilot):
            app.screen.query_one("#p-path", Input).value = str(DEMO)
            await press(pilot, "enter")
            assert type(app.screen).__name__ == "ProjectScreen"

    run(scenario)


def test_enter_on_valid_chart_opens_file_selection():
    async def scenario():
        async with plain_app() as (app, pilot):
            app.screen.query_one("#p-path", Input).value = CHART
            await press(pilot, "enter")
            assert type(app.screen).__name__ == "ConfigScreen"
            assert "demo-app 1.4.0" in screen_text(app)

    run(scenario)


def test_chart_argument_goes_to_file_selection_and_esc_returns():
    async def scenario():
        async with plain_app(make_options(files=(), autorun=False)) as (app, pilot):
            assert type(app.screen).__name__ == "ConfigScreen"
            await press(pilot, "escape")
            assert type(app.screen).__name__ == "ProjectScreen"

    run(scenario)


def test_invalid_chart_argument_shows_error_but_stays_usable():
    async def scenario():
        opts = make_options(chart=DEMO, files=(), autorun=False)
        async with plain_app(opts) as (app, _pilot):
            assert type(app.screen).__name__ == "ProjectScreen"

    run(scenario)


# ----------------------------------------------------------------------------- file selection
class TestConfigScreen:
    @staticmethod
    def rows(app) -> list[str]:
        table = app.screen.query_one("#c-sel", DataTable)
        # row text as "#|kind|source" (kind and source kept in this order)
        return ["|".join(str(c) for c in table.get_row_at(i)) for i in range(table.row_count)]

    def test_prefilled_order_and_precedence_note(self):
        async def scenario():
            opts = make_options(autorun=False, sets=(SetOption("set", "image.tag=v9"),))
            async with plain_app(opts) as (app, _pilot):
                rows = self.rows(app)
                assert [r.split("|")[2].split("/")[-1] for r in rows] == [
                    "chart defaults (values.yaml)  (fixed, lowest)",
                    "staging.yaml",
                    "production.yaml",
                    "image.tag=v9",
                ]
                assert "lowest to highest precedence" in screen_text(app)

        run(scenario)

    def test_add_validate_reorder_remove_files(self):
        async def scenario():
            opts = make_options(files=(), autorun=False)
            async with plain_app(opts) as (app, pilot):
                box = app.screen.query_one("#c-add", Input)
                msg = lambda: str(app.screen.query_one("#c-msg", Static).render())  # noqa: E731

                box.value = str(DEMO / "staging.yaml")
                await press(pilot, "enter")
                box.value = str(DEMO / "production.yaml")
                await press(pilot, "enter")
                assert [r.split("|")[2].split("/")[-1] for r in self.rows(app)][1:] == [
                    "staging.yaml",
                    "production.yaml",
                ]
                assert "position 3" in msg()

                box.value = str(DEMO / "does-not-exist.yaml")
                await press(pilot, "enter")
                assert "not found" in msg() and len(self.rows(app)) == 3

                bad = Path(app.screen.chart.path) / "values.schema.json"
                box.value = str(bad)  # valid JSON mapping, so accepted: user must be able to
                await press(pilot, "enter")  # add any mapping file explicitly
                assert len(self.rows(app)) == 4
                table = app.screen.query_one("#c-sel", DataTable)
                table.focus()
                table.move_cursor(row=0)
                await press(pilot, "d")  # chart defaults are locked
                assert "cannot be removed" in msg() and len(self.rows(app)) == 4
                table.move_cursor(row=3)  # the extra mapping file added last
                await press(pilot, "d")
                assert msg() == "Removed." and len(self.rows(app)) == 3

                table.move_cursor(row=2)  # production.yaml
                await press(pilot, "K")
                order = [r.split("|")[2].split("/")[-1] for r in self.rows(app)][1:]
                assert order == ["production.yaml", "staging.yaml"]
                await press(pilot, "K")  # already the first file: says so
                assert "already at the end" in msg()
                await press(pilot, "J")
                order = [r.split("|")[2].split("/")[-1] for r in self.rows(app)][1:]
                assert order == ["staging.yaml", "production.yaml"]
                app.screen.query_one("#c-tree").focus()
                await press(pilot, "d")  # the list is not in use: says what to do
                assert "press Tab" in msg() and len(self.rows(app)) == 3

        run(scenario)

    def test_set_options_validated_and_secrets_masked_in_list(self):
        async def scenario():
            opts = make_options(files=(), autorun=False)
            async with plain_app(opts) as (app, pilot):
                box = app.screen.query_one("#c-add", Input)
                msg = lambda: str(app.screen.query_one("#c-msg", Static).render())  # noqa: E731
                for text in (
                    "--set image.tag=v2",
                    '--set-json ports=[{"x":1}]',
                    "--set auth.token=hunter2-SECRET",
                ):
                    box.value = text
                    await press(pilot, "enter")
                text = screen_text(app)
                assert "hunter2-SECRET" not in text
                assert "auth.token=<redacted>" in text
                assert "image.tag=v2" in text

                box.value = "--set novalue"
                await press(pilot, "enter")
                assert "KEY=VALUE" in msg()
                box.value = "--set-json a={bad"
                await press(pilot, "enter")
                assert "JSON" in msg() or "json" in msg()
                box.value = "--bogus a=1"
                await press(pilot, "enter")
                assert "Unknown option" in msg()
                assert len(self.rows(app)) == 4

        run(scenario)

    def test_set_rows_follow_engines_fixed_order(self):
        async def scenario():
            opts = make_options(files=(), autorun=False)
            async with plain_app(opts) as (app, pilot):
                box = app.screen.query_one("#c-add", Input)
                for text in ("--set-literal a=1", "--set b=2", "--set-json c={}"):
                    box.value = text
                    await press(pilot, "enter")
                kinds = [r.split("|")[1] for r in self.rows(app)][1:]
                assert kinds == ["--set-json", "--set", "--set-literal"]

        run(scenario)

    def test_analysis_failure_is_shown_and_user_can_fix_it(self, tmp_path):
        async def scenario():
            bad = tmp_path / "bad.yaml"
            bad.write_text("a: [oops\n")
            opts = make_options(files=(str(bad),), autorun=False)
            async with plain_app(opts) as (app, pilot):
                await press(pilot, "ctrl+r", wait=1.0)
                assert type(app.screen).__name__ == "ConfigScreen"
                assert "Cannot parse YAML" in screen_text(app)
                app.screen.files.clear()
                app.screen._refresh()
                await press(pilot, "ctrl+r", wait=0.5)
                await wait_for(app, pilot, "MainScreen")

        run(scenario)

    def test_session_restores_previous_file_order(self, tmp_path):
        async def scenario():
            session = SessionStore(tmp_path / "s.json")
            opts = make_options(files=("production.yaml", "staging.yaml"))
            async with main_screen(opts, session=session) as (app, pilot):
                pass
            again = SessionStore(tmp_path / "s.json")
            async with plain_app(
                make_options(files=(), autorun=False, chart=DEMO / "chart"), session=again
            ) as (app, _pilot):
                names = [r.split("|")[2].split("/")[-1] for r in self.rows(app)][1:]
                assert names == ["production.yaml", "staging.yaml"]
                assert "Restored previous file order" in screen_text(app)

        run(scenario)

    def test_set_values_are_never_saved_to_session(self, tmp_path):
        async def scenario():
            path = tmp_path / "s.json"
            opts = make_options(sets=(SetOption("set", "credentials.password=session-leak-check"),))
            session = SessionStore(path)
            session.mark_tour_seen()  # the first-run tour would cover the screen (and race)
            async with main_screen(opts, session=session):
                pass
            assert "session-leak-check" not in path.read_text()

        run(scenario)


# ----------------------------------------------------------------------------- the frame
def test_the_six_views_open_by_number():
    async def scenario():
        async with main_screen() as (app, pilot):
            for i, name in enumerate(keymap.AREAS, 1):
                await press(pilot, str(i))
                assert app.screen.current == name
                lines = screen_text(app).splitlines()
                assert f"{i} {keymap.AREA_TITLES[name]}" in lines[1]
                assert keymap.AREA_TITLES[name] in lines[2]  # the title of the list

    run(scenario)


def test_header_names_the_chart_sources_and_problems():
    async def scenario():
        opts = make_options(files=("staging.yaml", "local-debug.yaml"))
        async with main_screen(opts) as (app, _pilot):
            first = screen_text(app).splitlines()[0]
            for part in ("demo-app 1.4.0", "4 sources", "2 errors", "2 warnings", "Helm v4.test"):
                assert part in first, part
        async with main_screen() as (app, _pilot):
            assert "no problems" in screen_text(app).splitlines()[0]

    run(scenario)


def test_bottom_bar_is_always_visible_and_fits_80_columns():
    async def scenario():
        async with main_screen(size=(80, 24)) as (app, pilot):
            for key in "123456":
                await press(pilot, key)
                last = screen_text(app).splitlines()[-1]
                assert "q quit" in last and "esc back" in last, last
            await command(app, pilot, "compare")
            assert "q quit" in screen_text(app).splitlines()[-1]

    run(scenario)


def test_tab_moves_between_list_and_details():
    async def scenario():
        async with main_screen() as (app, pilot):
            for key, left, right in (
                ("1", "val-table", "val-history"),
                ("3", "pr-table", None),
                ("4", "src-layers", "src-text"),
                ("6", "help-list", None),
            ):
                await press(pilot, key)
                assert app.focused.id == left
                await press(pilot, "tab")
                assert app.focused.id == right
                await press(pilot, "shift+tab")
                assert app.focused.id == left

    run(scenario)


def test_question_mark_opens_help_and_esc_returns():
    async def scenario():
        async with main_screen() as (app, pilot):
            await press(pilot, "3", "question_mark")
            assert app.screen.current == "help"
            text = screen_text(app)
            assert "Switch view" in text and "Which value wins" in text
            await press(pilot, "escape")
            assert app.screen.current == "problems"
            await press(pilot, "question_mark", "question_mark")  # a second time closes it
            assert app.screen.current == "problems"
            await press(pilot, "6", "question_mark", "question_mark", "question_mark")
            assert app.screen.current == "values"  # never leaves the analysis

    run(scenario)


@pytest.mark.parametrize("view", ["1", "2", "3", "6"])
def test_enter_also_works_from_the_details(view):
    async def scenario():
        opts = make_options(files=("staging.yaml", "local-debug.yaml"))
        async with main_screen(opts) as (app, pilot):
            await press(pilot, view, "tab")
            before = (screen_text(app), app.focused)
            await press(pilot, "enter")
            assert (screen_text(app), app.focused) != before

    run(scenario)


def test_q_quits():
    async def scenario():
        app = ValueTraceApp(make_options())
        async with app.run_test(notifications=True, size=SIZE) as pilot:
            await wait_for(app, pilot, "MainScreen")
            await pilot.press("q")
            await pilot.pause(0.3)
        assert app.return_code in (0, None)

    run(scenario)


def test_esc_goes_back_one_step_and_twice_leaves():
    async def scenario():
        async with main_screen() as (app, pilot):
            await select(app, pilot, "image.tag")
            await press(pilot, "enter")
            assert app.screen.current == "sources"
            await press(pilot, "escape")
            assert app.screen.current == "values"
            await press(pilot, "tab", "escape")  # out of the details first
            assert app.focused.id == "val-table"
            await press(pilot, "escape")  # nothing left to undo: warns only
            assert type(app.screen).__name__ == "MainScreen"
            await press(pilot, "escape")
            assert type(app.screen).__name__ == "ConfigScreen"

    run(scenario)


# ----------------------------------------------------------------------------- every key
def _pressable(key: str) -> list[str]:
    """Turn the words of the key table into the keys a test can press."""
    names = {
        "1 - 6": ["1", "2", "3", "4", "5", "6"],
        "Right / Left": ["right", "left"],
        "/": ["slash"],
        ":": ["colon"],
        "?": ["question_mark"],
        "*": ["asterisk"],
        "Esc": ["escape"],
    }
    return names.get(key, [key.lower()])


def _documented(view: str) -> set[str]:
    pairs = keymap.GLOBAL + keymap.VIEW_KEYS.get(view, [])
    return {k for key, _ in pairs for k in _pressable(key)}


@pytest.mark.parametrize("view", [*keymap.AREAS, "compare"])
def test_every_key_does_something_you_can_see(view):
    """Rule 3: every key changes the screen, opens something, or says why it cannot."""

    def state(app):
        return screen_text(app), app.screen, app.focused, len(app._notifications)

    async def scenario():
        opts = make_options(files=("staging.yaml", "local-debug.yaml"))
        async with main_screen(opts) as (app, pilot):
            main = app.screen
            values = main.query_one("#values", ValuesView)
            for key in sorted(_documented(view) - {"q"}):
                if app.screen is not main:  # close what the last key opened
                    await press(pilot, "escape")
                assert app.screen is main
                # start somewhere else, so that the number of this view also moves
                main.action_goto("problems" if view == "values" else "values")
                await settle(pilot, 0.1)
                if key not in "123456":
                    main.action_goto(view)
                    await settle(pilot)
                elif keymap.AREAS[int(key) - 1] == main.current:
                    continue
                if view == "values":
                    tree_key = key in ("right", "left", "asterisk", "c")
                    if values.tree_mode != tree_key:
                        await press(pilot, "t")
                    if tree_key:
                        tree = main.query_one(ValueTree)
                        tree.action_collapse_everything()
                        await press(pilot, "home", *["down"] * 6)
                        if key in ("left", "c"):
                            await press(pilot, "right")
                before = state(app)
                await press(pilot, key)
                assert state(app) != before, f"{key} did nothing in {view}"

    run(scenario)


def test_the_key_table_lists_exactly_the_keys_that_work():
    from valuetrace_tui.ui import main_screen as ms
    from valuetrace_tui.ui import views

    def bound(cls) -> set[str]:
        return {k for b in cls.__dict__.get("BINDINGS", []) for k in b.key.split(",")}

    common = {k for key, _ in keymap.GLOBAL for k in _pressable(key)} | {"shift+tab"}
    assert bound(ms.MainScreen) | {"enter"} == common
    tree = bound(ValueTree)
    for name, cls in (
        ("values", views.ValuesView),
        ("problems", views.ProblemsView),
        ("compare", views.CompareView),
    ):
        listed = {k for key, _ in keymap.VIEW_KEYS[name] for k in _pressable(key)}
        assert bound(cls) | (tree if name == "values" else set()) == listed, name


# ----------------------------------------------------------------------------- whole screens
# Not History: it shows this repository's own commits (test_history_view.py tests it).
@pytest.mark.parametrize("view", [*(a for a in keymap.AREAS if a != "history"), "compare"])
@pytest.mark.parametrize("size", [(80, 24), (120, 30)])
def test_screen_looks_exactly_like_the_saved_one(view, size, monkeypatch):
    """One saved screen per view. After an intended change:
    VALUETRACE_UPDATE_SCREENS=1 pytest -k saved_one, then read the changed files."""
    from valuetrace_tui.core import usage

    def report(a):
        paths = {path_text(p): p for p in a.leaf_paths}
        verdict = dict.fromkeys(a.leaf_paths, usage.USED)
        verdict[paths["legacyMode"]] = usage.UNUSED
        verdict[paths["imaage.pullPolicy"]] = usage.UNUSED
        verdict[paths["service.port"]] = usage.UNSURE
        return usage.UsageReport(True, verdict=verdict)

    monkeypatch.setattr(usage, "get_usage", report)
    monkeypatch.chdir(DEMO)
    saved = Path(__file__).parent / "screens" / f"{view}-{size[0]}x{size[1]}.txt"

    async def scenario():
        opts = make_options(files=("staging.yaml", "local-debug.yaml"))
        async with main_screen(opts, size=size) as (app, pilot):
            await command(app, pilot, view)
            await settle(pilot, 0.6)
            if view == "values":
                await select(app, pilot, "image.tag")
            now = screen_text(app) + "\n"
        if os.environ.get("VALUETRACE_UPDATE_SCREENS"):
            saved.parent.mkdir(exist_ok=True)
            saved.write_text(now, encoding="utf-8")
        assert now == saved.read_text(encoding="utf-8")

    run(scenario)


# ----------------------------------------------------------------------------- values
def test_details_show_value_place_and_history():
    async def scenario():
        opts = make_options(sets=(SetOption("set", "image.tag=v9"),))
        async with main_screen(opts) as (app, pilot):
            await select(app, pilot, "image.tag")
            text = screen_text(app)
            for part in ('"v9"', "(string)", "--set[1]", "chart values:4", '"2.1.0"'):
                assert part in text, part
            for part in ("staging.yaml:3", '"2.3.0"', "production.yaml:3", '"2.4.1"'):
                assert part in text, part
            winner = [ln for ln in text.splitlines() if "> --set[1]" in ln]
            assert len(winner) == 1 and '"v9"' in winner[0]
            assert "Later files beat earlier ones, and --set beats every file." in unwrapped(text)
            await select(app, pilot, "replicaCount")
            assert "(integer)" in screen_text(app)

    run(scenario)


def test_secret_history_hides_every_value_but_keeps_the_places():
    async def scenario():
        opts = make_options(sets=(SetOption("set", "credentials.password=cli-secret-777"),))
        async with main_screen(opts) as (app, pilot):
            await select(app, pilot, "credentials.password")
            text = screen_text(app)
            for secret in (*SECRETS, "cli-secret-777"):
                assert secret not in text
            assert text.count("<redacted>") >= 5
            assert "--set[1]" in text and "production.yaml:15" in text

    run(scenario)


def test_enter_opens_the_file_at_the_line():
    async def scenario():
        async with main_screen() as (app, pilot):
            await select(app, pilot, "image.tag")
            await press(pilot, "enter")
            assert app.screen.current == "sources"
            assert app.screen.query_one(SourceLines).cursor_location[0] == 2  # line 3
            text = screen_text(app)
            assert "production.yaml" in text and "This line wins." in text
            await press(pilot, "escape")
            assert app.screen.current == "values" and "image.tag" in screen_text(app)

    run(scenario)


def test_history_opens_a_replaced_entry_in_its_own_file():
    async def scenario():
        async with main_screen() as (app, pilot):
            await select(app, pilot, "image.tag")
            await press(pilot, "tab", "up", "enter")  # from production.yaml up to staging.yaml
            assert app.screen.current == "sources"
            assert app.screen.query_one(SourceLines).cursor_location[0] == 2
            text = screen_text(app)
            assert "Source 3 of 4" in text and "Replaced by production.yaml:3." in text

    run(scenario)


def test_a_set_option_has_no_file_to_open():
    async def scenario():
        opts = make_options(sets=(SetOption("set", "image.tag=v9"),))
        async with main_screen(opts) as (app, pilot):
            await select(app, pilot, "image.tag")
            await press(pilot, "enter")
            assert app.screen.current == "values"
            assert "This value comes from the command line" in screen_text(app)

    run(scenario)


def test_f_shows_changed_added_secret_and_problem_values():
    async def scenario():
        opts = make_options(files=("staging.yaml", "local-debug.yaml"))
        async with main_screen(opts) as (app, pilot):

            def names():
                return [r.name for r in app.screen.query_one("#values", ValuesView).rows]

            assert "Values 23 " in screen_text(app) and len(names()) == 23
            await press(pilot, "f")
            assert ", changed" in screen_text(app)
            assert "replicaCount" in names() and "annotations" not in names()
            await press(pilot, "f")
            assert ", added" in screen_text(app) and names() == ["imaage.pullPolicy"]
            await press(pilot, "f")
            assert ", secret" in screen_text(app) and "replicaCount" not in names()
            await press(pilot, "f")
            assert ", problems" in screen_text(app)
            assert names() == ["imaage.pullPolicy", "replicaCount"]
            await press(pilot, "escape")  # Esc clears it
            assert len(names()) == 23

    run(scenario)


def test_filter_works_while_typing_and_esc_clears_it():
    async def scenario():
        async with main_screen() as (app, pilot):
            await press(pilot, "slash", *"pullpol")
            view = app.screen_stack[-2].query_one("#values", ValuesView)
            assert [r.name for r in view.rows] == ["image.pullPolicy"]
            await press(pilot, "enter")
            assert 'Values 1 of 21, "pullpol"' in screen_text(app)
            await press(pilot, "escape")
            assert "Values 21 " in screen_text(app)
            await press(pilot, "slash", *"zzzz")
            await press(pilot, "enter")
            assert "Nothing matches" in screen_text(app)
            await press(pilot, "enter", "tab", "enter")  # harmless on an empty list
            assert app.screen.current == "values"

    run(scenario)


@pytest.mark.parametrize("key, table", [("1", "val"), ("2", "un"), ("3", "pr")])
def test_a_canceled_filter_is_removed(key, table):
    async def scenario():
        async with main_screen() as (app, pilot):
            await press(pilot, key, "slash", *"zzzz", "escape")
            assert type(app.screen).__name__ == "MainScreen"
            assert "zzzz" not in screen_text(app)
            assert app.focused.id == f"{table}-table"

    run(scenario)


def test_long_cells_are_shortened_so_that_the_state_stays_visible():
    async def scenario():
        opts = make_options(files=("staging.yaml", "local-debug.yaml"))
        async with main_screen(opts, size=(80, 24)) as (app, _pilot):
            rows = [ln for ln in screen_text(app).splitlines() if "imeoutSeconds" in ln]
            assert len(rows) == 1 and "featur…imeoutSeconds" in rows[0] and "default" in rows[0]

    run(scenario)


# ----------------------------------------------------------------------------- the tree
async def open_tree(app, pilot) -> ValueTree:
    await command(app, pilot, "values")
    if not app.screen.query_one("#values", ValuesView).tree_mode:
        await press(pilot, "t")
    return app.screen.query_one(ValueTree)


def test_tree_opens_closes_and_shows_types():
    async def scenario():
        async with main_screen() as (app, pilot):
            tree = await open_tree(app, pilot)
            text = screen_text(app)
            assert "replicaCount: 4" in text and "image  {3 keys}" in text
            assert "auth: <redacted>" in text
            await press(pilot, *["down"] * 6)
            assert tree.cursor_node.data.path == ("image",)
            await press(pilot, "right")
            text = screen_text(app)
            assert 'tag: "2.4.1"' in text and 'pullPolicy: "IfNotPresent"' in text
            await press(pilot, "right")  # already open: go to the first child
            assert tree.cursor_node.data.path == ("image", "pullPolicy")
            await press(pilot, "left")  # on a value: back to its parent
            assert tree.cursor_node.data.path == ("image",)
            await press(pilot, "left")
            assert 'tag: "2.4.1"' not in screen_text(app)
            await press(pilot, "space")
            assert 'tag: "2.4.1"' in screen_text(app)
            await press(pilot, "c")
            assert 'tag: "2.4.1"' not in screen_text(app)

    run(scenario)


def test_tree_search_finds_nested_names_and_shown_values():
    async def scenario():
        async with main_screen() as (app, pilot):
            tree = await open_tree(app, pilot)
            await press(pilot, "slash", *"tag")
            assert type(app.screen).__name__ == "PathPicker" and "image.tag" in screen_text(app)
            await press(pilot, "enter")
            assert tree.cursor_node.data.path == ("image", "tag")
            assert "production.yaml:3" in screen_text(app)  # the details follow
            await press(pilot, "slash", "equals_sign", *"LoadBalancer")
            assert "service.type" in screen_text(app)
            await press(pilot, "escape")
            await press(pilot, "enter")  # opens the file, like in the flat list
            assert app.screen.current == "sources"

    run(scenario)


# ----------------------------------------------------------------------------- unused
def test_unused_lists_your_own_values_first(tmp_path):
    chart = tmp_path / "c"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text("aaa: old\nused: yes-it-is\nmine: x\n")
    (chart / "templates/cm.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: a}\ndata: {k: {{ .Values.used }}}\n"
    )
    (tmp_path / "my.yaml").write_text("mine: y\ntypo: z\n")

    async def scenario():
        opts = make_options(files=(str(tmp_path / "my.yaml"),), chart=chart)
        async with main_screen(opts) as (app, pilot):
            await press(pilot, "2")
            await wait_for_text(app, pilot, "Unused 3")
            view = app.screen.query_one(UnusedView)
            assert [r.name for r in view.rows] == ["mine", "typo", "aaa"]
            assert "No rendered field changed" in unwrapped(screen_text(app))
            await press(pilot, "enter")
            assert app.screen.current == "sources" and "my.yaml" in screen_text(app)

    run(scenario)


def test_unused_says_when_it_cannot_tell(monkeypatch):
    from valuetrace_tui.core import usage

    monkeypatch.setattr(
        usage, "get_usage", lambda a: usage.UsageReport(False, "helm binary not found")
    )

    async def scenario():
        async with main_screen() as (app, pilot):
            await press(pilot, "2")
            text = unwrapped(screen_text(app))
            assert "Cannot tell what is unused: helm binary not found" in text

    run(scenario)


# ----------------------------------------------------------------------------- problems
def test_problems_hide_notes_and_open_the_place():
    async def scenario():
        opts = make_options(files=("staging.yaml", "local-debug.yaml"))
        async with main_screen(opts) as (app, pilot):
            await press(pilot, "3")
            text = screen_text(app)
            assert "Problems 4 (11 notes hidden)" in text and "Overridden:" not in text
            await press(pilot, "enter")  # the root schema error belongs to no line
            assert app.screen.current == "problems"
            assert "does not come from one single line" in unwrapped(screen_text(app))
            await press(pilot, "down", "down", "down")
            text = unwrapped(screen_text(app))
            assert "Did you mean 'image.pullPolicy'?" in text and "Why it matters" in text
            await press(pilot, "enter")
            assert app.screen.current == "sources" and "local-debug.yaml" in screen_text(app)
            assert app.screen.query_one(SourceLines).cursor_location[0] == 5
            await press(pilot, "escape", "i")
            assert app.screen.current == "problems" and "Overridden:" in screen_text(app)

    run(scenario)


def test_problems_filter_and_empty_state():
    async def scenario():
        async with main_screen() as (app, pilot):
            await press(pilot, "3")
            assert "No errors or warnings." in screen_text(app)
            await press(pilot, "i", "slash", *"sensitive")
            await press(pilot, "enter")
            text = screen_text(app)
            assert "Sensitive value" in text and "Overridden:" not in text

    run(scenario)


# ----------------------------------------------------------------------------- sources
async def open_source_file(app, pilot, number: int) -> None:
    """Go to Sources and into the file with this number in the list."""
    await press(pilot, "4")
    app.screen.query_one("#src-layers", DataTable).move_cursor(row=number - 1)
    await settle(pilot)
    await press(pilot, "enter")


def test_sources_list_files_in_order_and_hide_secrets():
    async def scenario():
        async with main_screen() as (app, pilot):
            await press(pilot, "4")
            text = screen_text(app)
            order = ["subchart cache values", "chart values", "staging.yaml", "production.yaml"]
            assert [text.index(x) for x in order] == sorted(text.index(x) for x in order)
            await open_source_file(app, pilot, 4)
            text = screen_text(app)
            assert "Source 4 of 4" in text and "<redacted>" in text
            assert "production-password-XYZ" not in text and "prod-token-value-987" not in text
            app.screen.query_one(SourceLines).cursor_location = (2, 0)  # the image.tag line
            await settle(pilot)
            assert 'image.tag   final value "2.4.1"' in screen_text(app)
            await press(pilot, "enter")  # show that value
            assert app.screen.current == "values"
            assert app.screen.query_one("#values", ValuesView).shown == ("image", "tag")
            await press(pilot, "escape")
            assert app.screen.current == "sources"

    run(scenario)


def test_find_in_file_moves_to_the_text():
    async def scenario():
        async with main_screen() as (app, pilot):
            await open_source_file(app, pilot, 2)
            await press(pilot, "slash", *"legacymode")
            await press(pilot, "enter")
            lines = app.screen.query_one(SourceLines)
            assert "legacyMode" in lines.lines[lines.cursor]
            await press(pilot, "slash", *"not-in-this-file")
            await press(pilot, "enter")
            assert "This text is not in this file." in screen_text(app)

    run(scenario)


def test_find_in_file_cannot_reveal_a_secret():
    async def scenario():
        async with main_screen() as (app, pilot):
            await open_source_file(app, pilot, 4)
            await press(pilot, "slash", *"production-password")
            await press(pilot, "enter")
            assert "This text is not in this file." in screen_text(app)

    run(scenario)


def test_source_says_when_the_file_changed(tmp_path):
    async def scenario():
        f = tmp_path / "mine.yaml"
        f.write_text("replicaCount: 3\n")
        async with main_screen(make_options(files=(str(f),))) as (app, pilot):
            f.write_text("replicaCount: 3\nextra: 1\n")
            await open_source_file(app, pilot, 3)
            assert "File changed since analysis" in screen_text(app)

    run(scenario)


def test_a_set_option_shows_its_key_but_not_its_value():
    async def scenario():
        opts = make_options(sets=(SetOption("set", "credentials.password=cli-secret-777"),))
        async with main_screen(opts) as (app, pilot):
            await open_source_file(app, pilot, 5)
            text = screen_text(app)
            assert "command-line option --set[1]" in text and "credentials.password" in text
            assert "cli-secret-777" not in text

    run(scenario)


def test_sources_explain_subcharts(tmp_path):
    async def scenario():
        async with main_screen() as (app, pilot):
            await open_source_file(app, pilot, 1)
            assert "Subchart cache 0.3.0: on (cache.enabled = true)" in unwrapped(screen_text(app))
        opts = make_options(sets=(SetOption("set", "cache.enabled=false"),))
        async with main_screen(opts) as (app, pilot):
            await press(pilot, "4")
            assert "subchart cache (off)" in screen_text(app)
            await open_source_file(app, pilot, 5)
            assert "cache.enabled = false" in unwrapped(screen_text(app))
        (tmp_path / "Chart.yaml").write_text("apiVersion: v2\nname: plain\nversion: 1.0.0\n")
        (tmp_path / "values.yaml").write_text("a: 1\n")
        async with main_screen(make_options(files=(), chart=tmp_path)) as (app, pilot):
            await press(pilot, "4")
            assert "Sources 1" in screen_text(app) and "subchart" not in screen_text(app)

    run(scenario)


# ----------------------------------------------------------------------------- compare
def test_compare_starts_with_the_chart_defaults():
    async def scenario():
        async with main_screen() as (app, pilot):
            await command(app, pilot, "compare")
            text = await wait_for_text(app, pilot, "~10 modified")
            assert "Compare 13 with: Chart defaults only" in text and "+3 added" in text
            assert '"2.4.1"' in text and '"2.1.0"' in text and "image.repository" not in text
            await press(pilot, "u")
            assert "image.repository" in screen_text(app)
            await press(pilot, "u")
            assert "image.repository" not in screen_text(app)
            await press(pilot, "slash", *"ingress")
            await press(pilot, "enter")
            text = screen_text(app)
            assert "ingress.enabled" in text and "replicaCount" not in text

    run(scenario)


def test_compare_with_reverse_order_opens_the_other_file():
    async def scenario():
        async with main_screen() as (app, pilot):
            await command(app, pilot, "compare")
            await wait_for_text(app, pilot, "modified")
            await press(pilot, "b")
            assert type(app.screen).__name__ == "MenuScreen"
            await press(pilot, "down", "down", "enter")
            text = await wait_for_text(app, pilot, "with: Values files in reverse order")
            text = await wait_for_text(app, pilot, '"2.3.0"')
            assert '"2.4.1"' in text
            await press(pilot, "enter")
            assert app.screen.current == "sources"
            await press(pilot, "enter")  # a line there is not a value of this setup
            assert "compared setup" in unwrapped(screen_text(app)) or "no value" in screen_text(app)
            await press(pilot, "escape")
            assert app.screen.current == "compare"
            await press(pilot, "4")  # opened by number: this setup again
            view = app.screen.query_one("#sources")
            assert view.target is app.screen.bundle.analysis

    run(scenario)


def test_compare_with_nothing_or_with_your_own_files():
    async def scenario():
        async with main_screen(make_options(files=())) as (app, pilot):
            await command(app, pilot, "compare")
            assert "Nothing to compare yet" in unwrapped(screen_text(app))
        async with main_screen() as (app, pilot):
            await command(app, pilot, "compare")
            await wait_for_text(app, pilot, "modified")
            await press(pilot, "b", "down", "down", "down", "enter")
            assert type(app.screen).__name__ == "PromptScreen"
            app.screen.query_one(Input).value = str(DEMO / "staging.yaml")
            await press(pilot, "enter")
            await wait_for_text(app, pilot, "1 file(s), same --set options")
            await press(pilot, "b", "down", "down", "down", "enter")
            app.screen.query_one(Input).value = "/no/such/file.yaml"
            await press(pilot, "enter")
            await wait_for_text(app, pilot, "Comparison failed")

    run(scenario)


# ----------------------------------------------------------------------------- size
def test_terminal_resize_overlay_and_recovery():
    async def scenario():
        async with main_screen() as (app, pilot):
            await pilot.resize_terminal(50, 10)
            await settle(pilot, 0.4)
            assert "Terminal too small" in screen_text(app)
            await pilot.resize_terminal(130, 40)
            await settle(pilot, 0.4)
            text = screen_text(app)
            assert "Terminal too small" not in text and "replicaCount" in text
            await press(pilot, "3")  # the keyboard still works
            assert app.screen.current == "problems"
            await pilot.resize_terminal(80, 24)
            await settle(pilot, 0.3)
            assert "Problems 0" in screen_text(app)

    run(scenario)


@pytest.mark.parametrize("size", [(60, 14), (80, 24), (200, 60)])
def test_every_view_renders_at_supported_sizes(size):
    async def scenario():
        async with main_screen(size=size) as (app, pilot):
            for key in "123456":
                await press(pilot, key)
                text = screen_text(app)
                assert "Terminal too small" not in text
                assert "Details" in text or key == "4"
                assert len(text.splitlines()) == size[1]

    run(scenario)


# ----------------------------------------------------------------------------- security on screen
def test_no_secret_ever_reaches_the_screen():
    async def scenario():
        opts = make_options(sets=(SetOption("set", "credentials.password=cli-secret-777"),))
        async with main_screen(opts) as (app, pilot):
            seen = []
            for key in "123456":
                await press(pilot, key, wait=0.5)
                seen.append(screen_text(app))
            await press(pilot, "3", "i")
            seen.append(screen_text(app))
            await command(app, pilot, "compare")
            await wait_for_text(app, pilot, "modified")
            for _ in range(13):
                seen.append(screen_text(app))
                await press(pilot, "down", wait=0.05)
            for name in ("credentials.password", "auth.token", "credentials"):
                await select(app, pilot, name)
                seen.append(screen_text(app))
                await press(pilot, "enter")
                seen.append(screen_text(app))
            for number in range(1, 6):
                await open_source_file(app, pilot, number)
                lines = app.screen.query_one(SourceLines)
                for line in range(lines.line_count):
                    lines.cursor_location = (line, 0)
                    await pilot.pause(0.01)
                    seen.append(screen_text(app))
            blob = "\n".join(seen)
            for secret in [*SECRETS, "cli-secret-777"]:
                assert secret not in blob, secret
            assert "<redacted>" in blob

    run(scenario)


def test_no_redact_flag_shows_values_and_warns_persistently():
    async def scenario():
        from valuetrace_tui.core.config import RedactionPolicy

        opts = make_options(redaction=RedactionPolicy(enabled=False))
        async with main_screen(opts, size=(80, 24)) as (app, pilot):
            for key in "1235":
                await press(pilot, key)
                assert "REDACTION OFF" in screen_text(app).splitlines()[0]
            await open_source_file(app, pilot, 4)
            assert "production-password-XYZ" in screen_text(app)

    run(scenario)


# ----------------------------------------------------------------------------- hostile values
EDGE = Path(__file__).parent / "fixtures" / "edge-chart"


def test_markup_ansi_and_odd_keys_are_rendered_literally():
    async def scenario():
        opts = make_options(files=(str(EDGE / "override.yaml"),), chart=EDGE)
        async with main_screen(opts) as (app, pilot):
            tree = await open_tree(app, pilot)
            tree.action_expand_children()
            for path in [
                ("markup",),
                ("ansi",),
                ("a.b",),
                ("servers", 0, "host"),
                ("deep", "a", "b", "c"),
                ("emptyMap",),
                ("emptyList",),
                ("nothing",),
            ]:
                tree.reveal(path)
                await settle(pilot)
                text = screen_text(app)
                assert "\x1b" not in text and "\u202e" not in text
                if path == ("markup",):
                    assert "[bold red]hello[/bold red]" in text  # not read as styling
                await press(pilot, "enter", "escape")
                assert app.screen.current == "values", path

    run(scenario)


def test_edge_chart_values_and_float_types_display():
    async def scenario():
        async with main_screen(make_options(files=(), chart=EDGE)) as (app, pilot):
            (await open_tree(app, pilot)).action_expand_children()
            await settle(pilot)
            text = screen_text(app)
            assert "ratio: 1.5" in text and "emptyMap  {}" in text and "emptyList  []" in text
            assert 'quotedBool: "true"' in text  # text, not true/false
            assert "nothing" not in text  # Helm 4: a null chart default removes the key

        opts = make_options(files=(), chart=EDGE, helm=HelmInfo(3, "v3.test", None))
        async with main_screen(opts) as (app, pilot):
            (await open_tree(app, pilot)).action_expand_children()
            await settle(pilot)
            assert "nothing: null" in screen_text(app)  # Helm 3 keeps it

    run(scenario)


# ----------------------------------------------------------------------------- color
def test_only_the_terminals_own_colors_are_used():
    async def scenario():
        opts = make_options(files=("staging.yaml", "local-debug.yaml"))
        async with main_screen(opts) as (app, pilot):
            palette = set()
            for key in "123456":
                await press(pilot, key, wait=0.3)
                palette |= used_colors(app)
            names = ("black", "red", "green", "yellow", "blue", "magenta", "cyan", "white")
            ansi = {*names, *(f"bright_{n}" for n in names), *(f"color({i})" for i in range(16))}
            assert palette and palette <= ansi, palette

    run(scenario)


def test_no_color_keeps_every_meaning_in_words(monkeypatch):
    async def scenario():
        monkeypatch.setenv("NO_COLOR", "1")
        opts = make_options(files=("staging.yaml", "local-debug.yaml"))
        async with main_screen(opts) as (app, pilot):
            assert used_colors(app) == set()
            reversed_text = [
                seg.text
                for strip in app.screen._compositor.render_strips()
                for seg in strip
                if seg.style is not None and seg.style.reverse and seg.text.strip()
            ]
            # the open view and the selected row can still be seen
            assert any("1 Values" in t for t in reversed_text)
            assert any("annotations" in t for t in reversed_text)
            await press(pilot, "3")
            text = screen_text(app)
            assert "error " in text and "warning " in text
            assert used_colors(app) == set()

    run(scenario)


def test_chart_files_untouched_by_a_session(tmp_path):
    """The app never writes to the chart or the values files."""

    async def scenario():
        work = tmp_path / "demo"
        shutil.copytree(DEMO, work)

        def snapshot():
            return {p: p.read_bytes() for p in work.rglob("*") if p.is_file()}

        before = snapshot()
        opts = LaunchOptions(
            chart=work / "chart",
            files=(work / "staging.yaml", work / "production.yaml"),
            helm=make_options().helm,
            autorun=True,
        )
        async with main_screen(opts) as (app, pilot):
            for key in "123456":
                await press(pilot, key)
            await command(app, pilot, "compare")
        assert snapshot() == before

    run(scenario)


# ----------------------------------------------------------------------------- commands
@pytest.mark.parametrize(
    "typed, opens",
    [
        ("values", "values"),
        ("unused", "unused"),
        ("problems", "problems"),
        ("sources", "sources"),
        ("compare", "compare"),
        ("help", "help"),
        # names of the older version keep working
        ("diag", "problems"),
        ("summary", "sources"),
        ("files", "sources"),
        ("deps", "sources"),
        ("diff", "compare"),
    ],
)
def test_commands_open_their_view(typed, opens):
    async def scenario():
        async with main_screen() as (app, pilot):
            await press(pilot, "3" if opens != "problems" else "1")
            await command(app, pilot, typed)
            assert type(app.screen).__name__ == "MainScreen" and app.screen.current == opens

    run(scenario)


def test_value_command_shows_a_value_a_list_or_a_map():
    async def scenario():
        async with main_screen() as (app, pilot):
            view = app.screen.query_one("#values", ValuesView)
            await press(pilot, "f", "f")  # a filter that hides the value is cleared
            await command(app, pilot, "value image.tag")
            assert view.shown == ("image", "tag") and view.mode == "all"
            await command(app, pilot, "trace resources")  # a map: the tree has a row for it
            assert view.shown == ("resources",) and view.tree_mode
            await press(pilot, "3")
            await command(app, pilot, "value")
            assert app.screen.current == "values"

    run(scenario)


def test_command_errors_and_escape():
    async def scenario():
        async with main_screen() as (app, pilot):
            await press(pilot, "colon", "escape")
            assert type(app.screen).__name__ == "MainScreen"
            await command(app, pilot, "nonsense")
            assert "No command or value matches 'nonsense'" in unwrapped(screen_text(app))
            await command(app, pilot, "history no.such.key.zzz")
            assert "No value matches 'no.such.key.zzz'" in unwrapped(screen_text(app))

    run(scenario)


def test_command_quit_exits_app():
    async def scenario():
        async with main_screen() as (app, pilot):
            await command(app, pilot, "q")
            assert not app.is_running or app._exit

    run(scenario)


def test_command_bar_suggests_commands_and_values_as_you_type():
    async def scenario():
        async with main_screen() as (app, pilot):
            await press(pilot, "colon")
            assert ":values" in screen_text(app) and ":problems" in screen_text(app)
            await press(pilot, *"pullPol")
            assert "image.pullPolicy" in screen_text(app)
            await press(pilot, "enter")
            shown = app.screen.query_one("#values", ValuesView).shown
            assert shown == ("image", "pullPolicy")

    run(scenario)


# ----------------------------------------------------------------------------- first run
def test_introduction_is_four_short_lines_and_any_key_closes_it():
    from valuetrace_tui.ui.chrome import TOUR

    assert len(TOUR) == 4 and all(len(line) <= 70 for line in TOUR)

    async def scenario():
        async with main_screen(size=(80, 24)) as (app, pilot):
            for key in ("enter", "escape", "x"):
                await command(app, pilot, "tour")
                assert type(app.screen).__name__ == "TourScreen"
                assert all(line in screen_text(app) for line in TOUR)
                await press(pilot, key)
                assert type(app.screen).__name__ == "MainScreen"

    run(scenario)


def test_introduction_shows_once_on_first_run_only(tmp_path):
    async def scenario(expected):
        store = SessionStore(tmp_path / "session.json")
        app = ValueTraceApp(make_options(), store)
        async with app.run_test(notifications=True, size=(120, 36)) as pilot:
            await settle(pilot, 1.0)
            for _ in range(60):
                if type(app.screen).__name__ in ("MainScreen", "TourScreen"):
                    break
                await settle(pilot, 0.2)
            await settle(pilot, 0.5)
            assert type(app.screen).__name__ == expected

    asyncio.run(scenario("TourScreen"))
    asyncio.run(scenario("MainScreen"))
