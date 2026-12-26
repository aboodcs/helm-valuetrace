"""The final values of a chart at one commit, or in the working folder.

The files of a commit are copied to a private folder and read by the same loaders as files on
disk, then resolved by the same engine as the main command. The same content is never read or
resolved twice.
"""

from __future__ import annotations

import json
import re
import shutil
from collections import OrderedDict
from collections.abc import Hashable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from helm_valuetrace.chart_selection import DirectoryRules
from helm_valuetrace.core import (
    MISSING,
    _lookup,
    final_assignment,
    flatten_values,
    load_values_file,
    trace_values,
)
from helm_valuetrace.diff import _equal_values
from helm_valuetrace.exceptions import ChartError, ValueTraceError
from helm_valuetrace.models import Assignment, PathKey, SourceType, SubchartInfo, TraceResult
from helm_valuetrace.snapshot import SnapshotError, capture_inputs
from helm_valuetrace.subcharts import _validate_dependencies_metadata, discover_subcharts
from helm_valuetrace.values_args import is_piped, values_label

from .git import Entry, GitError, Repository

KEPT_STATES = 64  # resolved values kept in memory
MAX_CHARTS_FILES = 4096
MAX_CHARTS_BYTES = 64 * 1024 * 1024
MAX_LINK_DEPTH = 8
MAX_CHART_DEPTH = 32
_PACKAGE = re.compile(r"(.+?)-(v?\d+\.\d+\.\d+.*)\.tgz")
_PRIVATE_COPY = re.compile(r"\S*valuetrace-(?:history|inputs|charts)-[^\s:]*")
_CHART_FILES = (".helmignore", "Chart.yaml", "requirements.yaml", "charts")


@dataclass(frozen=True)
class HistoryRequest:
    chart: Path
    values_files: tuple[Path, ...] = ()
    set_entries: tuple[Any, ...] = ()  # parsed --set options, the same at every commit
    key: PathKey = ()  # one value, or a section; empty: every value
    name: str = ""  # the key as it was typed; finds names with dots that were not escaped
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
class Names:
    """What the inputs are called in the repository. A rename changes it on the way back."""

    chart: str
    files: tuple[str | None, ...]  # None: not in this repository, the same at every commit

    def inside(self, name: str) -> str:
        return f"{self.chart}/{name}" if self.chart != "." else name

    @property
    def followed(self) -> list[str]:
        """The files whose old names are looked for."""
        return [self.inside("Chart.yaml"), *(name for name in self.files if name is not None)]

    def paths(self) -> list[str]:
        own = [self.inside(name) for name in (*_CHART_FILES, "values.yaml")]
        return [*own, *(name for name in self.files if name is not None)]


@dataclass
class State:
    result: TraceResult | None = None  # None: there is no chart here
    ranks: dict[str, int] = field(default_factory=dict)  # values file or option -> its place
    default_label: str = ""
    error: str = ""

    def at(self, path: PathKey) -> Any:
        return MISSING if self.result is None else _lookup(self.result.values, path)

    def leaves(self, key: PathKey) -> dict[PathKey, Any]:
        """Every value at or below *key*."""
        value = self.at(key)
        if value is MISSING:
            return {}
        found = flatten_values(value, key)
        if "global" in key[1:]:
            return found  # somebody asked for exactly this copy
        return {path: value for path, value in found.items() if not self.is_copy(path, value)}

    def is_copy(self, path: PathKey, value: Any) -> bool:
        """Helm gives every subchart a copy of ``global``; the original is enough."""
        assert self.result is not None
        for index, part in enumerate(path[1:], 1):
            if part == "global" and any(c.path_prefix == path[:index] for c in self.subcharts):
                original = _lookup(self.result.values, path[index:])
                return value == {} or (original is not MISSING and _equal_values(value, original))
        return False

    @property
    def subcharts(self) -> list[SubchartInfo]:
        return self.result.subcharts if self.result is not None else []

    def is_section(self, path: PathKey) -> bool:
        value = self.at(path)
        return isinstance(value, dict) and bool(value)

    def winner(self, path: PathKey) -> Assignment | None:
        """The assignment that gave the value; of a list item, that of the list."""
        if self.result is None or self.at(path) is MISSING:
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


EMPTY = State()


class _Copy(NamedTuple):
    """A chart in today's charts/ folder that is not in Git."""

    path: Path
    version: str


