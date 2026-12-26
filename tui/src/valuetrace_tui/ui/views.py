"""The views. Each answers one question: a list on the left, its details on the right."""

from __future__ import annotations

from typing import Any

from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import DataTable, Static

from ..core import history as git_history
from ..core import plain
from ..core.analysis import MISSING, Analysis, compact, display, value_kind
from ..core.bundle import Bundle, build_bundle
from ..core.diagnostics import Diagnostic
from ..core.diff import SYMBOL, DiffEntry, DiffResult, comparison_presets, diff_analyses
from ..core.engine_api import (
    CommitChange,
    History,
    PathKey,
    Side,
    ValueChange,
    load_values_file,
    only_changes_of,
    path_text,
)
from ..core.source import SourceView, load_source
from ..core.trace import TraceEvent, build_ladder
from ..core.usage import NOT_PROBED
from . import keys as keymap
from .listing import Column, Details, ItemList
from .text import DIM, ERR, KEY, OK, REDACT, WARN, clip_left, colored, lines, safe, shown_value
from .widgets import MenuScreen, NodeData, PathPicker, PromptScreen, SourceLines, ValueTree, is_open

ROW_LIMIT = 3000
LEVEL_STYLE = {"error": ERR, "warning": WARN, "info": DIM}
LEVEL_WORD = {"error": "error", "warning": "warning", "info": "note"}


class View(Horizontal):
    """Base class. Subclasses fill the list and describe the selected item."""

    # Reached only from the details: the lists handle Enter themselves.
    BINDINGS = [Binding("enter", "open_row", "Open", show=False)]

    bundle: Bundle
    list_id = ""
    text = ""  # the active filter
    opened_from_elsewhere = False  # Sources: Esc returns straight to where you came from

    def bind_bundle(self, bundle: Bundle) -> None:
        self.bundle = bundle
        self.refill()

    def refill(self) -> None:
        raise NotImplementedError

    def opened(self) -> None:
        """Called when the view is opened by its number or a command."""

    @property
    def analysis(self) -> Analysis:
        return self.bundle.analysis

    def selected_path(self) -> PathKey | None:
        """The value the selected row is about; for the key h."""
        return None

    @property
    def main(self) -> Any:
        return self.screen

    @property
    def listing(self) -> ItemList:
        return self.query_one(f"#{self.list_id}", ItemList)

    @property
    def details(self) -> Any:
        """What gets the focus on the right side."""
        return self.query_one(Details)

    def title(self, text: str, side: str = "Details") -> None:
        self.query_one(".list").border_title = Text(text)
        self.query_one(".details").border_title = Text(side)

    def focus_list(self) -> None:
        self.listing.focus()

    def action_open_row(self) -> None:
        self.listing.action_select_cursor()

    def switch_side(self) -> None:
        if self.query_one(".details").has_focus_within:
            self.focus_list()
        else:
            self.details.focus()

    def start_filter(self) -> None:
        def live(text: str) -> None:
            self.text = text.strip()
            self.refill()

        def done(text: str | None) -> None:
            if text is None:
                live("")
            self.focus_list()

        self.app.push_screen(
            PromptScreen("Type part of a name or a value", self.text, on_change=live), done
        )

    def step_back(self) -> bool:
        """Undo one thing inside this view. False when there is nothing to undo."""
        if self.query_one(".details").has_focus_within:
            self.focus_list()
        elif self.text:
            self.text = ""
            self.refill()
        else:
            return False
        return True


def place(a: Analysis, location: str | None) -> str:
    """Short ``file:line``, the same in every view. Sources shows the whole path."""
    if not location:
        return "unknown"
    label, _, line = location.rpartition(":")
    index = a.layer_index(label) if line.isdigit() else None
    if index is None:
        index, line = a.layer_index(location), ""
    if index is None:
        return safe(location)
    layer = a.layers[index]
    if layer.kind == "subchart-default":
        name = layer.display.removesuffix(" defaults") + " values"
    elif layer.kind == "default":
        name = "chart values"
    elif (
        layer.file is None
        or sum(x.file is not None and x.file.name == layer.file.name for x in a.layers) > 1
    ):
        name = layer.display
    else:
        name = layer.file.name
    return safe(name) + (f":{line}" if line else "")


def event_location(event: TraceEvent) -> str:
    return f"{event.file}:{event.line}" if event.line else event.file


