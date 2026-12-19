"""Helpers for driving the Textual app headlessly with real engine results."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from valuetrace_tui.core.config import SetOption
from valuetrace_tui.core.helm import HelmInfo
from valuetrace_tui.core.session import SessionStore
from valuetrace_tui.ui.app import LaunchOptions, ValueTraceApp

DEMO = Path(__file__).resolve().parent.parent / "examples" / "demo"
SIZE = (120, 36)


def screen_text(app: Any) -> str:
    """Plain text of everything currently drawn on the active screen."""
    strips = app.screen._compositor.render_strips()
    return "\n".join(strip.text.rstrip() for strip in strips)


def used_colors(app: Any) -> set[str]:
    seen: set[str] = set()
    for strip in app.screen._compositor.render_strips():
        for seg in strip:
            style = seg.style
            if style is None:
                continue
            for color in (style.color, style.bgcolor):
                if color is not None and not color.is_default:
                    seen.add(color.name)
    return seen


def make_options(
    files: tuple[str, ...] = ("staging.yaml", "production.yaml"),
    sets: tuple[SetOption, ...] = (),
    chart: Path | None = None,
    autorun: bool = True,
    **kw: Any,
) -> LaunchOptions:
    helm = kw.pop("helm", HelmInfo(4, "v4.test", None))
    return LaunchOptions(
        chart=chart or DEMO / "chart",
        files=tuple((DEMO / f) if not Path(f).is_absolute() else Path(f) for f in files),
        sets=sets,
        helm=helm,
        autorun=autorun,
        **kw,
    )


async def wait_for(app: Any, pilot: Any, screen_name: str, tries: int = 100) -> None:
    for _ in range(tries):
        await pilot.pause(0.1)
        if type(app.screen).__name__ == screen_name:
            await pilot.pause(0.25)
            return
    raise AssertionError(f"never reached {screen_name}; on {type(app.screen).__name__}")


async def settle(pilot: Any, seconds: float = 0.25) -> None:
    await pilot.pause(seconds)


async def press(pilot: Any, *keys: str, wait: float = 0.25) -> None:
    await pilot.press(*keys)
    await pilot.pause(wait)


async def wait_for_text(app: Any, pilot: Any, wanted: str, tries: int = 100) -> str:
    """Wait until the screen shows ``wanted``; a busy machine may need longer."""
    for _ in range(tries):
        text = screen_text(app)
        if wanted in text:
            return text
        await pilot.pause(0.1)
    raise AssertionError(f"{wanted!r} never appeared in:\n{screen_text(app)}")


def unwrapped(text: str) -> str:
    """The right side of the screen as one line, so wrapped sentences can be found."""
    sides = [line.split("││")[-1].strip("│ ") for line in text.splitlines()]
    return " ".join(" ".join(sides).split())


async def command(app: Any, pilot: Any, text: str) -> None:
    """Open the command bar, type ``text`` and run it."""
    from textual.widgets import Input

    await press(pilot, "colon")
    app.screen.query_one(Input).value = text
    await settle(pilot)
    await press(pilot, "enter")


async def select(app: Any, pilot: Any, name: str) -> None:
    """Show one value (by its dotted name) in the Values view."""
    from valuetrace_tui.core.engine_api import path_text

    a = app.screen.bundle.analysis
    path = next(p for p in a.all_paths if path_text(p) == name)
    app.screen.action_goto("values")
    app.screen.show_value(path)
    await settle(pilot)


@asynccontextmanager
async def main_screen(
    options: LaunchOptions | None = None, size=SIZE, session: SessionStore | None = None
):
    """Open the app straight into the analysis workspace."""
    if session is not None:
        session.mark_tour_seen()  # the first-run tour would cover MainScreen (see tour tests)
    app = ValueTraceApp(options or make_options(), session)
    async with app.run_test(notifications=True, size=size) as pilot:
        await wait_for(app, pilot, "MainScreen")
        yield app, pilot


@asynccontextmanager
async def plain_app(
    options: LaunchOptions | None = None, size=SIZE, session: SessionStore | None = None
):
    app = ValueTraceApp(options or LaunchOptions(), session)
    async with app.run_test(notifications=True, size=size) as pilot:
        await pilot.pause(0.4)
        yield app, pilot


def run(coro_fn: Callable[[], Awaitable[None]]) -> None:
    asyncio.run(coro_fn())
