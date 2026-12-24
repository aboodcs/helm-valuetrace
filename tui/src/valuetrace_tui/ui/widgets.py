"""Reusable widgets: lazy value tree, search picker, help, menu and prompt dialogs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from rich.table import Table
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.geometry import Size
from textual.message import Message
from textual.screen import ModalScreen
from textual.scroll_view import ScrollView
from textual.strip import Strip
from textual.widget import Widget
from textual.widgets import Input, OptionList, Static, Tree
from textual.widgets.option_list import Option
from textual.widgets.tree import TreeNode

from ..core.analysis import Analysis, ChildInfo
from ..core.engine_api import PathKey, path_text
from ..core.search import search_paths
from . import keys as keymap
from .text import DIM, KEY, REDACT, safe


def is_open(node: Widget) -> bool:
    """False once a screen or view is closed or being removed.

    A background thread can finish just then. Its result has nowhere to go: the parts of the
    view may be gone already, although the view itself can still be found.
    """
    return node.is_attached and not (node._closing or node._closed or node._pruning)


CHUNK = 400
EXPAND_BUDGET = 2000


@dataclass(frozen=True)
class NodeData:
    kind: str  # "path" | "more"
    path: PathKey
    offset: int = 0  # for "more": index of the first not-yet-loaded child


class ValueTree(Tree[NodeData]):
    """Lazy tree over the engine's resolved values.

    Children are created only when a node is expanded, in chunks, so very large
    maps or lists stay responsive. Structure comes from the resolved values; every
    displayed value is the redacted preview.
    """

    ICON_NODE = "> "
    ICON_NODE_EXPANDED = "v "
    BINDINGS = [
        Binding("right", "expand_or_child", "Expand", show=False),
        Binding("left", "collapse_or_parent", "Collapse", show=False),
        Binding("asterisk", "expand_children", "Expand all below", show=False),
        Binding("c", "collapse_everything", "Collapse all", show=False),
    ]

    def __init__(self, **kwargs: Any) -> None:
        super().__init__("values", **kwargs)
        self.show_root = False
        self.auto_expand = False
        self.guide_depth = 3
        self.analysis: Analysis | None = None
        self._segments: dict[PathKey, list[str | int]] = {}
        self._loaded: dict[PathKey, int] = {}
        self._matches: set[PathKey] | None = None
        self._prefixes: set[PathKey] = set()
        self.filter_mode = "all"

    # ----- loading -----------------------------------------------------------
    def load(self, analysis: Analysis, mode: str = "all") -> None:
        self.analysis = analysis
        self.filter_mode = mode
        self._matches = None
        self._prefixes = set()
        if mode == "overridden":
            self._set_matches({p for p in analysis.leaf_paths if analysis.assignment_count(p) > 1})
        elif mode == "sensitive":
            self._set_matches({p for p in analysis.leaf_paths if analysis.is_sensitive(p)})
        self.rebuild()

    def _set_matches(self, matches: set[PathKey]) -> None:
        self._matches = matches
        prefixes: set[PathKey] = set()
        for path in matches:
            for i in range(1, len(path)):
                prefixes.add(path[:i])
        self._prefixes = prefixes

    @property
    def match_count(self) -> int | None:
        return None if self._matches is None else len(self._matches)

    def _visible(self, path: PathKey) -> bool:
        if self._matches is None or path in self._matches or path in self._prefixes:
            return True
        return any(path[:i] in self._matches for i in range(1, len(path)))

    def rebuild(self) -> None:
        self.clear()
        self._segments.clear()
        self._loaded.clear()
        self.root.data = NodeData("path", ())
        if self.analysis is not None:
            self._populate(self.root)
        self.root.expand()
        self.call_after_refresh(self._first_line)

    def _first_line(self) -> None:
        if self.root.children:
            self.move_cursor(self.root.children[0])

    def _segments_for(self, path: PathKey) -> list[str | int]:
        segments = self._segments.get(path)
        if segments is None:
            assert self.analysis is not None
            segments = [
                s
                for s in self.analysis.child_segments(path)
                if self._matches is None or self._visible((*path, s))
            ]
            self._segments[path] = segments
        return segments

    def _label(self, info: ChildInfo) -> Text:
        label = Text()
        seg = f"[{info.segment}]" if isinstance(info.segment, int) else safe(str(info.segment))
        label.append(seg, style=KEY)
        if info.sensitive:
            label.append(": ")
            label.append("<redacted>", style=REDACT)
        elif info.kind in ("object", "array"):
            label.append("  " + info.preview, style=DIM)
        else:
            label.append(": ")
            label.append(info.preview, style=DIM if info.kind == "null" else "")
        return label

    def _populate(self, node: TreeNode[NodeData], more: bool = False) -> None:
        if self.analysis is None or node.data is None or node.data.kind != "path":
            return
        path = node.data.path
        segments = self._segments_for(path)
        start = self._loaded.get(path, 0)
        if start and not more:
            return
        end = min(len(segments), start + CHUNK)
        for seg in segments[start:end]:
            info = self.analysis.child_info(path, seg)
            node.add(
                self._label(info),
                data=NodeData("path", info.path),
                allow_expand=bool(info.count),
            )
        self._loaded[path] = end
        if end < len(segments):
            node.add_leaf(
                Text(f"… {len(segments) - end} more (Enter to load)", style=DIM),
                data=NodeData("more", path, end),
            )

    def load_more(self, more_node: TreeNode[NodeData]) -> None:
        data = more_node.data
        parent = more_node.parent
        if data is None or parent is None:
            return
        more_node.remove()
        self._populate(parent, more=True)

    def on_tree_node_expanded(self, event: Tree.NodeExpanded[NodeData]) -> None:
        self._populate(event.node)

    # ----- navigation --------------------------------------------------------
    def action_expand_or_child(self) -> None:
        node = self.cursor_node
        if node is None or node.data is None or node.data.kind != "path":
            return
        if node.allow_expand and not node.is_expanded:
            self._populate(node)
            node.expand()
        elif node.is_expanded and node.children:
            self.move_cursor(node.children[0])

    def action_collapse_or_parent(self) -> None:
        node = self.cursor_node
        if node is None:
            return
        if node.allow_expand and node.is_expanded:
            node.collapse()
        elif node.parent is not None and node.parent is not self.root:
            self.move_cursor(node.parent)

    def action_expand_children(self) -> None:
        node = self.cursor_node
        if node is None:
            return
        budget = [EXPAND_BUDGET]

        def walk(n: TreeNode[NodeData]) -> None:
            if budget[0] <= 0 or not n.allow_expand:
                return
            self._populate(n)
            n.expand()
            for child in list(n.children):
                budget[0] -= 1
                walk(child)

        walk(node)
        if budget[0] <= 0:
            self.app.notify(
                f"Expanded the first {EXPAND_BUDGET} nodes; expand deeper levels individually.",
                severity="warning",
            )

    def action_collapse_everything(self) -> None:
        for child in self.root.children:
            child.collapse_all()

    def reveal(self, path: PathKey) -> bool:
        """Expand ancestors as needed and move the cursor to ``path``."""
        node = self.root
        for depth in range(len(path)):
            prefix = path[: depth + 1]
            self._populate(node)
            target = self._child_for(node, prefix)
            while target is None:
                more = next((c for c in node.children if c.data and c.data.kind == "more"), None)
                if more is None:
                    return False
                self.load_more(more)
                target = self._child_for(node, prefix)
            node = target
            if depth < len(path) - 1:
                self._populate(node)
                node.expand()
        self.call_after_refresh(self._focus_node, node)
        return True

    @staticmethod
    def _child_for(node: TreeNode[NodeData], path: PathKey) -> TreeNode[NodeData] | None:
        for child in node.children:
            if child.data and child.data.kind == "path" and child.data.path == path:
                return child
        return None

    def _focus_node(self, node: TreeNode[NodeData]) -> None:
        self.move_cursor(node)
        self.scroll_to_node(node)


class PathPicker(ModalScreen["PathKey | None"]):
    """Type to search keys; Up/Down choose; Enter selects; Esc cancels."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, analysis: Analysis, title: str = "Search keys") -> None:
        super().__init__()
        self.analysis = analysis
        self.title_text = title
        self._results: list[PathKey] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="picker"):
            yield Static(
                Text(self.title_text + "   (prefix = to search values; Esc cancels)", style=DIM)
            )
            yield Input(placeholder="type part of a key path", id="picker-input")
            yield OptionList(id="picker-results")

    def on_mount(self) -> None:
        self.query_one("#picker").border_title = f" {self.title_text.lower()} "
        self.query_one(Input).focus()
        self._refresh_results("")

    def _refresh_results(self, query: str) -> None:
        self._results = search_paths(self.analysis, query, limit=200)
        results = self.query_one("#picker-results", OptionList)
        results.clear_options()
        for path in self._results:
            label = Text(path_text(path))
            label.stylize(KEY, 0, len(label))
            label.append("  " + self.analysis.preview(path, 40), style=DIM)
            results.add_option(Option(label))
        if self._results:
            results.highlighted = 0

    def on_input_changed(self, event: Input.Changed) -> None:
        self._refresh_results(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        results = self.query_one("#picker-results", OptionList)
        index = results.highlighted
        if index is not None and 0 <= index < len(self._results):
            self.dismiss(self._results[index])
        else:
            self.dismiss(None)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if 0 <= event.option_index < len(self._results):
            self.dismiss(self._results[event.option_index])

    def on_key(self, event: events.Key) -> None:
        results = self.query_one("#picker-results", OptionList)
        if event.key == "down":
            results.action_cursor_down()
            event.stop()
        elif event.key == "up":
            results.action_cursor_up()
            event.stop()

    def action_cancel(self) -> None:
        self.dismiss(None)


class MenuScreen(ModalScreen["int | None"]):
    """A small list of choices. Returns the chosen index or None."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, title: str, choices: list[str]) -> None:
        super().__init__()
        self.title_text = title
        self.choices = choices

    def compose(self) -> ComposeResult:
        with Vertical(id="menu"):
            yield Static(Text(self.title_text, style=KEY))
            yield OptionList(*[Option(Text(c)) for c in self.choices], id="menu-list")

    def on_mount(self) -> None:
        self.query_one(OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option_index)

    def action_cancel(self) -> None:
        self.dismiss(None)


class PromptScreen(ModalScreen["str | None"]):
    """Single-line text prompt. Returns the text, or None when cancelled."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, title: str, initial: str = "", on_change: Any = None) -> None:
        super().__init__()
        self.title_text = title
        self.initial = initial
        self.on_change = on_change  # called with the text on every keystroke (live filter)

    def on_input_changed(self, event: Input.Changed) -> None:
        if self.on_change is not None:
            self.on_change(event.value)

    def compose(self) -> ComposeResult:
        with Vertical(id="prompt"):
            yield Static(Text(self.title_text, style=KEY))
            yield Input(value=self.initial, id="prompt-input")

    def on_mount(self) -> None:
        self.query_one("#prompt").border_title = " filter "
        self.query_one(Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)

    def action_cancel(self) -> None:
        self.dismiss(None)


class HelpScreen(ModalScreen[None]):
    """The keys of the two start screens. The workspace has its own Help view."""

    BINDINGS = [Binding("escape,question_mark,q", "close", "Close")]

    def __init__(self, context: str) -> None:
        super().__init__()
        self.context = context

    def compose(self) -> ComposeResult:
        with Vertical(id="help-box"), VerticalScroll(id="help-body", can_focus=True):
            yield Static(self._body())

    def _body(self) -> Table:
        rows = [*keymap.VIEW_KEYS[self.context], ("Ctrl+Q", "Quit")]
        table = Table.grid(padding=(0, 2, 0, 0), expand=True)
        table.add_column(width=max(len(k) for k, _ in rows), no_wrap=True)
        table.add_column(ratio=1)
        for key, text in rows:
            table.add_row(Text(key, style="bold cyan"), Text(text))
        return table

    def on_mount(self) -> None:
        self.query_one("#help-box").border_title = " help (Esc closes) "
        self.query_one("#help-body").focus()

    def action_close(self) -> None:
        self.dismiss(None)


class SourceLines(ScrollView, can_focus=True):
    """Read-only, line-numbered file viewer with a line cursor.

    Renders only the visible lines with plain terminal styles (dim, reverse), so it
    follows the terminal's palette and stays fast for large files.
    """

    BINDINGS = [
        Binding("up", "move(-1)", "Up", show=False),
        Binding("down", "move(1)", "Down", show=False),
        Binding("pageup", "page(-1)", "Page up", show=False),
        Binding("pagedown", "page(1)", "Page down", show=False),
        Binding("home", "jump(0)", "Top", show=False),
        Binding("end", "jump(-1)", "Bottom", show=False),
        Binding("enter", "trace", "Trace", show=False),
    ]

    class CursorMoved(Message):
        pass

    class TraceRequested(Message):
        pass

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.lines: list[str] = []
        self.masked: set[int] = set()
        self.cursor = 0

    # ----- content -----------------------------------------------------------
    def load(self, lines: list[str], masked: set[int] | None = None) -> None:
        self.lines = lines
        self.masked = masked or set()
        self.cursor = 0
        width = max((len(line) for line in lines), default=0) + len(str(len(lines))) + 3
        self.virtual_size = Size(width, len(lines))
        self.scroll_to(0, 0, animate=False)
        self.refresh()

    @property
    def line_count(self) -> int:
        return len(self.lines)

    @property
    def cursor_location(self) -> tuple[int, int]:
        return (self.cursor, 0)

    @cursor_location.setter
    def cursor_location(self, location: tuple[int, int]) -> None:
        self.set_cursor(location[0])

    def set_cursor(self, row: int, notify: bool = True) -> None:
        if not self.lines:
            return
        row = max(0, min(row, len(self.lines) - 1))
        changed = row != self.cursor
        self.cursor = row
        self._keep_visible()
        self.refresh()
        if notify or changed:
            self.post_message(self.CursorMoved())

    def _keep_visible(self) -> None:
        height = max(1, self.size.height)
        top = int(self.scroll_offset.y)
        if self.cursor < top:
            self.scroll_to(y=self.cursor, animate=False)
        elif self.cursor >= top + height:
            self.scroll_to(y=self.cursor - height + 1, animate=False)

    # ----- actions -----------------------------------------------------------
    def action_move(self, delta: int) -> None:
        self.set_cursor(self.cursor + delta)

    def action_page(self, direction: int) -> None:
        self.set_cursor(self.cursor + direction * max(1, self.size.height - 1))

    def action_jump(self, where: int) -> None:
        self.set_cursor(0 if where == 0 else len(self.lines) - 1)

    def action_trace(self) -> None:
        self.post_message(self.TraceRequested())

    # ----- rendering ---------------------------------------------------------
    def render_line(self, y: int) -> Strip:
        scroll_x, scroll_y = self.scroll_offset
        index = int(scroll_y) + y
        width = self.size.width
        if index >= len(self.lines):
            return Strip.blank(width)
        gutter = len(str(len(self.lines)))
        line = Text(no_wrap=True, overflow="crop")
        line.append(f"{index + 1:>{gutter}}  ", style="dim")
        line.append(self.lines[index], style="italic" if index in self.masked else "")
        if index == self.cursor:
            line.stylize("reverse")
        segments = list(line.render(self.app.console))
        strip = Strip(segments).crop(int(scroll_x), int(scroll_x) + width)
        return strip.extend_cell_length(width)
