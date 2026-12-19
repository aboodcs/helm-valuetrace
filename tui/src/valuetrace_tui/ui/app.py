"""Application shell."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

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
