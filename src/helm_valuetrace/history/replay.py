"""When did a value change, and which commit changed it?

``git blame`` shows who wrote the lines a file has now. That is not who changed the value:
when a commit deletes ``replicas: 5`` from ``prod.yaml``, the chart's default takes over and
no line is left to blame. So nothing is guessed from lines here: the values are resolved again
at every commit that touches the inputs, with the same engine as the main command, and two
results are compared.

The search goes back from the newest commit and follows every value on its own. At a merge a
value is followed into the side it came from, so the commit that is named is the one that
changed the value, not the merge that brought it in.
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

from helm_valuetrace.analysis.secrets import REDACTED, redact_value, with_context
from helm_valuetrace.core import (
    MISSING,
    _lookup,
    final_assignment,
    flatten_values,
    load_values_file,
    removed_by_null,
    trace_values,
)
from helm_valuetrace.diff import _equal_values
from helm_valuetrace.exceptions import ChartError, ValueTraceError
from helm_valuetrace.models import (
    Assignment,
    PathKey,
    SourceType,
    SubchartInfo,
    TraceResult,
    path_text,
)
from helm_valuetrace.parsers.yaml_loader import collect_rounded_numbers, helm3_values_documents
from helm_valuetrace.snapshot import SnapshotError, capture_inputs
from helm_valuetrace.subcharts import _validate_dependencies_metadata, discover_subcharts
from helm_valuetrace.values_args import is_piped, values_label

from .git import Commit, Entry, GitError, Repository

KEPT_STATES = 64  # resolved values kept in memory
MAX_STATES = 5000  # different inputs that are resolved in one run
MAX_CHARTS_FILES = 4096
MAX_CHARTS_BYTES = 64 * 1024 * 1024
_PACKAGE = re.compile(r"(.+?)-(v?\d+\.\d+\.\d+.*)\.tgz")


@dataclass(frozen=True)
class HistoryRequest:
    chart: Path
    values_files: tuple[Path, ...] = ()
    set_entries: tuple[Any, ...] = ()  # parsed --set options, the same at every commit
    key: PathKey = ()  # one value, or a section; empty: every value
    helm_major_version: int | None = None
    patterns: tuple[str, ...] | None = None  # None: secrets are shown
    limit: int | None = None  # stop after this many commits that changed something
    shown_chart: str | None = None  # instead of the path of the chart, in what is shown
    shown_files: tuple[str, ...] | None = None  # the same for the -f files

    @property
    def labels(self) -> list[str]:
        """How each -f file is shown; a file that is given twice gets a number."""
        seen: dict[str, int] = {}
        unique = []
        for label in self.shown_files or [values_label(path) for path in self.values_files]:
            seen[label] = seen.get(label, 0) + 1
            unique.append(label if seen[label] == 1 else f"{label} [{seen[label]}]")
        return unique

    @property
    def chart_label(self) -> Path:
        return self.chart if self.shown_chart is None else Path(self.shown_chart)


@dataclass(frozen=True)
class Side:
    """A value before or after a commit; secrets are already hidden."""

    present: bool
    value: Any = None
    source: str | None = None


ABSENT = Side(False)


@dataclass(frozen=True)
class ValueChange:
    path: PathKey
    before: Side
    after: Side
    reason: str


@dataclass(frozen=True)
class CommitChange:
    commit: Commit | None  # None: changes in the working folder, not committed yet
    values: tuple[ValueChange, ...]
    first: bool = False  # the first version: there is nothing before it to compare with
    skipped: tuple[str, ...] = ()  # commits just before it that could not be read


@dataclass
class History:
    changes: list[CommitChange] = field(default_factory=list)  # newest first
    current: dict[PathKey, Side] = field(default_factory=dict)
    commits: int = 0  # commits read that touch the chart's values
    complete: bool = True  # False when it stopped before the first commit
    notes: list[str] = field(default_factory=list)
    head: str = ""
    branch: str = ""


# --------------------------------------------------------------------------- one state
@dataclass
class _State:
    """The final values at one commit, or in the working folder."""

    result: TraceResult | None = None  # None: there is no chart here
    ranks: dict[str, int] = field(default_factory=dict)  # values file or option -> its place
    default_label: str = ""
    error: str = ""

    def leaves(self, key: PathKey) -> dict[PathKey, Any]:
        if self.result is None:
            return {}
        if key:
            value = _lookup(self.result.values, key)
            return {} if value is MISSING else flatten_values(value, key)
        found = flatten_values(self.result.values)
        return {path: value for path, value in found.items() if not self._is_copy(path, value)}

    def _is_copy(self, path: PathKey, value: Any) -> bool:
        """Helm gives every subchart a copy of ``global``; the original is enough."""
        assert self.result is not None
        if "global" not in path[1:]:
            return False
        original = _lookup(self.result.values, path[path.index("global", 1) :])
        return value == {} or (original is not MISSING and _equal_values(value, original))

    def winner(self, path: PathKey) -> Assignment | None:
        """The assignment that gave the value; of a list item, that of the list."""
        if self.result is None:
            return None
        for length in range(len(path), 0, -1):
            found = final_assignment(path[:length], self.result.history)
            if found is not None:
                return found
        return None

    def rank(self, assignment: Assignment) -> int:
        """Its place in Helm's order: subcharts, the chart, -f files, --set options."""
        if assignment.source_type in (SourceType.DEFAULT, SourceType.DEPENDENCY):
            return 1 if assignment.source == self.default_label else 0
        return self.ranks.get(assignment.source, 1000)