class _Budget:
    """What one charts/ folder may hold, links included."""

    def __init__(self) -> None:
        self.files, self.bytes = MAX_CHARTS_FILES, MAX_CHARTS_BYTES

    def charge(self, size: int) -> None:
        self.files -= 1
        self.bytes -= size
        if self.files < 0 or self.bytes < 0:
            raise ChartError("charts/ is too large to read from Git")


class States:
    def __init__(self, request: HistoryRequest, repository: Repository, folder: Path) -> None:
        self.request = request
        self.repository = repository
        self.folder = folder  # private and temporary
        self.chart = request.chart.resolve()
        self.resolved = 0  # different inputs so far
        self.outside: list[str] = []  # -f files that are not in this repository
        self.stubs: dict[str, None] = {}  # dependencies whose own defaults are not known
        self.copies: dict[str, None] = {}  # dependencies read from today's charts/
        self._labels = request.labels
        self._states: OrderedDict[Hashable, State] = OrderedDict()
        self._prints: OrderedDict[tuple[str, Names], dict[str, Hashable]] = OrderedDict()
        self._files: OrderedDict[tuple[str, str], tuple] = OrderedDict()
        self._subcharts: OrderedDict[Hashable, list[SubchartInfo]] = OrderedDict()
        self._constants: dict[str, tuple] = {}
        self._links: dict[str, tuple[str, ...]] = {}
        self._today: dict[Path, dict[str, _Copy]] = {}
        self._folders = 0

        inside = repository.relative(self.chart)
        assert inside is not None  # the repository was found from this folder
        self.names = Names(
            inside,
            tuple(
                self._name_of(path, label)
                for path, label in zip(request.values_files, self._labels, strict=True)
            ),
        )
        # A link can point at any other file, so then every commit has to be looked at.
        self.has_links = any(
            mode == "120000" for path in self.names.paths() for mode, _ in repository.tracked(path)
        )

    def _name_of(self, path: Path, label: str) -> str | None:
        """What a -f file is called in Git; None when Git does not know it."""
        name = None
        if not is_piped(path):
            real = self.repository.relative(path.resolve())
            # The file itself may be a link: Git tracks the link and its target.
            name = real and self.repository.relative(path.parent.resolve() / path.name)
            if name and not self.repository.tracked(name) and self.repository.is_ignored(name):
                name = None
        if name is None:
            self.outside.append(label)
        return name

    @property
    def default_label(self) -> str:
        return str(self.request.chart_label / "values.yaml")

    # ----- one file ----------------------------------------------------------
    def _new_folder(self) -> Path:
        self._folders += 1
        path = self.folder / str(self._folders)
        path.mkdir(mode=0o700)
        return path

    def _values(self, entry: Entry, label: str) -> tuple[dict, dict, dict]:
        known = self._files.get((entry.id, label))
        if known is None:
            path = self.folder / "file.yaml"
            path.write_bytes(self.repository.read(entry))
            known = self._files[entry.id, label] = load_values_file(path, display_path=label)
            if len(self._files) > 4 * KEPT_STATES:
                self._files.popitem(last=False)
        self._files.move_to_end((entry.id, label))
        return known

    # ----- charts/ -----------------------------------------------------------
    def _links_in(self, tree: str) -> tuple[str, ...]:
        if tree not in self._links:
            files = self.repository.files(tree)
            self._links[tree] = tuple(name for mode, _, name in files if mode == "120000")
        return self._links[tree]

    def _write_tree(
        self, commit: str, name: str, tree: str, target: Path, budget: _Budget, depth: int = 0
    ) -> None:
        """Copy a folder of a commit; a link is replaced by what it points to in that commit."""
        target.mkdir(parents=True, exist_ok=True)
        for mode, entry, inner in self.repository.files(tree):
            parts = Path(inner).parts
            if ".." in parts or Path(inner).is_absolute():
                raise ChartError("charts/ has a file with an unsafe name")
            path = target / inner
            path.parent.mkdir(parents=True, exist_ok=True)
            if mode == "120000":
                found = self.repository.entry(commit, f"{name}/{inner}")
                if found is None:
                    continue  # it leaves the repository, or points to nothing
                if found.kind == "tree":
                    if depth >= MAX_LINK_DEPTH:
                        raise ChartError("charts/ has too many links inside each other")
                    self._write_tree(commit, f"{name}/{inner}", found.id, path, budget, depth + 1)
                    continue
                entry = found
            budget.charge(entry.size)
            path.write_bytes(self.repository.read(entry))

    def _not_in_git(self, chart: Path | None) -> dict[str, _Copy]:
        """Dependencies in a charts/ folder of today that Git does not hold.

        Most people ignore that folder. A submodule counts too: only its commit is in Git.
        """
        if chart is None or not (chart / "charts").is_dir():
            return {}
        if chart not in self._today:
            name = self.repository.relative((chart / "charts").resolve())
            tracked = self.repository.tracked(name) if name else []
            prefix = f"{name}/"
            known = {
                path.removeprefix(prefix).split("/")[0]
                for mode, path in tracked
                if mode != "160000"
            }
            found = {}
            for entry in sorted((chart / "charts").iterdir()):
                if entry.name in known or entry.name.startswith((".", "_")) or entry.is_symlink():
                    continue
                package = _PACKAGE.fullmatch(entry.name)
                if entry.is_dir() and (entry / "Chart.yaml").is_file():
                    metadata = load_values_file((entry / "Chart.yaml").resolve())[0]
                    found[str(metadata.get("name"))] = _Copy(entry, str(metadata.get("version")))
                elif package and entry.is_file():
                    found[package[1]] = _Copy(entry, package[2])
            self._today[chart] = found
        return self._today[chart]

    def _complete(self, chart: Path, today: Path | None, depth: int = 0) -> None:
        """Add the dependencies that Chart.yaml names and charts/ does not have.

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
        copies = self._not_in_git(today) if missing else {}
        for dependency in missing:
            name = dependency["name"]
            if Path(name).name != name or name in (".", ".."):
                raise ChartError("Chart.yaml has a dependency with an unsafe name")
            copy = copies.get(name)
            # The declared range may not fit today's copy. Its place among the values does not
            # depend on the version, so the private Chart.yaml asks for the one that is there.
            dependency["version"] = copy.version if copy else "0.0.0"
            if name in have:
                continue  # the same chart under a second alias
            have.add(name)
            target = folder / name
            if target.is_dir():
                shutil.rmtree(target)  # without a Chart.yaml it is not a chart
            target.parent.mkdir(exist_ok=True)
            if copy is None:
                target.mkdir()
                metadata = {"apiVersion": "v2", "name": name, "version": "0.0.0"}
                (target / "Chart.yaml").write_text(json.dumps(metadata), encoding="utf-8")
                self.stubs[name] = None
                continue
            self.copies[name] = None
            if copy.path.is_dir():
                shutil.copytree(copy.path, target, symlinks=True)
            else:
                shutil.copyfile(copy.path, folder / copy.path.name)
        if missing:
            metadata = {**load_values_file(chart / "Chart.yaml")[0], "dependencies": dependencies}
            (chart / "Chart.yaml").write_text(json.dumps(metadata), encoding="utf-8")
            (chart / "requirements.yaml").unlink(missing_ok=True)
        for entry in (
            sorted(folder.iterdir()) if folder.is_dir() and depth < MAX_CHART_DEPTH else ()
        ):
            if (entry / "Chart.yaml").is_file() and not entry.name.startswith((".", "_")):
                below = today / "charts" / entry.name if today is not None else None
                self._complete(entry, below, depth + 1)

    def _discover(self, chart: Path) -> list[SubchartInfo]:
        return discover_subcharts(
            chart, displayed_chart=self.request.chart_label, unpack_to=self._new_folder()
        )

    def _committed_subcharts(
        self, commit: str, names: Names, entries: dict[str, Any]
    ) -> list[SubchartInfo]:
        key = tuple(entries[name] for name in (*_CHART_FILES, "links"))
        found = self._subcharts.get(key)
        if found is None:
            chart = self._new_folder()
            try:
                for name in _CHART_FILES[:3]:
                    entry = entries[name]
                    if entry is not None:
                        (chart / name).write_bytes(self.repository.read(entry))
                charts = entries["charts"]
                if charts is not None and charts.kind == "tree":
                    self._write_tree(
                        commit, names.inside("charts"), charts.id, chart / "charts", _Budget()
                    )
                with capture_inputs(chart) as inputs:  # applies .helmignore
                    if not (inputs.chart / "Chart.yaml").is_file():
                        raise ChartError("Chart.yaml is excluded by .helmignore")
                    self._complete(inputs.chart, self.chart)
                    found = self._subcharts[key] = self._discover(inputs.chart)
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
    ) -> State:
        values, lines, cols = defaults
        ranks = {label: 2 + index for index, label in enumerate(self._labels)}
        ranks.update({entry.source_label: 500 for entry in self.request.set_entries})
        result = trace_values(
            values,
            default_label,
            lines,
            [(data, label, at, columns) for label, (data, at, columns) in files],
            helm_major_version=self.request.helm_major_version,
            default_cols=cols,
            extra_set_entries=list(self.request.set_entries) or None,
            subcharts=subcharts,
            find_unknown=False,
        )
        return State(result, ranks, default_label)

    def working_folder(self) -> State:
        """The files as they are now, committed or not. Broken files are an error here."""
        try:
            files = [
                (label, load_values_file(path.resolve(), display_path=label))
                for label, path in zip(self._labels, self.request.values_files, strict=True)
            ]
            with capture_inputs(self.chart) as inputs:
                defaults = load_values_file(
                    inputs.chart / "values.yaml", missing_ok=True, display_path=self.default_label
                )
                self._complete(inputs.chart, None)
                return self._resolve(
                    defaults, files, self._discover(inputs.chart), self.default_label
                )
        except SnapshotError as error:
            raise ChartError(getattr(error, "detail", None) or str(error)) from None

    def fingerprint(self, commit: str, names: Names) -> dict[str, Any]:
        """The objects that decide the values at *commit*; equal ones give equal values."""
        known = self._prints.get((commit, names))
        if known is None:
            entry = self.repository.entry
            known = {
                name: entry(commit, names.inside(name)) for name in (*_CHART_FILES, "values.yaml")
            }
            for index, name in enumerate(names.files):
                known[f"-f {index}"] = None if name is None else entry(commit, name)
            charts = known["charts"]
            links: tuple[str, ...] = ()
            if self.has_links and charts is not None and charts.kind == "tree":
                links = self._links_in(charts.id)
            known["links"] = tuple(entry(commit, f"{names.inside('charts')}/{x}") for x in links)
            self._prints[commit, names] = known
            if len(self._prints) > 64 * KEPT_STATES:
                self._prints.popitem(last=False)
        return known

    def at(self, commit: str, names: Names) -> State:
        entries = self.fingerprint(commit, names)
        if entries["Chart.yaml"] is None:
            return EMPTY
        key = (names, *entries.values())
        known = self._states.get(key)
        if known is None:
            self.resolved += 1
            known = self._states[key] = self._read(commit, names, entries)
            if len(self._states) > KEPT_STATES:
                self._states.popitem(last=False)
        self._states.move_to_end(key)
        return known

    def _read(self, commit: str, names: Names, entries: dict[str, Any]) -> State:
        """The values of one commit. Whatever is wrong with it, the search goes on."""
        try:
            subcharts = self._committed_subcharts(commit, names, entries)
            label = self.default_label
            if names.chart != self.names.chart:
                label = names.inside("values.yaml")
            own, ignore = entries["values.yaml"], entries[".helmignore"]
            if ignore is not None and own is not None:
                rules = DirectoryRules(self.repository.read(ignore))
                own = None if rules.ignores("values.yaml", False) else own
            defaults = self._values(own, label) if own is not None else ({}, {}, {})
            files = []
            for index, shown in enumerate(self._labels):
                if names.files[index] is None:
                    if shown not in self._constants:
                        path = self.request.values_files[index].resolve()
                        self._constants[shown] = load_values_file(path, display_path=shown)
                    files.append((shown, self._constants[shown]))
                    continue
                entry = entries[f"-f {index}"]
                if entry is not None and entry.kind == "blob":
                    files.append((shown, self._values(entry, shown)))
            return self._resolve(defaults, files, subcharts, label)
        except (GitError, ValueTraceError) as error:
            text = str(error).splitlines()[0]
            return State(error=_PRIVATE_COPY.sub("the chart", text))
        except SnapshotError as error:
            return State(error=getattr(error, "detail", None) or str(error))
        except (OSError, UnicodeError, RecursionError):
            return State(error="its files cannot be read")