# --------------------------------------------------------------------------- values
class ValuesView(View):
    """Every final value. The details answer "which file set it, and what did it replace"."""

    list_id = "val-table"
    history_id = "val-history"
    columns = (Column("NAME", most=0.65, keep="both"), Column("VALUE"), Column("STATE", 8))
    BINDINGS = [
        Binding("f", "cycle", "Show", show=False),
        Binding("t", "toggle_tree", "Tree", show=False),
    ]

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.mode = "all"
        self.tree_mode = False
        self.rows: list[plain.Row] = []
        self.shown: PathKey | None = None
        self._events: list[TraceEvent] = []

    def compose(self) -> ComposeResult:
        with Vertical(classes="list"):
            yield ItemList(*self.columns, id=self.list_id)
            if self.list_id == "val-table":
                yield ValueTree(id="val-tree")
        with Details(classes="details", can_focus=True):
            yield Static(classes="head")
            yield ItemList(
                Column("", 1, gap=1),
                Column("", most=0.75, keep="end"),
                Column(""),
                header=False,
                id=self.history_id,
            )
            yield Static(classes="tail")

    def on_mount(self) -> None:
        for tree in self.query(ValueTree):
            tree.display = False

    @property
    def details(self) -> Any:
        history = self.query_one(f"#{self.history_id}", ItemList)
        return history if history.items else self.query_one(Details)

    # ----- the list ----------------------------------------------------------
    def find_rows(self) -> list[plain.Row]:
        return plain.rows(self.analysis, self.mode, self.text, limit=ROW_LIMIT + 1)

    def title_note(self) -> str:
        return ""

    def refill(self) -> None:
        if self.tree_mode:
            self._tree_title()
            return
        total = len(self.analysis.leaf_paths)
        rows = self.find_rows()
        capped = len(rows) > ROW_LIMIT
        self.rows = rows[:ROW_LIMIT]
        self.listing.fill([self._cells(r) for r in self.rows])
        shown = str(len(self.rows)) + ("+" if capped else "")
        title = f"{keymap.AREA_TITLES[str(self.id)]} {shown}"
        if shown != str(total):
            title += f" of {total}"
        if self.mode != "all":
            title += f", {self.mode}"
        if self.text:
            title += f', "{safe(self.text)}"'
        title += self.title_note()
        self.title(title + (" (/ to narrow)" if capped else ""))
        if self.rows:
            self.describe(self.rows[0].path)
        else:
            self._message(*self.empty_message())

    def _cells(self, row: plain.Row) -> tuple[Text, ...]:
        word = {"E": "error", "!": "warning"}.get(row.flag, row.state)
        style = LEVEL_STYLE.get(word, DIM if row.state == "default" else "")
        value = REDACT if row.state == "secret" and not row.flag else style
        return (
            Text(safe(row.name), style=style),
            Text(safe(row.value), style=value),
            Text(word, style=style),
        )

    def empty_message(self) -> tuple[str, str]:
        if self.mode == plain.PROBLEM and not self.text:
            return "No problems in these values.", OK
        if self.text or self.mode != "all":
            return "Nothing matches. Press Esc to clear the filter.", ""
        return "This chart has no values.", ""

    def action_cycle(self) -> None:
        if self.tree_mode:
            tree = self.query_one(ValueTree)
            modes = ["all", "overridden", "sensitive"]
            tree.load(self.analysis, modes[(modes.index(tree.filter_mode) + 1) % 3])
            self._tree_title()
            return
        modes = list(plain.FILTERS)
        self.mode = modes[(modes.index(self.mode) + 1) % len(modes)]
        self.refill()

    def step_back(self) -> bool:
        if super().step_back():
            return True
        if self.mode == "all" or self.tree_mode:
            return False
        self.mode = "all"
        self.refill()
        return True

    def select(self, path: PathKey) -> None:
        """Show one value, also when the current filter or the row limit hides it."""
        if not self.tree_mode:
            if path not in [r.path for r in self.rows]:
                self.mode, self.text = "all", ""
                self.refill()
                if path in self.analysis.leaf_paths and path not in [r.path for r in self.rows]:
                    self.text = path_text(path)
                    self.refill()
            index = next((i for i, r in enumerate(self.rows) if r.path == path), None)
            if index is not None:
                self.listing.move_cursor(row=index)
                self.describe(path)
                return
            if self.analysis.raw_at(path) is not MISSING:
                self.action_toggle_tree()  # a whole map or list: only the tree has a row for it
        if self.tree_mode and self.query_one(ValueTree).reveal(path):
            return
        self.describe(path)

    # ----- the details -------------------------------------------------------
    def selected_path(self) -> PathKey | None:
        return self.shown

    def usage_ready(self) -> None:
        """Only the text below the history depends on it: the user's place there stays."""
        if self.shown is not None:
            self._show_why(self.shown)

    def _show_why(self, path: PathKey) -> None:
        why = plain.why(self.analysis, path, self.main.usage)
        self.query_one(".tail", Static).update(lines(*(Text(safe(t), style=s) for s, t in why)))

    def _message(self, text: str, style: str = "") -> None:
        self.shown = None
        self._events = []
        self.query_one(f"#{self.history_id}", ItemList).fill([])
        self.query_one(".head", Static).update(colored(text, style))
        self.query_one(f"#{self.history_id}").display = False
        self.query_one(".tail", Static).update("")

    def describe(self, path: PathKey) -> None:
        a = self.analysis
        self.shown = path
        doc = a.trace(path)
        raw = a.raw_at(path)
        head = Text(safe(path_text(path)) + "\n", style=KEY)
        for style, text in plain.about(a, path):
            head.append("\n" + safe(text), style=style)
        if plain.about(a, path):
            head.append("\n")
        if doc.present:
            head.append("\nValue   ", style=DIM)
            head.append_text(shown_value(doc.final_value, 1500))
            if not isinstance(raw, (dict, list)):
                head.append(f"  ({value_kind(raw)})", style=DIM)
            head.append("\nSet by  ", style=DIM)
            many = doc.final_source == "multiple sources"
            head.append("several places" if many else place(a, doc.final_source), style=KEY)
        else:
            head.append("\nNot in the final values.")

        ladder = build_ladder(doc, a.layers)
        found = [(r.event, r.wins) for r in ladder.rows if r.event] + [
            (e, e.status == "contributing") for e in ladder.unmatched
        ]
        self._events = [e for e, _ in found]
        rows = []
        for event, wins in found:
            where = place(a, event_location(event))
            if event.path != path:
                where += f" ({safe(event.key)})"
            value = shown_value(event.value, 200)
            style = OK if wins else DIM
            rows.append(
                (Text(">" if wins else "", style), Text(where, style), Text(value.plain, style))
            )
        table = self.query_one(f"#{self.history_id}", ItemList)
        table.display = bool(rows)
        if rows:
            head.append("\n\nSet in, last one wins", style=KEY)
        self.query_one(".head", Static).update(head)
        last = max((i for i, (_, wins) in enumerate(found) if wins), default=len(rows) - 1)
        table.fill(rows, cursor=last)
        self._show_why(path)
        self.query_one(Details).scroll_home(animate=False)

    @on(DataTable.RowHighlighted)
    def _moved(self, event: DataTable.RowHighlighted) -> None:
        index = self.listing.index
        if event.data_table is not self.listing or self.tree_mode or index is None:
            return
        if index < len(self.rows) and self.rows[index].path != self.shown:
            self.describe(self.rows[index].path)

    @on(DataTable.RowSelected)
    def _opened(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id == self.history_id:
            self.main.open_location(self._event_location(event.cursor_row))
        else:
            self._open_shown()

    def _event_location(self, index: int) -> str | None:
        return event_location(self._events[index]) if 0 <= index < len(self._events) else None

    def _open_shown(self) -> None:
        if self.shown is None:
            return
        winners = [i for i, e in enumerate(self._events) if e.status == "contributing"]
        self.main.open_location(
            self.analysis.final_location(self.shown)
            or (self._event_location(winners[-1]) if winners else None)
        )

    # ----- the tree ----------------------------------------------------------
    def focus_list(self) -> None:
        if self.tree_mode:
            self.query_one(ValueTree).focus()
        else:
            self.listing.focus()

    def _tree_title(self) -> None:
        tree = self.query_one(ValueTree)
        count = "" if tree.match_count is None else f" {tree.match_count}"
        mode = "" if tree.filter_mode == "all" else f", {tree.filter_mode}"
        self.title(f"Values{count}, tree{mode}")

    def action_toggle_tree(self) -> None:
        self.tree_mode = not self.tree_mode
        tree = self.query_one(ValueTree)
        self.listing.display = not self.tree_mode
        tree.display = self.tree_mode
        if self.tree_mode:
            if tree.analysis is None:
                tree.load(self.analysis)
            self._tree_title()
            tree.call_after_refresh(
                lambda: self._node(tree.cursor_node.data if tree.cursor_node else None)
            )
        else:
            self.refill()
        self.focus_list()

    def start_filter(self) -> None:
        if not self.tree_mode:
            super().start_filter()
            return

        def chosen(path: PathKey | None) -> None:
            if path is not None:
                tree = self.query_one(ValueTree)
                if not tree.reveal(path):
                    tree.load(self.analysis)
                    self._tree_title()
                    tree.reveal(path)
            self.focus_list()

        self.app.push_screen(PathPicker(self.analysis, "Go to a value"), chosen)

    def _node(self, data: NodeData | None) -> None:
        if self.tree_mode and data is not None and data.kind == "path" and data.path:
            self.describe(data.path)

    @on(ValueTree.NodeHighlighted)
    def _node_moved(self, event: ValueTree.NodeHighlighted) -> None:
        self._node(event.node.data)

    @on(ValueTree.NodeSelected)
    def _node_opened(self, event: ValueTree.NodeSelected) -> None:
        data: NodeData | None = event.node.data
        if data is not None and data.kind == "more":
            self.query_one(ValueTree).load_more(event.node)
        elif data is not None and data.path:
            self.describe(data.path)
            self._open_shown()


# --------------------------------------------------------------------------- unused
class UnusedView(ValuesView):
    """Values that change nothing. The ones the user set come first: those are the mistakes."""

    list_id = "un-table"
    history_id = "un-history"
    BINDINGS = [
        # Not offered here; say so instead of doing nothing.
        Binding("f", "only_in_values", "Show", show=False),
        Binding("t", "only_in_values", "Tree", show=False),
    ]

    def action_only_in_values(self) -> None:
        self.app.notify("This key works in the Values view (press 1).")

    def find_rows(self) -> list[plain.Row]:
        found = plain.unused(self.analysis, self.main.usage, self.text)
        self._word = {row.path: word for row, word in found}
        return [row for row, _ in found][: ROW_LIMIT + 1]

    def _cells(self, row: plain.Row) -> tuple[Text, ...]:
        style = DIM if row.state == plain.DEFAULT else ""
        return (
            Text(safe(row.name), style=style),
            Text(safe(row.value), style=REDACT if row.state == plain.SECRET else style),
            Text(self._word[row.path], style=style),
        )

    def empty_message(self) -> tuple[str, str]:
        usage = self.main.usage
        if usage is None:
            return "Checking: the chart is being rendered with Helm. One moment.", ""
        if not usage.ok:
            return f"Cannot tell what is unused: {safe(usage.reason)}", WARN
        if self.text:
            return "Nothing matches. Press Esc to clear the filter.", ""
        untested = usage.count(NOT_PROBED)
        if untested:
            return (
                f"Every tested value reaches the rendered chart. {untested} value(s) could "
                "not be tested; vt --usage lists them with the reason.",
                WARN,
            )
        return "Every tested value reaches the rendered chart.", OK

    def title_note(self) -> str:
        usage = self.main.usage
        untested = usage.count(NOT_PROBED) if usage is not None and usage.ok else 0
        return f", {untested} not tested" if untested else ""

    def usage_ready(self) -> None:
        self.refill()


# --------------------------------------------------------------------------- problems
class ProblemsView(View):
    list_id = "pr-table"
    BINDINGS = [Binding("i", "toggle_notes", "Notes", show=False)]

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.notes = False
        self.items: list[Diagnostic] = []

    def compose(self) -> ComposeResult:
        with Vertical(classes="list"):
            yield ItemList(Column("LEVEL", 7), Column("PROBLEM", keep="both"), id=self.list_id)
        with Details(classes="details"):
            yield Static(id="pr-detail")

    def refill(self) -> None:
        needle = self.text.lower()
        self.items = [
            d
            for d in self.bundle.diagnostics
            if (self.notes or d.severity != "info")
            and needle in (d.title + d.detail + d.category).lower()
        ]
        self.listing.fill(
            [
                (
                    Text(LEVEL_WORD[d.severity], style=LEVEL_STYLE[d.severity]),
                    Text(safe(d.title), style=LEVEL_STYLE[d.severity]),
                )
                for d in self.items
            ]
        )
        hidden = 0 if self.notes else self.bundle.count("info")
        title = f"Problems {len(self.items)}"
        if self.text:
            title += f', "{safe(self.text)}"'
        self.title(title + (f" ({hidden} notes hidden)" if hidden else ""))
        if self.items:
            self._describe(0)
            return
        if self.text:
            message = Text("Nothing matches. Press Esc to clear the filter.")
        else:
            message = colored("No errors or warnings.", OK)
            if hidden:
                message.append("\nPress i to see the notes.", style=DIM)
        self.query_one("#pr-detail", Static).update(message)

    def _describe(self, index: int) -> None:
        d = self.items[index]
        out = colored(LEVEL_WORD[d.severity], LEVEL_STYLE[d.severity])
        out.append("\n" + safe(d.title), style=KEY)
        out.append("\n\n" + safe(d.detail), style="not bold")
        out.append("\n\nWhy it matters\n", style=KEY)
        out.append(safe(d.why))
        where = self._where(d)
        if where:
            out.append("\n\nWhere   ", style=DIM)
            out.append(place(self.analysis, where), style=KEY)
        self.query_one("#pr-detail", Static).update(out)
        self.query_one(Details).scroll_home(animate=False)

    def selected_path(self) -> PathKey | None:
        index = self.listing.index
        return self.items[index].path or None if index is not None and self.items else None

    def _where(self, d: Diagnostic) -> str | None:
        """The place to open: an exact line if there is one, else the file."""
        own = None if d.category == "schema" else d.source  # a schema's source is a rule
        final = self.analysis.final_location(d.path) if d.path else None
        exact = [x for x in (own, final) if x and x.rpartition(":")[2].isdigit()]
        return next(iter(exact), None) or own or final

    @on(DataTable.RowHighlighted)
    def _moved(self, event: DataTable.RowHighlighted) -> None:
        index = self.listing.index
        if index is not None and index < len(self.items):
            self._describe(index)

    @on(DataTable.RowSelected)
    def _opened(self, event: DataTable.RowSelected) -> None:
        self.main.open_location(self._where(self.items[event.cursor_row]))

    def action_toggle_notes(self) -> None:
        self.notes = not self.notes
        self.refill()


# --------------------------------------------------------------------------- sources
class SourcesView(View):
    """Files and options in order, subcharts included; the file itself is the detail."""

    list_id = "src-layers"

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.target: Analysis | None = None
        self.layer_no = 0
        self.file: SourceView | None = None
        self._want_text = False
        self._other: list[tuple[str, str]] = []  # subcharts that give no values: (name, reason)
        self._about = Text()

    def compose(self) -> ComposeResult:
        columns = (Column("#", 2), Column("SOURCE", keep="end"), Column("SETS", 4))
        with Vertical(classes="list"):
            yield ItemList(*columns, id=self.list_id)
        with Vertical(classes="details"):
            yield SourceLines(id="src-text")
            yield Static(id="src-info")

    @property
    def details(self) -> Any:
        return self.query_one(SourceLines)

    @property
    def opened_from_elsewhere(self) -> bool:  # type: ignore[override]
        return self._want_text

    def refill(self) -> None:
        self._load(self.analysis)
        first = next((i for i, x in enumerate(self.analysis.layers) if x.kind == "default"), 0)
        self._select(first, None)

    def opened(self) -> None:
        self._want_text = False
        if self.target is not self.analysis:
            self.refill()

    def _load(self, a: Analysis) -> None:
        self.target = a
        counts: dict[str, set[PathKey]] = {}
        for path, assignment in a.result.history.events:
            counts.setdefault(assignment.source, set()).add(path)
        rows = []
        for i, layer in enumerate(a.layers):
            name = place(a, layer.label) + (f" {safe(layer.detail)}" if layer.detail else "")
            style = DIM if layer.kind in ("default", "subchart-default") else ""
            count = str(len(counts.get(layer.label, ())))
            rows.append((Text(str(i + 1), style), Text(name, style), Text(count, style)))
        self._subcharts, self._other = _subcharts(a)
        rows += [(Text("-", DIM), Text(safe(n), DIM), Text("0", DIM)) for n, _ in self._other]
        self.listing.fill(rows)

    def focus_list(self) -> None:
        # Arrive in the file when it was opened at a line; otherwise in the list.
        (self.details if self._want_text else self.listing).focus()

    def open(self, layer: int, line: int | None, target: Analysis) -> None:
        if target is not self.target:
            self._load(target)
        self._select(layer, line)
        self._want_text = True

    def _select(self, index: int, line: int | None) -> None:
        self.layer_no = index
        if self.listing.index != index:
            self.listing.move_cursor(row=index)
        self._read(index, line)

    def _read(self, index: int, line: int | None) -> None:
        a = self.target or self.analysis
        text, info = self.query_one(SourceLines), self.query_one("#src-info", Static)
        self.file = None
        if index >= len(a.layers):
            name, reason = self._other[index - len(a.layers)]
            text.load([f"# {safe(name)}", f"# {safe(reason)}"])
            self._about = Text(safe(reason))
            self.title(f"Sources {len(a.layers)}, later wins", safe(name))
            info.update(self._about)
            return
        layer = a.layers[index]
        self.title(f"Sources {len(a.layers)}, later wins", clip_left(safe(layer.display), 60))
        about = Text(f"Source {index + 1} of {len(a.layers)}", style=DIM)
        if layer.kind == "subchart-default" and layer.label in self._subcharts:
            about.append("\n" + safe(self._subcharts[layer.label]))
        if layer.file is None:
            if layer.kind == "set":
                body = [f"# command-line option {layer.label}", f"# key: {safe(layer.detail)}"]
                body.append("# (value not shown here)")
            else:
                body = ["# this source has no values file"]
            text.load(body)
        else:
            masking = (lambda p: a.is_sensitive(p)) if a.redaction_enabled else None
            self.file = load_source(layer.file, masking, layer.stamp)
            if self.file.error:
                text.load([f"# {self.file.error}"])
                about.append("\n" + self.file.error, style=ERR)
            else:
                text.load(self.file.lines, self.file.masked_lines)
            if self.file.stale:
                about.append(
                    "\nFile changed since analysis; line numbers may not match.", style=WARN
                )
            if self.file.truncated:
                about.append("\nShowing only the first 20000 lines.", style=WARN)
        self._about = about
        if line is not None and self.file is not None and not self.file.error:
            text.cursor_location = (min(line, max(0, len(self.file.lines) - 1)), 0)
        self._describe_line()

    @on(DataTable.RowHighlighted)
    def _moved(self, event: DataTable.RowHighlighted) -> None:
        index = self.listing.index
        if index is not None and index != self.layer_no:
            self._select(index, None)

    @on(DataTable.RowSelected)
    def _entered(self, event: DataTable.RowSelected) -> None:
        self.details.focus()

    @on(SourceLines.CursorMoved)
    def _line_moved(self, event: SourceLines.CursorMoved) -> None:
        self._describe_line()

    def selected_path(self) -> PathKey | None:
        found = self._line_path()
        return found[0] if found and self.target is self.analysis else None

    def _line_path(self) -> tuple[PathKey, int] | None:
        if self.file is None:
            return None
        row = self.query_one(SourceLines).cursor_location[0]
        path = self.file.line_paths.get(row)
        return (path, row) if path is not None else None

    def _describe_line(self) -> None:
        a = self.target or self.analysis
        out = self._about.copy()
        found = self._line_path()
        if found is not None and self.layer_no < len(a.layers):
            path, row = found
            out.append("\n" + safe(path_text(path)), style=KEY)
            raw = a.raw_at(path)
            if raw is MISSING:
                out.append("   not in the final values", style=DIM)
            else:
                out.append("   final value ")
                out.append_text(shown_value(a.redact(raw, path), 60))
                doc = a.trace(path)
                label = a.layers[self.layer_no].label
                mine = [e for e in doc.events if e.file == label and e.line == row + 1]
                if mine and mine[0].status == "contributing":
                    out.append("\nThis line wins.", style=OK)
                elif mine:
                    out.append(f"\nReplaced by {place(a, doc.final_source)}.")
        self.query_one("#src-info", Static).update(out)

    @on(SourceLines.TraceRequested)
    def _show_value(self, event: SourceLines.TraceRequested) -> None:
        found = self._line_path()
        a = self.target or self.analysis
        if found is None:
            self.app.notify("There is no value on this line.")
        elif a is not self.analysis:
            self.app.notify("This file belongs to the compared setup. Esc goes back.")
        elif a.raw_at(found[0]) is MISSING and not a.events_for(found[0]):
            self.app.notify("This name is not in the final values.")
        else:
            self.main.show_value(found[0])

    def start_filter(self) -> None:
        lines_ = self.query_one(SourceLines)
        start = lines_.cursor

        def live(text: str) -> None:
            needle = text.strip().lower()
            order = [*range(start, lines_.line_count), *range(0, start)]
            hit = next((i for i in order if needle in lines_.lines[i].lower()), None)
            if needle and hit is not None:
                lines_.set_cursor(hit)

        def done(text: str | None) -> None:
            if text is None:
                lines_.set_cursor(start)
            elif not any(text.strip().lower() in x.lower() for x in lines_.lines):
                self.app.notify("This text is not in this file.")
            self.details.focus()

        self.app.push_screen(PromptScreen("Find in this file", on_change=live), done)


def _subcharts(a: Analysis) -> tuple[dict[str, str], list[tuple[str, str]]]:
    """Sentences about subcharts: per source label, plus the ones that give no values."""
    labels = {layer.label for layer in a.layers}
    enabled = {sc.source_label for sc in a.subcharts_enabled}
    declared = {str(d.get("alias") or d.get("name", "?")): d for d in a.declared_dependencies}
    given: dict[str, str] = {}
    other: list[tuple[str, str]] = []
    seen: set[str] = set()
    for sc in a.subcharts_all:
        seen.add(sc.alias)
        try:
            version = load_values_file(sc.chart_dir / "Chart.yaml")[0].get("version", "?")
        except Exception:
            version = "?"
        on = sc.source_label in enabled
        about = f"Subchart {sc.name} {version}: {'on' if on else 'off'}"
        if sc.condition:
            value: Any = a.values
            for part in sc.condition.split("."):
                value = value.get(part, MISSING) if isinstance(value, dict) else MISSING
            about += f" ({sc.condition} = {compact(value) if value is not MISSING else 'not set'})"
        if on and sc.source_label in labels:
            given[sc.source_label] = about
        else:
            other.append((f"subchart {sc.alias} (off)", about))
    for name in declared:
        if name not in seen:
            other.append((f"subchart {name} (missing)", "Not in charts/. Nothing is downloaded."))
    return given, other


# --------------------------------------------------------------------------- history
class HistoryView(View):
    """Which commits changed a final value. The values are resolved again at every commit."""

    list_id = "hist-table"
    KEY_ROWS = 500  # values listed for one commit

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.loaded: dict[PathKey, History] = {}  # by what was read, see history.scope()
        self.problem = ""  # why there is no history
        self.key: PathKey = ()  # follow only this value or section
        self.rows: list[CommitChange] = []
        self.values: list[ValueChange] = []
        self._loading: set[PathKey] = set()

    def compose(self) -> ComposeResult:
        columns = (Column("DATE", 10), Column("AUTHOR", most=0.3), Column("CHANGED"))
        with Vertical(classes="list"):
            yield ItemList(*columns, id=self.list_id)
        with Details(classes="details", can_focus=True):
            yield Static(classes="head")
            yield Static(id="hist-why")
            yield ItemList(
                Column("", most=0.5, keep="both"), Column(""), header=False, id="hist-values"
            )
            yield Static(classes="tail")

    @property
    def history(self) -> History | None:
        return self.loaded.get(git_history.scope(self.key))

    @property
    def details(self) -> Any:
        table = self.query_one("#hist-values", ItemList)
        return table if table.items else self.query_one(Details)

    def switch_side(self) -> None:
        """List, values, and when it does not all fit the text around them, to scroll it."""
        details, table = self.query_one(Details), self.query_one("#hist-values", ItemList)
        if table.has_focus and details.max_scroll_y > 0:
            details.focus()
            details.scroll_home(animate=False)
        else:
            super().switch_side()

    # ----- loading -----------------------------------------------------------
    def bind_bundle(self, bundle: Bundle) -> None:
        self.bundle = bundle
        self.title("History")

    def opened(self) -> None:
        """Opened with its number: every value. Git is read only when somebody looks."""
        if self.key:
            self.key = ()
            self.text = ""
        self._load()

    def follow(self, path: PathKey) -> None:
        self.key, self.text = path, ""
        self._load()

    def _load(self) -> None:
        scope = git_history.scope(self.key)
        if scope in self.loaded or self.problem:
            self.refill()
            return
        self._message("Reading the Git history. One moment.")
        if scope in self._loading:
            return
        self._loading.add(scope)
        analysis = self.analysis

        def work() -> None:
            found, problem = None, ""
            try:
                found = git_history.load(analysis, scope)
            except git_history.NoHistory as exc:
                problem = str(exc)
            self.app.call_from_thread(self._loaded, scope, found, problem)

        self.run_worker(work, thread=True, group="history")

    def _loaded(self, scope: PathKey, found: History | None, problem: str) -> None:
        if not is_open(self):
            return
        self._loading.discard(scope)
        if found is not None:
            self.loaded[scope] = found
        self.problem = problem
        self.refill()

    # ----- the list ----------------------------------------------------------
    def refill(self) -> None:
        history = self.history
        if history is None:
            if self.problem:
                self._message(f"{self.problem}.", WARN)
            return
        needle = self.text.lower()
        found = only_changes_of(history.changes, self.key)
        self.rows = [change for change in found if needle in self._words(change)]
        self.listing.fill([self._cells(change) for change in self.rows])
        name = safe(path_text(self.key)) if self.key else ""
        title = f"History of {name}, {len(self.rows)}" if name else f"History {len(self.rows)}"
        if self.text:
            title += f', "{safe(self.text)}"'
        self.title(title + ("" if history.complete else ", older ones not read"))
        if self.rows:
            self._describe(0)
        elif self.text:
            self._message("Nothing matches. Press Esc to clear the filter.")
        elif self.key:
            self._message(f"No commit changed {name}.")
        else:
            self._message("No commit changed a value.")

    @staticmethod
    def _words(change: CommitChange) -> str:
        """What the filter looks at. Values are the shown ones, so a secret cannot be probed."""
        words = [path_text(value.path) for value in change.values]
        words += [display_side(s) for v in change.values for s in (v.before, v.after)]
        if change.commit is None:
            words.append("not committed")
        else:
            commit = change.commit
            words += [commit.id, commit.author, commit.subject, commit.date]
        return "\n".join(words).lower()

    def _cells(self, change: CommitChange) -> tuple[Text, ...]:
        commit = change.commit
        first, *more = change.values
        if change.first and more:
            what = f"first version, {len(change.values)} values"
        elif first.path == self.key:
            what = display_side(first.after) if change.first else display_change(first)
        elif more:
            what = f"{path_text(first.path)} and {len(more)} more"
        else:
            what = f"{path_text(first.path)}  {display_change(first)}"
        return (
            Text(commit.date[:10] if commit else "now", style=DIM),
            Text(safe(commit.author) if commit else "not committed", style="" if commit else WARN),
            Text(safe(what), style=DIM if change.first else ""),
        )

    # ----- the details -------------------------------------------------------
    def _message(self, text: str, style: str = "") -> None:
        self.rows = []
        self.values = []
        self.listing.fill([])
        self.query_one("#hist-values", ItemList).fill([])
        self.query_one("#hist-values").display = False
        self.query_one(".head", Static).update(colored(safe(text), style))
        self.query_one("#hist-why", Static).update("")
        self.query_one(".tail", Static).update("")

    def _describe(self, index: int) -> None:
        change = self.rows[index]
        self.values = list(change.values)[: self.KEY_ROWS]
        head = Text()
        if change.commit is None:
            head.append("Not committed yet", style=KEY)
        else:
            commit = change.commit
            head.append(safe(commit.subject), style=KEY)
            head.append(f"\n{commit.short}  {safe(commit.author)}  ", style=DIM)
            head.append(commit.date[:16].replace("T", " "), style=DIM)
        if change.skipped:
            head.append(f"\nOr in {', '.join(change.skipped)}: could not be read", style=WARN)
        self.query_one(".head", Static).update(head.append("\n"))
        table = self.query_one("#hist-values", ItemList)
        table.display = True
        table.fill(
            [
                (
                    Text(safe(path_text(v.path))),
                    Text(display_side(v.after) if change.first else display_change(v)),
                )
                for v in self.values
            ]
        )
        self._why(0)
        notes = self.history.notes if self.history is not None else []
        tail = lines(*(Text(f"Note: {safe(note)}", style=DIM) for note in notes))
        self.query_one(".tail", Static).update(tail)
        self.query_one(Details).scroll_home(animate=False)

    def _why(self, index: int) -> None:
        """The selected value, above the list: so it is in view however long the list is."""
        if index >= len(self.values):
            return
        value, count = self.values[index], len(self.values)
        out = Text(safe(path_text(value.path)), style=KEY)
        for word, side in (("Before  ", value.before), ("After   ", value.after)):
            out.append(f"\n{word}", style=DIM)
            out.append(display_side(side, 500), style="not bold")
            if side.source:
                out.append(f"  {safe(side.source)}", style=DIM)
        out.append("\nWhy     ", style=DIM)
        out.append(safe(value.reason), style="not bold")
        out.append(f"\n\nChanged {count} value{'s'[: count != 1]}", style=KEY)
        self.query_one("#hist-why", Static).update(out)

    def selected_path(self) -> PathKey | None:
        index = self.query_one("#hist-values", ItemList).index
        return self.values[index].path if index is not None and self.values else None

    def step_back(self) -> bool:
        if super().step_back():
            return True
        if self.key and not self.main._stack:
            self.key = ()
            self.refill()
            return True
        return False

    @on(DataTable.RowHighlighted)
    def _moved(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table is self.listing:
            index = self.listing.index
            if index is not None and index < len(self.rows):
                self._describe(index)
        elif event.data_table.id == "hist-values" and self.values:
            self._why(event.cursor_row)

    @on(DataTable.RowSelected)
    def _opened(self, event: DataTable.RowSelected) -> None:
        if event.data_table is self.listing:
            self.details.focus()
            return
        path = self.values[event.cursor_row].path
        if self.analysis.raw_at(path) is MISSING:
            self.app.notify("This value is not in the final values any more.")
        else:
            self.main.show_value(path)


def display_side(side: Side, limit: int = 60) -> str:
    return safe(display(side.value, limit)) if side.present else "not set"


def display_change(change: ValueChange) -> str:
    before, after = display_side(change.before, 40), display_side(change.after, 40)
    if before == after:  # two secrets, or two long lists that look the same when shortened
        return f"{after} (changed)"
    return f"{before} -> {after}"


# --------------------------------------------------------------------------- compare
class CompareView(View):
    list_id = "cmp-table"
    BINDINGS = [
        Binding("b", "choose", "Compare with", show=False),
        Binding("u", "toggle_unchanged", "Unchanged", show=False),
    ]

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.other: Analysis | None = None
        self.other_name = ""
        self.result: DiffResult | None = None
        self.show_unchanged = False
        self.entries: list[DiffEntry] = []

    def compose(self) -> ComposeResult:
        columns = (
            Column("", 1),
            Column("NAME", most=0.5),
            Column("NOW", most=0.25),
            Column("OTHER"),
        )
        with Vertical(classes="list"):
            yield ItemList(*columns, id=self.list_id)
        with Details(classes="details"):
            yield Static(id="cmp-detail")

    def bind_bundle(self, bundle: Bundle) -> None:
        self.bundle = bundle
        self.title("Compare")
        presets = comparison_presets(self.analysis.request)
        if presets:
            self._start(*presets[0])
        else:
            self._message(
                "Nothing to compare yet: only the chart defaults are used. Press b to choose."
            )

    def _message(self, text: str, style: str = "") -> None:
        self.query_one("#cmp-detail", Static).update(colored(text, style))

    def _start(self, name: str, request: Any) -> None:
        self.other_name = name
        self.other = self.result = None
        self.entries = []
        self.listing.fill([])
        self._message("Comparing...")
        redaction, helm = self.main.redaction, self.analysis.helm

        def work() -> None:
            other, message = None, ""
            try:
                other = build_bundle(request, redaction, helm).analysis
            except Exception as exc:  # AnalysisError carries a safe message
                message = getattr(exc, "message", "comparison failed")
            self.app.call_from_thread(self._done, other, message)

        self.run_worker(work, thread=True, exclusive=True, group="compare")

    def _done(self, other: Analysis | None, error: str) -> None:
        if not is_open(self):
            return
        self.other = other
        if other is None:
            self._message(f"Comparison failed: {safe(error)}", ERR)
            return
        self.result = diff_analyses(self.analysis, other)
        self.refill()

    def refill(self) -> None:
        if self.result is None:
            return
        needle = self.text.lower()
        self.entries = [
            e
            for e in self.result.entries
            if (self.show_unchanged or e.status != "unchanged")
            and (
                needle in e.key.lower()
                or needle in (e.a_shown or "").lower()
                or needle in (e.b_shown or "").lower()
            )
        ]
        rows = []
        for e in self.entries:
            style = DIM if e.status == "unchanged" else ""
            rows.append(
                (
                    Text(SYMBOL[e.status], style=style),
                    Text(safe(e.key), style=style),
                    self._cell(e.a_shown, style),
                    self._cell(e.b_shown, style),
                )
            )
        self.listing.fill(rows)
        title = f"Compare {len(rows)} with: {safe(self.other_name)}"
        if self.text:
            title += f', "{safe(self.text)}"'
        self.title(title)
        self._describe(0)

    def selected_path(self) -> PathKey | None:
        index = self.listing.index
        return self.entries[index].path if index is not None and self.entries else None

    @staticmethod
    def _cell(shown: str | None, style: str) -> Text:
        if shown is None:
            return Text("-", style=DIM)
        return Text(safe(shown), style=REDACT if shown == "<redacted>" else style)

    def _describe(self, index: int) -> None:
        if self.result is None or self.other is None:
            return
        out = Text()
        if index < len(self.entries):
            e = self.entries[index]
            words = {"added": "only in the other setup", "removed": "only in this setup"}
            out.append(safe(e.key), style=KEY)
            out.append(f"\n{words.get(e.status, e.status)}", style=DIM)
            if e.sensitive and e.status == "modified":
                out.append("\nThe value is different; both are hidden.")
            for name, shown, where, a in (
                ("Now", e.a_shown, e.a_source, self.analysis),
                ("Other", e.b_shown, e.b_source, self.other),
            ):
                out.append(f"\n\n{name.ljust(8)}", style=DIM)
                out.append(safe(shown) if shown is not None else "not set")
                if where:
                    out.append("\nSet by  ", style=DIM)
                    out.append(place(a, where), style=KEY)
        else:
            out.append("No difference." if not self.text else "Nothing matches.")
        c = self.result.counts
        out.append(
            f"\n\n+{c['added']} added  -{c['removed']} removed  ~{c['modified']} modified  "
            f"={c['unchanged']} unchanged{'' if self.show_unchanged else ' (hidden)'}",
            style=DIM,
        )
        self.query_one("#cmp-detail", Static).update(out)
        self.query_one(Details).scroll_home(animate=False)

    @on(DataTable.RowHighlighted)
    def _moved(self, event: DataTable.RowHighlighted) -> None:
        index = self.listing.index
        if index is not None and index < len(self.entries):
            self._describe(index)

    @on(DataTable.RowSelected)
    def _opened(self, event: DataTable.RowSelected) -> None:
        e = self.entries[event.cursor_row]
        if e.b_source and self.other is not None:
            self.main.open_location(e.b_source, self.other)
        else:
            self.main.open_location(e.a_source)

    def action_toggle_unchanged(self) -> None:
        self.show_unchanged = not self.show_unchanged
        self.refill()

    def action_choose(self) -> None:
        presets = comparison_presets(self.analysis.request)
        choices = [name for name, _ in presets] + ["Another list of values files..."]

        def files(text: str | None) -> None:
            if text is None:
                return
            from ..core.config import normalize_path

            chosen = tuple(normalize_path(t.strip()) for t in text.split(",") if t.strip())
            request = self.analysis.request.with_files(chosen)
            self._start(f"{len(chosen)} file(s), same --set options", request)

        def picked(index: int | None) -> None:
            if index is None:
                return
            if index < len(presets):
                self._start(*presets[index])
            else:
                title = "Values files, in order, separated by commas (empty: chart defaults)"
                self.app.push_screen(PromptScreen(title), files)

        self.app.push_screen(MenuScreen("Compare this setup with", choices), picked)


# --------------------------------------------------------------------------- help
class HelpView(View):
    list_id = "help-list"

    def compose(self) -> ComposeResult:
        with Vertical(classes="list"):
            yield ItemList(Column("TOPIC"), id=self.list_id)
        with Details(classes="details"):
            yield Static(id="help-text")

    def refill(self) -> None:
        views = [*(a for a in keymap.AREAS if a != "help"), "compare"]
        self.topics: list[tuple[str, RenderableType]] = [
            ("Keys", _rows(keymap.GLOBAL)),
            *((keymap.AREA_TITLES[v], self._about(v)) for v in views),
            ("Commands", _rows(keymap.COMMANDS)),
            ("Words and colors", _rows([(w, t) for w, _, t in keymap.WORDS], keymap.WORDS)),
            (
                "Which value wins",
                Text(
                    "From weakest to strongest:\n\n1  defaults of subcharts\n"
                    "2  the chart's own values.yaml\n3  -f files: a later file beats an earlier one\n"
                    "4  --set options beat every file"
                ),
            ),
        ]
        self.listing.fill([(Text(name),) for name, _ in self.topics])
        self.title("Help")
        self.query_one("#help-text", Static).update(self.topics[0][1])

    @staticmethod
    def _about(view: str) -> RenderableType:
        rows = keymap.VIEW_KEYS.get(view, [])
        about = Text(keymap.AREA_ABOUT[view] + "\n")
        return Group(about, _rows(rows)) if rows else about

    @on(DataTable.RowHighlighted)
    def _moved(self, event: DataTable.RowHighlighted) -> None:
        index = self.listing.index
        if index is not None and index < len(self.topics):
            self.query_one("#help-text", Static).update(self.topics[index][1])
            self.query_one(Details).scroll_home(animate=False)

    @on(DataTable.RowSelected)
    def _opened(self, event: DataTable.RowSelected) -> None:
        self.switch_side()

    def start_filter(self) -> None:
        self.app.notify("There is nothing to filter in Help.")


def _rows(pairs: list[tuple[str, str]], styles: list[tuple[str, str, str]] | None = None) -> Table:
    table = Table.grid(padding=(0, 2, 0, 0), expand=True)
    table.add_column(width=max(len(k) for k, _ in pairs), no_wrap=True)
    table.add_column(ratio=1)
    for i, (key, text) in enumerate(pairs):
        table.add_row(Text(key, style=styles[i][1] if styles else "bold cyan"), Text(text))
    return table
