"""Application shell."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from textual.app import App

from ..core.config import RedactionPolicy, SetOption
from ..core.helm import HelmInfo
from ..core.session import SessionStore
from .setup_screens import ConfigScreen, ProjectScreen


@dataclass
class LaunchOptions:
    chart: Path | None = None
    files: tuple[Path, ...] = ()
    sets: tuple[SetOption, ...] = ()
    reference_values: Path | None = None
    deny_source: tuple[str, ...] = ()
    deny_cli_overrides: bool = False
    redaction: RedactionPolicy = field(default_factory=RedactionPolicy)
    helm: HelmInfo = field(default_factory=lambda: HelmInfo(None, None, None, "not checked"))
    autorun: bool = False


class ValueTraceApp(App[None]):
    TITLE = "ValueTrace"
    CSS_PATH = "theme.tcss"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = []

    def __init__(self, options: LaunchOptions, session: SessionStore | None = None) -> None:
        # ANSI mode keeps the user's terminal palette instead of imposing a theme.
        super().__init__(ansi_color=True)
        self.options = options
        self.redaction = options.redaction
        self.helm = options.helm
        self.session = session or SessionStore(None, enabled=False)
        self.initial_files = tuple(options.files)
        self.initial_sets = tuple(options.sets)
        self.autorun = options.autorun
        self.no_color_mode = bool(os.environ.get("NO_COLOR")) or self.no_color
        self.ended_by: int | None = None  # the signal that closed the app

    async def run_async(self, *args: Any, **kwargs: Any) -> None:
        with self._close_on_signals():
            await super().run_async(*args, **kwargs)

    @contextlib.contextmanager
    def _close_on_signals(self) -> Iterator[None]:
        """Let Ctrl+C from outside, ``kill`` and a closed terminal close the app like ``q``.

        An ordinary signal handler raises its exception inside whatever part of the app is
        running. When that was a view, the program sometimes never ended (2 of 510 runs):
        one waited for ever while it cleaned up, one while it printed a crash report.
        """
        loop = asyncio.get_running_loop()
        old = {}
        for name in ("SIGINT", "SIGTERM", "SIGHUP"):
            number = getattr(signal, name, None)  # no SIGHUP on Windows
            handler = number and signal.getsignal(number)
            if callable(handler):  # a signal that is ignored (nohup) stays ignored
                with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                    loop.add_signal_handler(number, self._close_by, number)
                    old[number] = handler
        try:
            yield
        finally:
            for number, handler in old.items():
                loop.remove_signal_handler(number)
                signal.signal(number, handler)

    def _close_by(self, number: int) -> None:
        from ..core.background import stop_all

        self.ended_by = number
        signal.signal(number, signal.SIG_DFL)  # the same signal again ends it at once
        stop_all()
        self.exit()

    def on_mount(self) -> None:
        if self.options.chart is None:
            self.push_screen(ProjectScreen())
            return
        from ..core.analysis import AnalysisError, validate_chart

        try:
            info = validate_chart(self.options.chart)
        except AnalysisError as exc:
            # Not a chart: land on the picker with the reason and a list of charts nearby.
            self.push_screen(ProjectScreen(hint=f"{exc.message}. Pick a chart below."))
            return
        self.push_screen(ProjectScreen())
        self.push_screen(ConfigScreen(info))
