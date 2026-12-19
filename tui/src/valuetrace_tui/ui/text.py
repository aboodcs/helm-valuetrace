"""Rich ``Text`` helpers. All dynamic strings are rendered as ``Text`` (never markup),
so values such as ``[red]`` or ``servers[0]`` can never be interpreted as styling."""

from __future__ import annotations

from typing import Any

from rich.console import Group
from rich.table import Table
from rich.text import Text

from ..core.analysis import compact, format_scalar
from ..core.engine_api import terminal_safe

# Semantic styles. Only standard ANSI colours are used (they follow the terminal
# theme), and every colour is paired with a text marker so meaning survives NO_COLOR.
KEY = "bold"
DIM = "dim"
OK = "green"
WARN = "yellow"
ERR = "bold red"
CHANGE = "bold"
REDACT = "dim italic"

KIND_TAG = {
    "string": "str",
    "integer": "int",
    "float": "float",
    "boolean": "bool",
    "null": "null",
    "object": "map",
    "array": "list",
}


def colored(text: str, style: str) -> Text:
    """A message in one of the terminal's own colors.

    ``Text(text, style="green")`` would not do: Textual reads the style of a whole
    text as a web color (#008000), and only styles of its parts as terminal colors.
    """
    return Text().append(text, style=style)


def safe(text: str) -> str:
    return terminal_safe(text)


def clip(text: str, width: int) -> str:
    if width <= 0:
        return ""
    return text if len(text) <= width else text[: max(1, width - 1)] + "…"


def clip_left(text: str, width: int) -> str:
    """Keep the tail of a path (the informative part) when it does not fit."""
    return text if len(text) <= width else "…" + text[-(width - 1) :]


def clip_cell(text: Text, width: int, keep: str = "start") -> Text:
    """Shorten one table cell, keeping its start, its end, or both ends."""
    if text.cell_len <= width:
        return text
    plain, room = text.plain, max(1, width - 1)
    if keep == "end":
        short = "…" + plain[-room:]
    elif keep == "both" and width >= 12:
        head = room // 3
        short = plain[:head] + "…" + plain[-(room - head) :]
    else:
        short = plain[:room] + "…"
    return Text(short, style=text.style)


def shown_value(value: Any, limit: int = 80) -> Text:
    """Render an already-redacted value compactly; ``<redacted>`` gets its own style."""
    if value == "<redacted>":
        return Text("<redacted>", style=REDACT)
    if value is None:
        return Text("null", style=DIM)
    return Text(compact(value, limit))


def scalar_text(value: Any, limit: int = 80) -> Text:
    if value == "<redacted>":
        return Text("<redacted>", style=REDACT)
    return Text(format_scalar(value, limit))


def kv(label: str, value: Text | str, width: int = 14) -> Text:
    out = Text()
    out.append(label.ljust(width), style=DIM)
    out.append_text(value if isinstance(value, Text) else Text(value))
    return out


def grid(
    rows: list[tuple[str, Text | str]], title: Text | str | None = None, label_width: int = 14
):
    """Label/value rows where long values wrap under the value column (hanging indent)."""
    table = Table.grid(padding=(0, 1), expand=True)
    table.add_column(width=label_width, no_wrap=True, style=DIM)
    table.add_column(ratio=1, overflow="fold")
    for label, value in rows:
        table.add_row(label, value if isinstance(value, Text) else Text(value))
    if title is None:
        return table
    return Group(title if isinstance(title, Text) else Text(title), table)


def lines(*parts: Text | str) -> Text:
    out = Text()
    for i, part in enumerate(parts):
        if i:
            out.append("\n")
        out.append_text(part if isinstance(part, Text) else Text(part))
    return out