EMPTY = _State()


@dataclass(frozen=True)
class _Names:
    """What the inputs are called in the repository, which a rename changes on the way back."""

    chart: str
    files: tuple[str | None, ...]  # None: not in this repository, the same at every commit

    def inside(self, name: str) -> str:
        return f"{self.chart}/{name}" if self.chart != "." else name

    def paths(self) -> list[str]:
        own = ("Chart.yaml", "values.yaml", "requirements.yaml", "charts")
        return [*map(self.inside, own), *(name for name in self.files if name is not None)]


class _Copy(NamedTuple):
    """A chart in today's charts/ folder that is not in Git."""

    path: Path
    version: str


# Which values are still followed at a commit: all but some, or only some.
@dataclass(frozen=True)
class _Followed:
    all_but: bool
    paths: frozenset[PathKey] = frozenset()

    def __contains__(self, path: PathKey) -> bool:
        return (path in self.paths) != self.all_but

    def __bool__(self) -> bool:
        return self.all_but or bool(self.paths)

    def __or__(self, other: _Followed) -> _Followed:
        if self.all_but and other.all_but:
            return _Followed(True, self.paths & other.paths)
        if self.all_but or other.all_but:
            everything, some = (self, other) if self.all_but else (other, self)
            return _Followed(True, everything.paths - some.paths)
        return _Followed(False, self.paths | other.paths)


class _Graph:
    """The commits of one ``git log``, read only as far as somebody asks."""

    def __init__(self, stream: Iterator[Commit]) -> None:
        self._stream = stream
        self._known: dict[str, Commit] = {}
        self._order: list[Commit] = []

    def _more(self) -> bool:
        commit = next(self._stream, None)
        if commit is None:
            return False
        self._known[commit.id] = commit
        self._order.append(commit)
        return True

    def get(self, commit: str) -> Commit | None:
        while commit not in self._known:
            if not self._more():
                return None
        return self._known[commit]

    def __iter__(self) -> Iterator[Commit]:
        position = 0
        while position < len(self._order) or self._more():
            yield self._order[position]
            position += 1


