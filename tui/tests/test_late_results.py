"""A result of a background thread that arrives after its screen or view is gone (N7).

Each test removes the owner first and then delivers the result itself, so nothing depends on
timing."""

from __future__ import annotations

import pytest
from helpers import (
    command,
    main_screen,
    plain_app,
    press,
    run,
    screen_text,
    select,
    settle,
    wait_for,
)

from valuetrace_tui.core.config import AnalysisRequest
from valuetrace_tui.core.usage import UsageReport
from valuetrace_tui.ui.setup_screens import ProjectScreen
from valuetrace_tui.ui.views import CompareView, ValuesView


@pytest.fixture(autouse=True)
def no_background_check(monkeypatch):
    """The tests deliver the results; no real one may arrive in between."""
    from valuetrace_tui.ui.main_screen import MainScreen

    monkeypatch.setattr(MainScreen, "_start_usage", lambda self: None)
    monkeypatch.setattr(ProjectScreen, "_scan", lambda self: None)


def test_a_usage_result_after_the_screen_is_closed_is_dropped():
    async def scenario():
        async with main_screen() as (app, pilot):
            await select(app, pilot, "image.tag")
            screen = app.screen
            await app.pop_screen()
            screen._usage_ready(UsageReport(True))
            assert screen.usage is None

    run(scenario)


def test_a_usage_result_while_a_view_is_being_removed_is_dropped():
    async def scenario():
        async with main_screen() as (app, pilot):
            await select(app, pilot, "image.tag")
            screen = app.screen
            view = screen.query_one("#values", ValuesView)
            # What the user saw: the parts of the view are gone, the view itself not yet.
            view.remove()
            for child in list(view.children):
                view._nodes._remove(child)
            screen._usage_ready(UsageReport(True))
            await settle(pilot)

    run(scenario)


def test_a_usage_result_for_an_open_screen_is_shown():
    async def scenario():
        async with main_screen() as (app, pilot):
            await select(app, pilot, "image.tag")
            report = UsageReport(True)
            app.screen._usage_ready(report)
            assert app.screen.usage is report

    run(scenario)


@pytest.mark.parametrize("error", ["", "it failed"])
def test_a_comparison_after_the_screen_is_closed_is_dropped(error):
    async def scenario():
        async with main_screen() as (app, pilot):
            await command(app, pilot, "compare")
            await settle(pilot, 1.0)
            view = app.screen.query_one(CompareView)
            other = None if error else app.screen.bundle.analysis
            await app.pop_screen()
            view._done(other, error)

    run(scenario)


def test_the_found_charts_after_the_screen_is_closed_are_dropped(tmp_path):
    async def scenario():
        async with plain_app() as (app, pilot):
            screen = ProjectScreen()
            await app.push_screen(screen)
            await app.pop_screen()
            screen._show_found([tmp_path])

    run(scenario)


@pytest.mark.parametrize("error", [None, "it failed"])
def test_an_analysis_after_the_screen_is_closed_opens_nothing(error):
    async def scenario():
        async with main_screen() as (app, pilot):
            bundle = app.screen.bundle
            await app.pop_screen()
            await wait_for(app, pilot, "ConfigScreen")
            config = app.screen
            await app.pop_screen()
            before = list(app.screen_stack)
            request: AnalysisRequest = bundle.analysis.request
            config._finished(None if error else bundle, request, error)
            await settle(pilot)
            assert app.screen_stack == before

    run(scenario)


def test_a_late_result_keeps_the_place_in_the_history():
    # The result of the unused check came between Up and Enter: the cursor jumped back to the
    # last line of the history, and Enter opened another file.
    async def scenario():
        async with main_screen() as (app, pilot):
            await select(app, pilot, "image.tag")
            await press(pilot, "tab", "up")
            app.screen._usage_ready(UsageReport(True))
            await press(pilot, "enter")
            assert "Source 3 of 4" in screen_text(app), screen_text(app)

    run(scenario)
