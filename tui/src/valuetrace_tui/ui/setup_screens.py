"""Project selection and values-file selection screens."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.widgets import Button, DirectoryTree, Input, OptionList, Static
from textual.widgets.option_list import Option

from ..core import demo
from ..core import engine_api as eng
from ..core.analysis import AnalysisError, ChartInfo, build_patterns, short_path, validate_chart
from ..core.bundle import build_bundle
from ..core.config import SET_KINDS, AnalysisRequest, SetOption, normalize_path
from ..core.discover import discover_charts, has_chart
from ..core.files import check_values_file
from . import keys as keymap
from .listing import Column, ItemList
from .main_screen import MainScreen
from .text import DIM, ERR, KEY, OK, WARN, clip, colored, safe
from .widgets import HelpScreen, is_open

SET_ORDER = {"set-json": 0, "set": 1, "set-string": 2, "set-file": 3, "set-literal": 4}


class _Tree(DirectoryTree):
    ICON_NODE = "> "
    ICON_NODE_EXPANDED = "v "
    ICON_FILE = "  "
    BINDINGS = [Binding("backspace", "parent_dir", "Parent", show=False)]

    def action_parent_dir(self) -> None:
        parent = Path(self.path).parent
        if parent != Path(self.path):
            self.path = parent
            self.reload()


class ChartTree(_Tree):
    """Directories only; marks directories that contain Chart.yaml."""

    def filter_paths(self, paths: Iterable[Path]) -> list[Path]:
        return [p for p in paths if p.is_dir() and not p.name.startswith(".")]

    def render_label(self, node, base_style, style) -> Text:  # type: ignore[no-untyped-def]
        label = super().render_label(node, base_style, style)
        data = node.data
        if data is not None and has_chart(Path(data.path)):
            label.append("  [chart]", style="bold")
        return label


def _tree_root(chart: Path) -> Path:
    """Show the chart's parent folder: values files usually sit next to the chart, not inside."""
    parent = chart.parent
    if parent == chart or parent == Path.home() or parent == Path(parent.anchor):
        return chart
    return parent


def _nearby_values_files(chart: Path) -> list[Path]:
    found: list[Path] = []
    for folder in (chart, chart.parent):
        try:
            for p in sorted(folder.iterdir()):
                is_values = p.suffix.lower() in (".yaml", ".yml") and "values" in p.name.lower()
                if p.is_file() and is_values and p != chart / "values.yaml":
                    found.append(p)
        except OSError:
            continue
    return found


class FileTree(_Tree):
    """Directories plus YAML/JSON files (the user still adds each file explicitly)."""

    def filter_paths(self, paths: Iterable[Path]) -> list[Path]:
        return [
            p
            for p in paths
            if not p.name.startswith(".")
            and (p.is_dir() or p.suffix.lower() in (".yaml", ".yml", ".json"))
        ]