# --------------------------------------------------------------------------- the reader
class _Reader:
    def __init__(
        self,
        request: HistoryRequest,
        repository: Repository,
        folder: Path,
        stopped: Callable[[], bool] = lambda: False,
    ) -> None:
        self.request = request
        self.repository = repository
        self.stopped = stopped
        self.folder = folder  # private and temporary
        self.chart = request.chart.resolve()
        self.history = History()
        self._states: OrderedDict[tuple, _State] = OrderedDict()
        self._resolved = 0
        self._files: OrderedDict[tuple[str, str], tuple] = OrderedDict()
        self._subcharts: OrderedDict[tuple, list[SubchartInfo]] = OrderedDict()
        self._copies = 0
        self._stubs: dict[str, None] = {}  # dependencies whose own values are not known

        inside = repository.relative(self.chart)
        constants, files = [], []
        for path, shown in zip(request.values_files, request.labels, strict=True):
            name = None if is_piped(path) else repository.relative(path.resolve())
            if name is not None and not repository.tracked(name) and repository.is_ignored(name):
                name = None
            if name is None:
                constants.append(shown)
            files.append(name)
        self.names = _Names(inside, tuple(files)) if inside is not None else None
        if constants:
            self.history.notes.append(
                f"Not in this Git repository, so the content of today is used at every commit: "
                f"{', '.join(constants)}"
            )
        self._labels = request.labels
        self._untracked_charts = self._find_untracked_charts()
        self._constants: dict[str, tuple] = {}
        self.side_by_side = False  # commits of two branches were not found in one order

    # ----- reading inputs ----------------------------------------------------
    def _find_untracked_charts(self) -> dict[str, _Copy]:
        """Dependencies in charts/ that are not in Git (most people ignore that folder)."""
        folder = self.chart / "charts"
        if self.names is None or not folder.is_dir():
            return {}
        prefix = self.names.inside("charts") + "/"
        known = {
            name[len(prefix) :].split("/")[0]
            for name in self.repository.tracked(prefix.rstrip("/"))
        }
        found = {}
        for entry in sorted(folder.iterdir()):
            if entry.name in known or entry.name.startswith((".", "_")) or entry.is_symlink():
                continue
            package = _PACKAGE.fullmatch(entry.name)
            if entry.is_dir() and (entry / "Chart.yaml").is_file():
                metadata = load_values_file(entry / "Chart.yaml")[0]
                name, version = str(metadata.get("name")), str(metadata.get("version"))
                found[name] = _Copy(entry, version)
            elif package and entry.is_file():
                found[package[1]] = _Copy(entry, package[2])
        return found

    def _new_folder(self) -> Path:
        self._copies += 1
        path = self.folder / str(self._copies)
        path.mkdir(mode=0o700)
        return path

    def _values(self, entry: Entry, label: str) -> tuple[dict, dict, dict]:
        """One values file of a commit. The same content is read only once."""
        known = self._files.get((entry.id, label))
        if known is None:
            path = self.folder / "file.yaml"
            path.write_bytes(self.repository.read(entry.id, entry.size))
            known = self._files[entry.id, label] = load_values_file(path, display_path=label)
            if len(self._files) > 4 * KEPT_STATES:
                self._files.popitem(last=False)
        self._files.move_to_end((entry.id, label))
        return known

    def _write_dependencies(self, tree: str, target: Path) -> None:
        """Copy the charts/ folder of a commit to *target*."""
        files = self.repository.files(tree)
        if len(files) > MAX_CHARTS_FILES or sum(size for *_, size in files) > MAX_CHARTS_BYTES:
            raise ChartError("charts/ is too large to read from Git")
        links = []
        for mode, blob, name, size in files:
            parts = Path(name).parts
            if ".." in parts or Path(name).is_absolute() or ".git" in parts:
                raise ChartError("charts/ has a file with an unsafe name")
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            data = self.repository.read(blob, size)
            if mode == "120000":
                links.append((path, data))
            else:
                path.write_bytes(data)
        # After every file, so that no file is ever written through a link.
        for path, data in links:
            path.symlink_to(data.decode("utf-8", "surrogateescape"))

    def _add_missing(self, chart: Path) -> None:
        """Dependencies that Chart.yaml names and charts/ does not have.

        Helm refuses such a chart. Here one old commit must not end the search, so today's
        copy is used, or else an empty chart: then only that chart's own defaults are missing.
        """
        folder = chart / "charts"
        have = set()
        for entry in folder.iterdir() if folder.is_dir() else ():
            package = _PACKAGE.fullmatch(entry.name)
            if package:
                have.add(package[1])
            elif (entry / "Chart.yaml").is_file():
                have.add(load_values_file(entry / "Chart.yaml")[0].get("name"))
        dependencies = _validate_dependencies_metadata(chart) or []
        missing = [d for d in dependencies if d["name"] not in have]
        for dependency in missing:
            name = dependency["name"]
            if Path(name).name != name or name in (".", ".."):
                raise ChartError("Chart.yaml has a dependency with an unsafe name")
            copy = self._untracked_charts.get(name)
            # The declared range may not fit today's copy. Its place among the values does not
            # depend on the version, so the private Chart.yaml asks for the one that is there.
            dependency["version"] = copy.version if copy else "0.0.0"
            if name in have:
                continue  # the same chart under a second alias
            have.add(name)
            folder.mkdir(exist_ok=True)
            if copy is None:
                (folder / name).mkdir()
                metadata = {"apiVersion": "v2", "name": name, "version": "0.0.0"}
                (folder / name / "Chart.yaml").write_text(json.dumps(metadata), encoding="utf-8")
                self._stubs[name] = None
            elif copy.path.is_dir():
                shutil.copytree(copy.path, folder / name, symlinks=True)
            else:
                shutil.copyfile(copy.path, folder / copy.path.name)
        if missing:
            metadata = {**load_values_file(chart / "Chart.yaml")[0], "dependencies": dependencies}
            (chart / "Chart.yaml").write_text(json.dumps(metadata), encoding="utf-8")
            (chart / "requirements.yaml").unlink(missing_ok=True)

    def _find_subcharts(self, chart: Path) -> list[SubchartInfo]:
        """Every subchart of the private copy *chart*, with its values."""
        self._add_missing(chart)
        try:
            # Follows links inside the chart and refuses the ones that leave it.
            with capture_inputs(chart, apply_helmignore=False) as inputs:
                return discover_subcharts(
                    inputs.chart,
                    displayed_chart=self.request.chart_label,
                    unpack_to=self._new_folder(),
                )
        except SnapshotError as error:
            raise ChartError(getattr(error, "detail", None) or str(error)) from None

    def _committed_subcharts(self, entries: dict[str, Entry | None]) -> list[SubchartInfo]:
        key = tuple(entry and entry.id for entry in entries.values())
        found = self._subcharts.get(key)
        if found is None:
            chart = self._new_folder()
            try:
                for name in ("Chart.yaml", "requirements.yaml"):
                    entry = entries[name]
                    if entry is not None:
                        (chart / name).write_bytes(self.repository.read(entry.id, entry.size))
                charts = entries["charts"]
                if charts is not None and charts.kind == "tree":
                    self._write_dependencies(charts.id, chart / "charts")
                found = self._subcharts[key] = self._find_subcharts(chart)
            finally:
                shutil.rmtree(chart, ignore_errors=True)
            if len(self._subcharts) > KEPT_STATES:
                self._subcharts.popitem(last=False)
        self._subcharts.move_to_end(key)
        return found

    # ----- resolving ---------------------------------------------------------
    def _resolve(
        self,
        defaults: tuple[dict, dict, dict],
        files: list[tuple[str, tuple[dict, dict, dict]]],
        subcharts: list[SubchartInfo],
        default_label: str,
    ) -> _State:
        values, lines, cols = defaults
        ranks = {label: 2 + index for index, label in enumerate(self._labels)}
        ranks.update({e.source_label: 500 for e in self.request.set_entries})
        result = trace_values(
            values,
            default_label,
            lines,
            [
                (data, label, data_lines, data_cols)
                for label, (data, data_lines, data_cols) in files
            ],
            helm_major_version=self.request.helm_major_version,
            default_cols=cols,
            extra_set_entries=list(self.request.set_entries) or None,
            subcharts=subcharts,
            find_unknown=False,
        )
        return _State(result, ranks, default_label)

    @property
    def _default_label(self) -> str:
        return str(self.request.chart_label / "values.yaml")

    def working_folder(self) -> _State:
        """The files as they are now, committed or not."""
        chart = self.request.chart
        try:
            files = [
                (label, load_values_file(path.resolve(), display_path=label))
                for label, path in zip(self._labels, self.request.values_files, strict=True)
            ]
            with capture_inputs(chart.resolve()) as inputs:
                defaults = load_values_file(
                    inputs.chart / "values.yaml", missing_ok=True, display_path=self._default_label
                )
                self._add_missing(inputs.chart)
                subcharts = discover_subcharts(
                    inputs.chart,
                    displayed_chart=self.request.chart_label,
                    unpack_to=self._new_folder(),
                )
            return self._resolve(defaults, files, subcharts, self._default_label)
        except SnapshotError as error:
            raise ChartError(getattr(error, "detail", None) or str(error)) from None

    def _fingerprint(self, commit: str, names: _Names) -> dict[str, Entry | None]:
        found: dict[str, Entry | None] = {}
        for name in ("Chart.yaml", "requirements.yaml", "charts", "values.yaml"):
            found[name] = self.repository.entry(commit, names.inside(name))
        for index, name in enumerate(names.files):
            found[f"-f {index}"] = None if name is None else self.repository.entry(commit, name)
        return found

    def state(self, commit: str, names: _Names) -> _State:
        """The final values at *commit*; the same inputs are resolved only once."""
        entries = self._fingerprint(commit, names)
        if entries["Chart.yaml"] is None:
            return EMPTY
        key = (names, *(entry and entry.id for entry in entries.values()))
        known = self._states.get(key)
        if known is None:
            self._resolved += 1
            known = self._states[key] = self._read_state(entries, names)
            if len(self._states) > KEPT_STATES:
                self._states.popitem(last=False)
        self._states.move_to_end(key)
        return known

    def _read_state(self, entries: dict[str, Entry | None], names: _Names) -> _State:
        try:
            metadata = {k: entries[k] for k in ("Chart.yaml", "requirements.yaml", "charts")}
            subcharts = self._committed_subcharts(metadata)
            own = entries["values.yaml"]
            default_label = self._default_label
            if self.names is not None and names.chart != self.names.chart:
                default_label = names.inside("values.yaml")
            defaults = self._values(own, default_label) if own is not None else ({}, {}, {})
            files = []
            for index, label in enumerate(self._labels):
                if names.files[index] is None:
                    if label not in self._constants:
                        path = self.request.values_files[index].resolve()
                        self._constants[label] = load_values_file(path, display_path=label)
                    files.append((label, self._constants[label]))
                    continue
                entry = entries[f"-f {index}"]
                if entry is not None and entry.kind == "blob":
                    files.append((label, self._values(entry, label)))
            return self._resolve(defaults, files, subcharts, default_label)
        except GitError as error:
            return _State(error=str(error))
        except ValueTraceError as error:
            return _State(error=str(error).splitlines()[0])

    # ----- the search --------------------------------------------------------
    def _readable(
        self, commit: str, graph: _Graph, names: _Names
    ) -> tuple[_State | None, tuple[str, ...]]:
        """The state of *commit*, or of the nearest commit before it that can be read."""
        skipped: list[str] = []
        while True:
            state = self.state(commit, names)
            if not state.error:
                return state, tuple(skipped)
            skipped.append(commit[:7])
            found = graph.get(commit)
            if found is None or not found.parents:
                return None, tuple(skipped)
            commit = found.parents[0]

    def changes(self) -> Iterator[CommitChange]:
        """Every commit that changed a value, newest first."""
        key = self.request.key
        now = self.working_folder()
        self.history.current = {
            path: self._side(now, path, value, self._patterns(now))
            for path, value in now.leaves(key).items()
        }
        if self.names is None:
            return
        head = self.repository.head()
        committed = self.state(head, self.names)
        if not committed.error:
            edited = self._compare(committed, now, _Followed(True))
            if edited:
                yield CommitChange(None, tuple(edited), first=committed is EMPTY)

        errors: dict[str, None] = {}
        # A rename starts a new search under the older names, only for the values that came
        # through it; so no value is ever followed twice.
        searches = [(head, self.names, _Followed(True))]
        while searches:
            yield from self._search(*searches.pop(0), searches, errors)
            if not self.history.complete:
                break
        if errors:
            shown = list(errors)[:3]
            more = f" (and {len(errors) - 3} more)" if len(errors) > 3 else ""
            self.history.notes.append(
                f"Commits that could not be read were skipped: {'; '.join(shown)}{more}"
            )

    def _search(
        self,
        start: str,
        names: _Names,
        followed: _Followed,
        searches: list[tuple[str, _Names, _Followed]],
        errors: dict[str, None],
    ) -> Iterator[CommitChange]:
        graph = _Graph(self.repository.log(start, names.paths()))
        first = next(iter(graph), None)
        waiting = {} if first is None else {first.id: followed}
        for commit in graph:
            if not waiting:
                return
            active = waiting.pop(commit.id, None)
            if not active:
                continue
            if self.stopped():
                self.history.complete = False
                return
            self.history.commits += 1
            if self._resolved > MAX_STATES:
                self.history.complete = False
                self.history.notes.append(
                    f"Stopped after {MAX_STATES} versions of the values; older commits were "
                    "not read"
                )
                return
            state = self.state(commit.id, names)
            if state.error:
                errors[f"{commit.short}: {state.error}"] = None
            moved = self._moved(commit, names) if len(commit.parents) < 2 else None
            if moved is not None:
                parent, older = moved
                values = [] if state.error else self._compare(self.state(*moved), state, active)
                if values:
                    yield CommitChange(commit, tuple(values))
                searches.append((parent, older, active))
                self.side_by_side = self.side_by_side or bool(waiting)
            elif not commit.parents:
                values = [] if state.error else self._compare(EMPTY, state, active)
                if values:
                    yield CommitChange(commit, tuple(values), first=True)
            else:
                yield from self._step(commit, state, active, waiting, graph, names)

    def _step(
        self,
        commit: Commit,
        state: _State,
        active: _Followed,
        waiting: dict[str, _Followed],
        graph: _Graph,
        names: _Names,
    ) -> Iterator[CommitChange]:
        """Compare one commit with its parents, and pass the values on to them."""

        def follow(parent: str, paths: _Followed) -> None:
            if paths:
                known = waiting.get(parent)
                waiting[parent] = paths if known is None else known | paths

        main, *others = commit.parents
        if state.error:
            follow(main, active)
            return
        before, skipped = self._readable(main, graph, names)
        if before is None:  # nothing older can be read
            values = self._compare(EMPTY, state, active)
            if values:
                yield CommitChange(commit, tuple(values), first=True, skipped=skipped)
            follow(main, active)
            return
        different = set(self._differences(before, state, active))
        elsewhere: set[PathKey] = set()
        for parent in others:
            left = different - elsewhere
            if not left:
                break
            other, _ = self._readable(parent, graph, names)
            if other is None:
                continue
            same = left - set(self._differences(other, state, _Followed(False, frozenset(left))))
            follow(parent, _Followed(False, frozenset(same)))
            elsewhere |= same
        values = self._compare(before, state, _Followed(False, frozenset(different - elsewhere)))
        if values:
            yield CommitChange(commit, tuple(values), first=before is EMPTY, skipped=skipped)
        if active.all_but:
            follow(main, _Followed(True, active.paths | elsewhere))
        else:
            follow(main, _Followed(False, active.paths - elsewhere))

    def _moved(self, commit: Commit, names: _Names) -> tuple[str, _Names] | None:
        """The real parent and the older names, when *commit* renamed the chart or a file."""
        entry = self.repository.entry
        inputs = [names.inside("Chart.yaml"), *(name for name in names.files if name)]
        if commit.parents and all(entry(commit.parents[0], name) for name in inputs):
            return None  # nothing is new here; this is the usual case
        parents = self.repository.parents(commit.id)
        if len(parents) != 1:
            return None
        parent = parents[0]
        chart_file = names.inside("Chart.yaml")
        chart_new = entry(commit.id, chart_file) and not entry(parent, chart_file)
        new = [
            name is not None and bool(entry(commit.id, name)) and not entry(parent, name)
            for name in names.files
        ]
        if not chart_new and not any(new):
            return None
        renames = self.repository.renames(parent, commit.id)
        chart = names.chart
        old_chart_file = renames.get(chart_file) if chart_new else None
        if old_chart_file and Path(old_chart_file).name == "Chart.yaml":
            chart = Path(old_chart_file).parent.as_posix()
        elif chart_new:
            return None  # a new chart: its history starts here
        files = []
        for name, is_new in zip(names.files, new, strict=True):
            if name is not None and is_new:
                name = renames.get(name, name)
            files.append(name)
        older = _Names(chart, tuple(files))
        return None if older == names else (parent, older)

    # ----- comparing ---------------------------------------------------------
    def _differences(self, before: _State, after: _State, followed: _Followed) -> Iterator[PathKey]:
        old, new = before.leaves(self.request.key), after.leaves(self.request.key)
        for path in {**old, **new}:
            if path in followed:
                left, right = old.get(path, MISSING), new.get(path, MISSING)
                if left is MISSING or right is MISSING or not _equal_values(left, right):
                    yield path

    def _patterns(self, *states: _State) -> list[str] | None:
        if self.request.patterns is None:
            return None
        patterns = list(self.request.patterns)
        for state in states:
            if state.result is not None:
                patterns = with_context(patterns, state.result)
        return patterns

    @staticmethod
    def _side(state: _State, path: PathKey, value: Any, patterns: list[str] | None) -> Side:
        if value is MISSING:
            return ABSENT
        winner = state.winner(path)
        shown = value if patterns is None else redact_value(value, path, patterns)
        return Side(True, shown, winner.location if winner else None)

    def _compare(self, before: _State, after: _State, followed: _Followed) -> list[ValueChange]:
        paths = sorted(self._differences(before, after, followed), key=path_text)
        if not paths:
            return []
        patterns = self._patterns(before, after)
        old, new = before.leaves(self.request.key), after.leaves(self.request.key)
        changes = []
        for path in paths:
            left = self._side(before, path, old.get(path, MISSING), patterns)
            right = self._side(after, path, new.get(path, MISSING), patterns)
            changes.append(ValueChange(path, left, right, _reason(path, before, after)))
        return changes


