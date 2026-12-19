"""The two halves of every view: a list on the left, details on the right."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from rich.text import Text
from textual import events
from textual.containers import VerticalScroll
from textual.widgets import DataTable

from .text import clip_cell

SCROLLBAR = 1


@dataclass(frozen=True)
class Column:
    title: str
    width: int = 0  # fixed width; 0 shares what is left
    most: float = 1.0  # a sharing column never takes more than this part of the rest
    gap: int = 2  # blank cells after it
    keep: str = "start"  # what stays when a cell is too long: "start", "end" or "both"


class ItemList(DataTable):
    """A table that always fits its pane: long cells are shortened, never pushed out of view."""

    def __init__(self, *columns: Column, header: bool = True, **kw) -> None:
        super().__init__(
            cursor_type="row", zebra_stripes=False, show_header=header, cell_padding=0, **kw
        )
        self.show_cursor = header  # a list without a header selects only while you are in it
        self.quiet = not header
        self.spec = columns
        self.items: list[tuple[Text, ...]] = []
        self._drawn_at = -1

    def on_focus(self) -> None:
        self.show_cursor = True

    def on_blur(self) -> None:
        self.show_cursor = not self.quiet

    def action_select_cursor(self) -> None:
        if self.items:
            super().action_select_cursor()
        else:
            self.app.notify("This list is empty: there is nothing to open.")

    def fill(self, rows: Sequence[tuple[Text, ...]], cursor: int = 0) -> None:
        self.items = list(rows)
        self._draw(cursor)

    def on_resize(self, event: events.Resize) -> None:
        if event.size.width != self._drawn_at:
            self._draw(self.cursor_row)

    def _widths(self) -> list[int]:
        taken = sum(c.width for c in self.spec) + sum(c.gap for c in self.spec[:-1])
        rest = max(8, self.size.width - taken - (0 if self.quiet else SCROLLBAR))
        widths = [c.width for c in self.spec]
        sharing = [i for i, c in enumerate(self.spec) if not c.width]
        for i in sharing[:-1]:
            longest = max([len(self.spec[i].title), *(r[i].cell_len for r in self.items)])
            widths[i] = max(4, min(longest, int(rest * self.spec[i].most)))
        if sharing:
            widths[sharing[-1]] = max(4, rest - sum(widths[i] for i in sharing[:-1]))
        return widths

    def _draw(self, cursor: int) -> None:
        self._drawn_at = self.size.width
        self.clear(columns=True)
        widths = self._widths()
        for i, (column, width) in enumerate(zip(self.spec, widths, strict=True)):
            self.add_column(column.title, width=width + (column.gap if i < len(widths) - 1 else 0))
        for index, row in enumerate(self.items):
            cells = [
                clip_cell(cell, width, column.keep)
                for cell, width, column in zip(row, widths, self.spec, strict=True)
            ]
            self.add_row(*cells, key=str(index))
        if self.items:
            self.move_cursor(row=max(0, min(cursor, len(self.items) - 1)))

    @property
    def index(self) -> int | None:
        return self.cursor_row if 0 <= self.cursor_row < len(self.items) else None


class Details(VerticalScroll, can_focus=True):
    """The right side. Tab moves here, so long text can be scrolled with the arrow keys."""
