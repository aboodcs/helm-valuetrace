"""The frame around every view: header, tabs, bottom bar, command bar and introduction.

Everything uses standard ANSI colours, so it follows the terminal's own theme.
"""

from __future__ import annotations

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from ..core.analysis import Analysis
from ..core.bundle import Bundle
from ..core.engine_api import path_text
from ..core.search import search_paths
from . import keys as keymap
from .text import DIM, ERR, KEY, OK, WARN, safe

KEYCAP = "bold cyan"
SELECTED = "bold reverse"  # readable with and without colour


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


class Header(Static):
    """One line: which chart, how many sources, how many problems."""

    def show(self, bundle: Bundle) -> None:
        a = bundle.analysis
        errors, warnings = bundle.count("error"), bundle.count("warning")
        out = Text(no_wrap=True, overflow="ellipsis")
        out.append(f" {safe(a.chart.name)} {safe(a.chart.version)}", style=KEY)
        if not a.redaction_enabled:
            out.append("   ")
            out.append(" REDACTION OFF ", style="bold white on red")
        out.append(f"   {_plural(len(a.layers), 'source')}   ")
        if errors:
            out.append(_plural(errors, "error"), style=ERR)
            out.append("  ")
        if warnings:
            out.append(_plural(warnings, "warning"), style=WARN)
        if not (errors or warnings):
            out.append("no problems", style=OK)
        short = (a.helm.version or "").partition("+")[0]  # without the build's own mark
        version = f"Helm {short}" if short else "Helm version unknown"
        out.append(f"   {safe(version)}", style=DIM)
        self.update(out)


class Tabs(Static):
    """The six views; the open one is marked."""

    current = "values"

    def show(self, current: str) -> None:
        self.current = current
        self._draw()

    def on_resize(self, event: events.Resize) -> None:
        self._draw()

    def _draw(self) -> None:
        for gap, pad in ((" ", " "), ("", " "), ("", "")):  # squeeze before cutting anything off
            out = Text(gap, no_wrap=True, overflow="ellipsis")
            for number, area in enumerate(keymap.AREAS, 1):
                style = SELECTED if area == self.current else ""
                out.append(f"{pad}{number} {keymap.AREA_TITLES[area]} ", style=style)
                out.append(gap)
            if self.current not in keymap.AREAS:
                out.append(f"{pad}{keymap.AREA_TITLES[self.current]} ", style=SELECTED)
            if out.cell_len <= self.size.width:
                break
        self.update(out)


class Bar(Static):
    """Bottom line: what you can press right now. It is always visible."""

    hints: list[tuple[str, str]] = []

    def show(self, hints: list[tuple[str, str]]) -> None:
        self.hints = hints
        self._draw()

    def on_resize(self, event: events.Resize) -> None:
        self._draw()

    def _draw(self) -> None:
        for gap in ("   ", "  ", " "):  # squeeze before anything is cut off
            out = Text(" ", no_wrap=True, overflow="ellipsis")
            for i, (key, label) in enumerate(self.hints):
                out.append(gap if i else "")
                out.append(key, style=KEYCAP)
                out.append(f" {label}")
            if out.cell_len <= self.size.width:
                break
        self.update(out)


class CommandBar(ModalScreen["str | None"]):
    """Type a command or any part of a value name; suggestions update as you type."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, analysis: Analysis) -> None:
        super().__init__()
        self.analysis = analysis
        self._actions: list[str] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="cmdbar"):
            yield Input(id="cmd-input", placeholder="a command, or part of a value name")
            yield OptionList(id="cmd-list")

    def on_mount(self) -> None:
        self.query_one("#cmdbar").border_title = " command "
        self.query_one(Input).focus()
        self._suggest("")

    def _suggest(self, text: str) -> None:
        query = text.strip().lstrip(":")
        word, _, rest = query.partition(" ")
        word = word.lower()
        rows: list[tuple[Text, str]] = []
        if not rest.strip():
            for shown, about in keymap.COMMANDS:
                bare = shown.lstrip(":").split(" ")[0]
                names = [n for n, t in keymap.ALIASES.items() if t == keymap.ALIASES[bare]]
                if not word or any(n.startswith(word) for n in names):
                    rows.append((Text.assemble((shown.ljust(16), KEYCAP), (about, DIM)), bare))
        wanted = rest.strip() if word in keymap.ALIASES else query
        opens = "history" if keymap.ALIASES.get(word) == "history" else "value"
        if wanted:
            for path in search_paths(self.analysis, wanted, limit=12):
                label = Text.assemble((safe(path_text(path)), KEY), "  ")
                label.append(self.analysis.preview(path, 40), style=DIM)
                rows.append((label, f"{opens} {path_text(path)}"))
        box = self.query_one("#cmd-list", OptionList)
        box.clear_options()
        self._actions = [action for _, action in rows]
        for label, _ in rows:
            box.add_option(Option(label))
        if rows:
            box.highlighted = 0
        box.display = bool(rows)

    def on_input_changed(self, event: Input.Changed) -> None:
        self._suggest(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        index = self.query_one("#cmd-list", OptionList).highlighted
        if index is not None and 0 <= index < len(self._actions):
            self.dismiss(self._actions[index])
        else:
            self.dismiss(event.value)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if 0 <= event.option_index < len(self._actions):
            self.dismiss(self._actions[event.option_index])

    def on_key(self, event: events.Key) -> None:
        box = self.query_one("#cmd-list", OptionList)
        if event.key == "down":
            box.action_cursor_down()
        elif event.key == "up":
            box.action_cursor_up()
        elif event.key == "tab":
            index = box.highlighted
            if index is not None and 0 <= index < len(self._actions):
                field = self.query_one(Input)
                field.value = self._actions[index]
                field.cursor_position = len(field.value)
        else:
            return
        event.stop()

    def action_cancel(self) -> None:
        self.dismiss(None)


TOUR = (
    "Left: every value. Right: the files and lines that set it.",
    "1 to 6 switch views, / filters, Enter opens the file at that line.",
    "h shows which Git commits changed the selected value.",
    "Your files are never changed. Press any key to start.",
)


class TourScreen(ModalScreen[str]):
    """Shown once, on the first run: four short lines. The result is the key that closed it."""

    def __init__(self, title: str = "welcome", text: tuple[str, ...] = TOUR) -> None:
        super().__init__()
        self._title, self._text = title, text

    def compose(self) -> ComposeResult:
        with Vertical(id="tour"):
            yield Static(Text("\n".join(self._text)))

    def on_mount(self) -> None:
        self.query_one("#tour").border_title = f" {self._title} "

    def on_key(self, event: events.Key) -> None:
        event.stop()
        self.dismiss(event.key)