class ProjectScreen(Screen[None]):
    BINDINGS = [
        Binding("question_mark", "help", "Help", show=False),
        Binding("ctrl+q", "app.quit", "Quit", priority=True, show=False),
    ]

    def compose(self) -> ComposeResult:
        yield Static(
            Text.assemble(
                ("ValueTrace  -  step 1 of 2: choose your Helm chart\n", KEY),
                (
                    "Type the chart folder (the one with Chart.yaml) or pick it below, then press Enter.",
                    DIM,
                ),
            ),
            id="p-title",
        )
        yield Input(value=str(Path.cwd()), id="p-path", placeholder="path to a chart directory")
        yield Static(id="p-status")
        yield OptionList(id="p-found")
        yield Static(Text("Recent projects", style=DIM), id="p-recent-title")
        yield OptionList(id="p-recent")
        yield Static(Text("Browse (Backspace: parent directory)", style=DIM), id="p-browse-title")
        yield ChartTree(Path.cwd(), id="p-tree")
        yield Static(Text(keymap.FOOTER["project"], style=DIM), id="p-footer")

    def __init__(self, hint: str = "") -> None:
        super().__init__()
        self._hint = hint
        self._found: list[Path] = []

    def _scan(self) -> None:
        """Look for charts in the background (folder names only, never file contents)."""
        start = normalize_path(self.query_one("#p-path", Input).value.strip() or ".")
        roots = [start if start.is_dir() else Path.cwd(), Path.cwd(), Path.home()]
        charts = discover_charts(roots)
        self.app.call_from_thread(self._show_found, charts)

    def _show_found(self, charts: list[Path]) -> None:
        if not is_open(self):
            return
        box = self.query_one("#p-found", OptionList)
        box.clear_options()
        self._found = []
        shipped = has_chart(demo.SHOP)
        if shipped:
            self._found.append(demo.SHOP)
            box.add_option(Option(Text("Try the built-in demo: who broke production?", style=KEY)))
        for chart in charts:
            if chart in self._found:
                continue
            self._found.append(chart)
            box.add_option(Option(Text(safe(str(chart)))))
        if len(self._found) == int(shipped):
            box.add_option(
                Option(Text("No Helm charts found nearby. Type a path above.", style=DIM))
            )
        box.border_subtitle = f" {len(charts)} found - Enter to open "
        if self._found:
            # clear_options() dropped the highlight; without one, Tab then Enter did nothing.
            box.highlighted = 0

    @on(OptionList.OptionSelected, "#p-found")
    def _pick_found(self, event: OptionList.OptionSelected) -> None:
        if event.option_index < len(self._found):
            chart = self._found[event.option_index]
            if chart == demo.SHOP:
                chart = demo.folder() or chart
                self.app.initial_files = (chart / "prod.yaml",)  # type: ignore[attr-defined]
                self.app.autorun = True  # type: ignore[attr-defined]
            self.query_one("#p-path", Input).value = str(chart)
            self._proceed(str(chart))

    def on_mount(self) -> None:
        session = self.app.session  # type: ignore[attr-defined]
        found = self.query_one("#p-found", OptionList)
        found.border_title = " charts found near you "
        found.add_option(Option(Text("Looking for charts...", style=DIM)))
        self.run_worker(self._scan, thread=True, exclusive=True)
        recent = self.query_one("#p-recent", OptionList)
        for item in session.recent:
            label = Text(safe(item.chart))
            label.append(f"   {len(item.files)} file(s)", style=DIM)
            recent.add_option(Option(label))
        if not session.recent:
            self.query_one("#p-recent-title").display = False
            recent.display = False
        self.query_one("#p-tree").border_title = " browse "
        self.query_one("#p-recent").border_title = " recent projects "
        self.query_one("#p-path").border_title = " chart directory "
        self.query_one("#p-path", Input).focus()
        self._validate(self.query_one("#p-path", Input).value)
        if self._hint:
            self.query_one("#p-status", Static).update(colored(self._hint, WARN))

    def _validate(self, text: str) -> ChartInfo | None:
        status = self.query_one("#p-status", Static)
        if not text.strip():
            status.update(Text("Enter a path to a chart directory.", style=DIM))
            return None
        try:
            info = validate_chart(normalize_path(text.strip()))
        except AnalysisError as exc:
            status.update(colored(safe(exc.message), WARN))
            return None
        status.update(colored(f"OK: chart {safe(info.name)} {safe(info.version)}", OK))
        return info

    @on(Input.Changed, "#p-path")
    def _changed(self, event: Input.Changed) -> None:
        self._validate(event.value)

    @on(Input.Submitted, "#p-path")
    def _submitted(self, event: Input.Submitted) -> None:
        self._proceed(event.value)

    def _proceed(self, text: str) -> None:
        info = self._validate(text)
        if info is not None:
            self.app.push_screen(ConfigScreen(info))

    @on(OptionList.OptionSelected, "#p-recent")
    def _recent(self, event: OptionList.OptionSelected) -> None:
        item = self.app.session.recent[event.option_index]  # type: ignore[attr-defined]
        self.query_one("#p-path", Input).value = item.chart
        self._proceed(item.chart)

    @on(DirectoryTree.NodeHighlighted, "#p-tree")
    def _browse(self, event: DirectoryTree.NodeHighlighted) -> None:
        if event.node.data is not None:
            self.query_one("#p-path", Input).value = str(event.node.data.path)

    @on(DirectoryTree.DirectorySelected, "#p-tree")
    def _dir_selected(self, event: DirectoryTree.DirectorySelected) -> None:
        if has_chart(Path(event.path)):
            self._proceed(str(event.path))

    def action_help(self) -> None:
        self.app.push_screen(HelpScreen("project"))