def _reason(path: PathKey, before: _State, after: _State) -> str:
    """What happened, in one line. Names files and lines, never a value."""
    old = before.winner(path) if path in _present(before, path) else None
    new = after.winner(path) if path in _present(after, path) else None
    if old is None and new is None:
        return "changed in more than one place"
    if old is None:
        assert new is not None
        if after.rank(new) == 0:
            return f"new default of a subchart ({new.location})"
        if after.rank(new) == 1:
            return f"new in the chart's defaults ({new.location})"
        return f"{new.location} sets it now"
    if new is None:
        for removed, null in removed_by_null(after.result) if after.result else ():
            if path[: len(removed)] == removed:
                return f"{null.location} sets it to null, so Helm removes it"
        return f"{old.source} no longer sets it"
    was, now = before.rank(old), after.rank(new)
    defaults = {0: "the subchart's default", 1: "the chart's default"}
    if now > was:
        over = defaults.get(was, old.source)
        return f"{new.location} sets it now, instead of {over}"
    if now < was:
        used = defaults.get(now, new.source)
        return f"{old.source} no longer sets it, so {used} is used ({new.location})"
    return f"{new.location} was changed"


def _present(state: _State, path: PathKey) -> tuple[PathKey, ...]:
    if state.result is None or _lookup(state.result.values, path) is MISSING:
        return ()
    return (path,)


