"""The workspace: one frame, six views and a way back."""

from __future__ import annotations

import time
from typing import Any

from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import Screen
from textual.widgets import ContentSwitcher, Static

from ..core import demo
from ..core.analysis import Analysis
from ..core.bundle import Bundle
from ..core.config import RedactionPolicy
from ..core.engine_api import PathKey, path_text
from ..core.search import search_paths
from . import keys as keymap
from .chrome import Bar, CommandBar, Header, Tabs, TourScreen
from .views import (
    CompareView,
    HelpView,
    HistoryView,
    ProblemsView,
    SourcesView,
    UnusedView,
    ValuesView,
    View,
)
from .widgets import is_open

MIN_WIDTH, MIN_HEIGHT = 60, 14
SIDE_BY_SIDE = 76  # columns; below this the details go under the list


class MainScreen(Screen[None]):
    BINDINGS = [
        *[
            Binding(str(i), f"goto('{area}')", keymap.AREA_TITLES[area], show=False)
            for i, area in enumerate(keymap.AREAS, 1)
        ],
        Binding("tab,shift+tab", "switch_side", "Details", priority=True, show=False),
        Binding("slash", "filter", "Filter", show=False),
        Binding("h", "history", "History", show=False),
        Binding("colon", "command", "Command", show=False),
        Binding("question_mark", "help", "Help", show=False),
        Binding("q", "quit_app", "Quit", show=False),
        Binding("escape", "back", "Back", show=False),
    ]

    def __init__(self, bundle: Bundle, redaction: RedactionPolicy) -> None:
        super().__init__()
        self.bundle = bundle
        self.redaction = redaction
        self.current = "values"
        self.usage = None  # filled in by a background render (see _start_usage)
        self._stack: list[str] = []
        self._esc_at = 0.0

    def compose(self) -> ComposeResult:
        yield Header(id="header")
        yield Tabs(id="tabs")
        with ContentSwitcher(initial="values", id="areas"):
            yield ValuesView(id="values")
            yield UnusedView(id="unused")
            yield ProblemsView(id="problems")
            yield SourcesView(id="sources")
            yield HistoryView(id="history")
            yield HelpView(id="help")
            yield CompareView(id="compare")
        yield Bar(id="bar")
        yield Static("Terminal too small: need at least 60 columns by 14 rows.", id="toosmall")

    def on_mount(self) -> None:
        self.query_one(Header).show(self.bundle)
        for view in self.query(View):
            view.bind_bundle(self.bundle)
        self._show("values")
        self._start_usage()
        session = getattr(self.app, "session", None)
        if demo.is_demo(self.bundle.analysis.chart.path):
            self.call_after_refresh(self._open_the_case)
        elif session is not None and session.enabled and not session.tour_seen:
            session.mark_tour_seen()
            self.call_after_refresh(lambda: self.app.push_screen(TourScreen()))

    def _open_the_case(self) -> None:
        def closed(key: str | None) -> None:
            if key == "5":
                self.action_goto("history")

        self.app.push_screen(TourScreen("the case", demo.CASE), closed)

    def on_unmount(self) -> None:
        from ..core.background import stop_all

        stop_all()  # Ctrl+C: quitting never waits for helm

    def _leave(self, then: Any) -> None:
        """Stop the unused check first: Textual waits for running workers."""
        from ..core.background import stop_all

        stop_all()
        then()

    def on_resize(self, event: events.Resize) -> None:
        small = event.size.width < MIN_WIDTH or event.size.height < MIN_HEIGHT
        self.set_class(small, "too-small")
        self.set_class(event.size.width < SIDE_BY_SIDE, "narrow")

    # ----- where values end up -----------------------------------------------
    def _start_usage(self) -> None:
        """Find where values end up by rendering the chart in the background."""
        analysis = self.bundle.analysis

        def work() -> None:
            from ..core.usage import UsageReport, get_usage

            try:
                report = get_usage(analysis)
            except Exception as exc:  # never let the helper break the screen
                report = UsageReport(False, type(exc).__name__)
            self.app.call_from_thread(self._usage_ready, report)

        self.run_worker(work, thread=True, exclusive=True, group="usage")

    def _usage_ready(self, report) -> None:
        if not is_open(self):
            return
        self.usage = report
        for view in self.query(ValuesView):
            if is_open(view):
                view.usage_ready()

    # ----- moving around -----------------------------------------------------
    def _view(self, name: str) -> View:
        return self.query_one(f"#{name}", View)

    def _show(self, name: str) -> None:
        self.current = name
        self.query_one(ContentSwitcher).current = name
        self.query_one(Tabs).show(name)
        self.query_one(Bar).show(keymap.BAR[name])
        self.call_after_refresh(self._view(name).focus_list)

    def action_goto(self, name: str) -> None:
        self._stack.clear()
        self._view(name).opened()
        self._show(name)

    def _push_to(self, name: str) -> None:
        if name != self.current:
            self._stack.append(self.current)
        self._show(name)

    def action_help(self) -> None:
        """Open Help and remember where you were; a second time closes it."""
        if self.current == "help":
            self._show(self._stack.pop() if self._stack else "values")
        else:
            self._push_to("help")

    def action_switch_side(self) -> None:
        self._view(self.current).switch_side()

    def action_filter(self) -> None:
        self._view(self.current).start_filter()

    def action_back(self) -> None:
        """One step back: a dialog, the details, a filter, the previous view, then the files."""
        view = self._view(self.current)
        if not (self._stack and view.opened_from_elsewhere) and view.step_back():
            return
        if self._stack:
            self._show(self._stack.pop())
            return
        now = time.monotonic()
        if now - self._esc_at < 2.0:
            self._leave(self.app.pop_screen)
        else:
            self._esc_at = now
            self.notify("Press Esc again to choose other files, or q to quit.")

    def show_value(self, path: PathKey) -> None:
        self._push_to("values")
        self.query_one("#values", ValuesView).select(path)

    def show_history(self, path: PathKey) -> None:
        """The commits that changed one value, or a section."""
        self.query_one("#history", HistoryView).follow(path)
        self._push_to("history")

    def action_history(self) -> None:
        view = self._view(self.current)
        path = view.selected_path()
        if path is not None:
            self.show_history(path)
        else:
            self.notify("Select a value first; h shows which commits changed it.")

    def open_source(self, layer: int, line: int | None, target: Analysis | None = None) -> None:
        self.query_one(SourcesView).open(layer, line, target or self.bundle.analysis)
        self._push_to("sources")

    def open_location(self, location: str | None, target: Analysis | None = None) -> None:
        """Open ``label[:line]`` as the engine wrote it, or say why that is not possible."""
        a = target or self.bundle.analysis
        label, _, line = (location or "").rpartition(":")
        layer = a.layer_index(label) if line.isdigit() else None
        number = int(line) - 1 if layer is not None else None
        if layer is None and location:
            layer = a.layer_index(location)
        if layer is None:
            self.notify("This does not come from one single line.")
        elif a.layers[layer].file is None:
            self.notify("This value comes from the command line: there is no file to open.")
        else:
            self.open_source(layer, number, a)

    def action_quit_app(self) -> None:
        self._leave(self.app.exit)

    # ----- commands ----------------------------------------------------------
    def action_command(self) -> None:
        self.app.push_screen(CommandBar(self.bundle.analysis), self._run_command)

    def _run_command(self, text: str | None) -> None:
        if text is None or not text.strip():
            return
        word, _, rest = text.strip().partition(" ")
        command = keymap.ALIASES.get(word.lstrip(":").lower())
        if command is None:
            self.notify(f"No command or value matches {word!r}. Press ? for help.", markup=False)
        elif command == "quit":
            self._leave(self.app.exit)
        elif command == "tour":
            self.app.push_screen(TourScreen())
        elif command in ("value", "history"):
            self._named(command, rest.strip())
        elif command == "compare" and self.current != "compare":
            self._push_to("compare")
        else:
            self.action_goto(command)

    def _named(self, command: str, wanted: str) -> None:
        """``:value NAME`` and ``:history NAME``."""
        if not wanted:
            self.action_goto("values" if command == "value" else "history")
            return
        hits = search_paths(self.bundle.analysis, wanted, limit=50)
        path = next((p for p in hits if path_text(p) == wanted), hits[0] if hits else None)
        if path is None:
            self.notify(f"No value matches {wanted!r}.", markup=False)
        elif command == "value":
            self.show_value(path)
        else:
            self.show_history(path)