class ConfigScreen(Screen[None]):
    """Choose and order values files and --set options, then confirm and analyze."""

    BINDINGS = [
        Binding("escape", "back", "Back", show=False),
        Binding("ctrl+r", "analyze", "Analyze", priority=True, show=False),
        Binding("ctrl+q", "app.quit", "Quit", priority=True, show=False),
        Binding("question_mark", "help", "Help", show=False),
        Binding("q", "app.quit", "Quit", show=False),
        Binding("a", "add_highlighted", "Add", show=False),
        Binding("d", "remove", "Remove", show=False),
        Binding("delete", "remove", "Remove", show=False),
        Binding("K", "move(-1)", "Move up", show=False),
        Binding("J", "move(1)", "Move down", show=False),
        Binding("shift+up", "move(-1)", "Move up", show=False),
        Binding("shift+down", "move(1)", "Move down", show=False),
    ]

    def __init__(self, chart: ChartInfo) -> None:
        super().__init__()
        self.chart = chart
        self.files: list[Path] = []
        self.sets: list[SetOption] = []
        self._busy = False
        self._note = ""

    def compose(self) -> ComposeResult:
        yield Static(id="c-title")
        with Horizontal(id="c-body"):
            with Vertical(id="c-left"):
                yield Static(
                    Text("Your files. Move with Up/Down, press Enter to add one.", style=DIM)
                )
                yield FileTree(_tree_root(self.chart.path), id="c-tree")
            with Vertical(id="c-right"):
                yield Static(
                    Text(
                        "Add the same files you give helm with -f, in the same order. "
                        "A later file wins over an earlier one.",
                        style=DIM,
                    )
                )
                columns = (Column("#", 2), Column("KIND", 13), Column("SOURCE", keep="end"))
                yield ItemList(*columns, id="c-sel")
        yield Input(
            id="c-add",
            placeholder="type a file path, or  --set key=value  then press Enter",
        )
        yield Static(id="c-msg")
        yield Button("Analyze  (Ctrl+R)", id="c-run")
        yield Static(Text(keymap.FOOTER["config"], style=DIM), id="c-footer")

    def on_mount(self) -> None:
        self.query_one("#c-left").border_title = " files "
        self.query_one("#c-right").border_title = " selection (lowest to highest precedence) "
        self.query_one("#c-add").border_title = " add file or --set "
        app = self.app
        initial_files = list(getattr(app, "initial_files", ()))
        initial_sets = list(getattr(app, "initial_sets", ()))
        if initial_files or initial_sets:
            self.files, self.sets = initial_files, initial_sets
            app.initial_files, app.initial_sets = (), ()  # type: ignore[attr-defined]
        else:
            saved = app.session.lookup(self.chart.path)  # type: ignore[attr-defined]
            if saved:
                restored = [Path(f) for f in saved.files if Path(f).is_file()]
                if restored:
                    self.files = restored
                    self._note = "Restored previous file order from the session (--set options are never saved)."
        title = Text()
        title.append("step 2 of 2: choose values files   ", style=KEY)
        title.append(f"{self.chart.name} {self.chart.version}", style="bold")
        title.append(f"   {self.chart.path}", style=DIM)
        self.query_one("#c-title", Static).update(title)
        self._refresh()
        nearby = _nearby_values_files(self.chart.path)
        if nearby and not self.files and not self._note:
            names = ", ".join(p.name for p in nearby[:6])
            self._note = (
                f"Found values files nearby: {names}  (select one in the tree, Enter adds it)"
            )
        self._message(self._note, DIM)
        if nearby and not self.files:
            self.query_one("#c-tree").focus()  # the files are right there: just press Enter
        else:
            self.query_one("#c-add", Input).focus()
        if getattr(app, "autorun", False):
            app.autorun = False  # type: ignore[attr-defined]
            self.call_after_refresh(self.action_analyze)

    # ----- selection model ---------------------------------------------------
    def _ordered_sets(self) -> list[SetOption]:
        return sorted(self.sets, key=lambda s: SET_ORDER[s.kind])  # stable: engine order

    def _display_set(self, option: SetOption) -> str:
        """Show a --set option without exposing values whose key looks sensitive."""
        key, sep, _value = option.raw.partition("=")
        if not sep:
            return option.raw
        patterns = build_patterns(self.app.redaction)  # type: ignore[attr-defined]
        if (
            patterns is not None
            and eng.redact_value(0, tuple(key.split(".")), patterns) == eng.REDACTED
        ):
            return f"{key}=<redacted>"
        return clip(option.raw, 70)

    def _refresh(self, keep: int | None = None) -> None:
        rows = [("default", Text("chart defaults (values.yaml)  (fixed, lowest)", style=DIM))]
        rows += [("values file", Text(safe(short_path(f, self.chart.path)))) for f in self.files]
        rows += [(o.flag, Text(safe(self._display_set(o)))) for o in self._ordered_sets()]
        table = self.query_one("#c-sel", ItemList)
        table.fill(
            [(Text(str(n)), Text(kind), source) for n, (kind, source) in enumerate(rows, 1)],
            cursor=table.cursor_row if keep is None else keep,
        )

    def _message(self, text: str, style: str = "") -> None:
        self.query_one("#c-msg", Static).update(colored(text, style))

    # ----- adding ------------------------------------------------------------
    def _add_file(self, path: Path) -> None:
        check = check_values_file(path, self.chart.path)
        if not check.ok:
            self._message(check.message, ERR)
            return
        self.files.append(path)
        self._refresh(len(self.files))
        note = f"Added {path.name} at position {len(self.files) + 1}. {check.message}."
        if check.warning:
            note += f" Note: {check.warning}."
        self._message(note, WARN if check.warning else OK)

    def _add_set(self, kind: str, raw: str) -> None:
        json_object = kind == "set-json" and raw.strip().startswith("{")
        if "=" not in raw and not json_object:
            self._message(f"--{kind} needs KEY=VALUE", ERR)
            return
        option = SetOption(kind, raw)
        major = self.app.helm.major  # type: ignore[attr-defined]
        try:
            eng.parse_all_set_arguments(
                **{f"{kind.replace('-', '_')}_args": [raw]}, helm_major_version=major
            )
        except eng.ValueTraceError as exc:
            self._message(safe(str(exc)), ERR)
            return
        self.sets.append(option)
        self._refresh()
        self._message(f"Added {option.flag}. Set options apply after all files.", OK)

    @on(Input.Submitted, "#c-add")
    def _submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        if not text:
            return
        if text.startswith("--"):
            flag, _, rest = text.partition(" ")
            kind = flag[2:]
            if kind not in SET_KINDS:
                self._message(
                    f"Unknown option {flag}; use one of {', '.join('--' + k for k in SET_KINDS)}",
                    ERR,
                )
                return
            self._add_set(kind, rest.strip())
        else:
            self._add_file(normalize_path(text))
        event.input.value = ""

    @on(DirectoryTree.FileSelected, "#c-tree")
    def _file_selected(self, event: DirectoryTree.FileSelected) -> None:
        self._add_file(Path(event.path))

    def action_add_highlighted(self) -> None:
        tree = self.query_one("#c-tree", FileTree)
        if not tree.has_focus:
            return
        node = tree.cursor_node
        if node is not None and node.data is not None and Path(node.data.path).is_file():
            self._add_file(Path(node.data.path))

    # ----- editing -----------------------------------------------------------
    def _selected(self) -> int | None:
        """The selected row, or None (with a hint) when the selection list is not in use."""
        table = self.query_one("#c-sel", ItemList)
        if not table.has_focus:
            self._message("First press Tab until your selection is marked.", DIM)
            return None
        return table.index

    def action_remove(self) -> None:
        row = self._selected()
        if row is None:
            return
        if row == 0:
            self._message("The chart defaults are always used; they cannot be removed.", DIM)
            return
        if row <= len(self.files):
            del self.files[row - 1]
        else:
            self.sets.remove(self._ordered_sets()[row - 1 - len(self.files)])
        self._refresh(row)
        self._message("Removed.", DIM)

    def action_move(self, delta: int) -> None:
        row = self._selected()
        if row is None:
            return
        if not 1 <= row <= len(self.files):
            self._message(
                "Only values files can be moved; --set options follow Helm's fixed order.", DIM
            )
            return
        i, j = row - 1, row - 1 + delta
        if not 0 <= j < len(self.files):
            self._message("This file is already at the end of the list.", DIM)
            return
        self.files[i], self.files[j] = self.files[j], self.files[i]
        self._refresh(j + 1)
        self._message("Moved. Later files override earlier ones.", DIM)

    # ----- running -----------------------------------------------------------
    def action_analyze(self) -> None:
        if self._busy:
            return
        app = self.app
        request = AnalysisRequest(
            chart=self.chart.path,
            values_files=tuple(self.files),
            set_options=tuple(self.sets),
            reference_values=app.options.reference_values,  # type: ignore[attr-defined]
            deny_source=tuple(app.options.deny_source),  # type: ignore[attr-defined]
            deny_cli_overrides=app.options.deny_cli_overrides,  # type: ignore[attr-defined]
        )
        redaction, helm = app.redaction, app.helm  # type: ignore[attr-defined]
        self._busy = True
        self._message("Analyzing...", DIM)

        def work() -> None:
            try:
                bundle = build_bundle(request, redaction, helm)
                self.app.call_from_thread(self._finished, bundle, request, None)
            except AnalysisError as exc:
                self.app.call_from_thread(self._finished, None, request, exc.message)

        self.run_worker(work, thread=True, exclusive=True, group="analysis")

    def _finished(self, bundle, request: AnalysisRequest, error: str | None) -> None:  # type: ignore[no-untyped-def]
        if not is_open(self):  # the user went back: do not open the result over that
            return
        self._busy = False
        if bundle is None:
            self._message(f"Analysis failed: {error}", ERR)
            return
        # The copy of a pipe is gone after this run: nothing to open next time.
        kept = tuple(f for f in request.values_files if not eng.is_piped(f))
        if not demo.is_demo(request.chart):  # it is gone after this run
            self.app.session.remember(request.chart, kept)  # type: ignore[attr-defined]
        self._message("")
        self.app.push_screen(MainScreen(bundle, self.app.redaction))  # type: ignore[attr-defined]

    @on(Button.Pressed, "#c-run")
    def _pressed(self, event: Button.Pressed) -> None:
        self.action_analyze()

    def action_back(self) -> None:
        self.app.pop_screen()

    def action_help(self) -> None:
        self.app.push_screen(HelpScreen("config"))