def _repository_of(request: HistoryRequest) -> Repository:
    """The repository of the chart; for a chart outside Git, that of the first values file."""
    chart = request.chart.resolve()
    files = [p.resolve() for p in request.values_files if not is_piped(p)]
    found = Repository.containing(chart)
    if found is None and any(Repository.containing(p.parent) for p in files):
        raise GitError(
            f"{request.chart} is not in a Git repository, only its values files are. history "
            "needs the chart and its values in Git; clone the chart's repository first"
        )
    if found is None:
        raise GitError(
            f"{request.chart} is not in a Git repository. history reads the commits of the "
            "repository that holds the chart"
        )
    return found


def read_history(request: HistoryRequest, stopped: Callable[[], bool] = lambda: False) -> History:
    """Resolve the values at every commit that touches them and list what changed.

    *stopped* is asked at every commit; True ends the search.
    Raises ``GitError`` when there is no history to read, and ``ValueTraceError`` or
    ``ChartError`` when today's files are broken.
    """
    if request.limit is not None and request.limit < 1:
        raise ValueTraceError("--limit needs a number of 1 or more")
    with (
        _repository_of(request) as repository,
        tempfile.TemporaryDirectory(prefix="valuetrace-history-") as folder,
        helm3_values_documents(request.helm_major_version != 4),
        collect_rounded_numbers(),  # one warning per commit would help nobody
    ):
        reader = _Reader(request, repository, Path(folder), stopped)
        history = reader.history
        history.head, history.branch = repository.head(), repository.branch()
        for change in reader.changes():
            if request.limit is not None and len(history.changes) >= request.limit:
                history.complete = False
                break
            history.changes.append(change)
        if reader.side_by_side:
            history.changes = _in_order(history.changes)
        if reader._stubs:
            history.notes.append(
                "charts/ is not in Git, so the default values of these subcharts are not "
                f"known: {', '.join(reader._stubs)}"
            )
        elif reader._untracked_charts:
            history.notes.append(
                "Not in Git, so today's copy in charts/ is used at every commit: "
                f"{', '.join(reader._untracked_charts)}"
            )
        if history.complete and repository.is_shallow():
            history.complete = False
            history.notes.append(
                "This is a shallow clone: older commits are missing. "
                "Run 'git fetch --unshallow' to see them"
            )
        return history


def _in_order(changes: list[CommitChange]) -> list[CommitChange]:
    """One entry per commit, newest first. Searches side by side can find the same commit."""
    found: dict[str, CommitChange] = {}
    for change in changes:
        key = change.commit.id if change.commit else ""
        known = found.get(key)
        if known is not None:
            values = sorted((*known.values, *change.values), key=lambda v: path_text(v.path))
            change = replace(known, values=tuple(values))
        found[key] = change

    def moment(change: CommitChange) -> float:
        if change.commit is None:
            return float("inf")  # not committed yet
        return datetime.fromisoformat(change.commit.date).timestamp()

    return sorted(found.values(), key=moment, reverse=True)


def only(changes: Iterable[CommitChange], key: PathKey) -> list[CommitChange]:
    """The same commits, with only the values at or below *key*."""
    found = []
    for change in changes:
        values = tuple(v for v in change.values if v.path[: len(key)] == key)
        if values:
            found.append(replace(change, values=values))
    return found


def is_hidden(change: ValueChange) -> bool:
    """True when both sides are secret: they are different, but look the same."""
    return change.before.value == REDACTED and change.after.value == REDACTED
