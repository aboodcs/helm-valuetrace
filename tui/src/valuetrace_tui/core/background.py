"""End everything that runs in the background, so that quitting never waits."""

from __future__ import annotations

from . import history, usage


def stop_all() -> None:
    usage.stop_all()
    history.stop()
