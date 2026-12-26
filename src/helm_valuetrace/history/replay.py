"""When did a value change, and which commit changed it?

``git blame`` shows who wrote the lines a file has now. That is not who changed the value:
when a commit deletes ``replicas: 5`` from ``prod.yaml``, the chart's default takes over and
no line is left to blame. So nothing is guessed from lines here: the values are resolved again
at every commit that touches the inputs, with the same engine as the main command, and two
results are compared.

The search goes back from the newest commit and follows every value on its own. At a merge a
value is followed into the side it came from, so the commit that is named is the one that
changed the value, not the merge that brought it in. Where a commit renamed the chart or a
values file, its parent is read under the old name.
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from helm_valuetrace.analysis.secrets import REDACTED, redact_value, with_context
from helm_valuetrace.core import MISSING, flatten_values, removed_by_null
from helm_valuetrace.diff import _equal_values
from helm_valuetrace.exceptions import ValueTraceError
from helm_valuetrace.models import Assignment, PathKey, path_text
from helm_valuetrace.parsers.yaml_loader import collect_rounded_numbers, helm3_values_documents
from helm_valuetrace.values_args import is_piped

from .git import Commit, GitError, Repository
from .states import EMPTY, HistoryRequest, Names, State, States

MAX_STATES = 5000  # different inputs that are resolved in one run
MAX_SEARCHES = 200  # one more for each side of a rename that still has values to follow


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
    key: PathKey = ()  # what was asked for; empty: every value
    changes: list[CommitChange] = field(default_factory=list)  # newest first
    current: dict[PathKey, Side] = field(default_factory=dict)
    commits: int = 0  # commits read that touch the chart's values
    complete: bool = True  # False when it stopped before the first commit
    limited: bool = False  # it stopped because of --limit
    notes: list[str] = field(default_factory=list)
    head: str = ""
    branch: str = ""


# --------------------------------------------------------------------------- the graph
@dataclass(frozen=True)
class _Followed:
    """Which values are still followed at a commit: all but some, or only some."""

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

    def without(self, paths: set[PathKey]) -> _Followed:
        return _Followed(
            self.all_but, self.paths | paths if self.all_but else self.paths - frozenset(paths)
        )


EVERYTHING = _Followed(True)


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

    def first(self) -> Commit | None:
        return self._order[0] if self._order or self._more() else None

    def __iter__(self) -> Iterator[Commit]:
        position = 0
        while position < len(self._order) or self._more():
            yield self._order[position]
            position += 1


@dataclass(frozen=True)
class _Parent:
    commit: str
    names: Names
    graph: _Graph | None  # None: another name, so it needs a search of its own


@dataclass
class _Search:
    start: str
    names: Names
    followed: _Followed


# --------------------------------------------------------------------------- the search
class _Reader:
    def __init__(
        self,
        request: HistoryRequest,
        repository: Repository,
        states: States,
        stopped: Callable[[], bool],
    ) -> None:
        self.request = request
        self.repository = repository
        self.states = states
        self.stopped = stopped
        self.history = History(key=request.key)
        self.side_by_side = False  # commits of two branches were not found in one order
        self.errors: dict[str, str] = {}  # commit -> why it could not be read
        self.readable = False  # at least one commit could be read
        self._searches: list[_Search] = []
        self._read: set[str] = set()
        self._renamed: dict[str, None] = {}
        self._renames: dict[tuple[str, str | None], dict[str, str]] = {}

    # ----- one commit and its parents ----------------------------------------
    def _log(self, start: str, names: Names) -> _Graph:
        paths = [] if self.states.has_links else names.paths()
        return _Graph(self.repository.log(start, paths))

    def _older_names(self, parent: str, commit: str | None, names: Names) -> Names:
        """What the inputs were called in *parent*, when *commit* (None: the index) renamed them."""
        entry = self.repository.entry

        def is_new(name: str) -> bool:
            return entry(parent, name) is None and (
                commit is None or entry(commit, name) is not None
            )

        chart_file = names.inside("Chart.yaml")
        chart_new = is_new(chart_file)
        new = [name is not None and is_new(name) for name in names.files]
        if not chart_new and not any(new):
            return names
        if (parent, commit) not in self._renames:
            self._renames[parent, commit] = self.repository.renames(parent, commit)
        renames = self._renames[parent, commit]
        chart = names.chart
        if chart_new:
            # Chart.yaml itself may have changed too much to be recognised; then the files
            # that moved with it tell where the chart was.
            votes: dict[str, int] = {}
            inside = names.inside("")
            for now, old in renames.items():
                rest = now.removeprefix(inside)
                if now.startswith(inside) and (old == rest or old.endswith(f"/{rest}")):
                    folder = old[: -len(rest)].rstrip("/") or "."
                    votes[folder] = votes.get(folder, 0) + (100 if rest == "Chart.yaml" else 1)
            for folder in sorted(votes, key=lambda f: -votes[f]):
                if entry(parent, Names(folder, ()).inside("Chart.yaml")) is not None:
                    chart = folder
                    break
        older = Names(chart, ())
        files = []
        for name, is_new_file in zip(names.files, new, strict=True):
            if name is not None and is_new_file:
                rest = name.removeprefix(names.inside(""))
                moved = older.inside(rest) if name.startswith(names.inside("")) else name
                name = renames.get(name) or (moved if entry(parent, moved) else name)
            files.append(name)
        older = Names(chart, tuple(files))
        if older != names:
            self._note_rename(names, older, commit)
        return older

    def _note_rename(self, names: Names, older: Names, commit: str | None) -> None:
        when = f"before {commit[:7]}" if commit else "in the last commit"
        if older.chart != names.chart:
            self._renamed[f"the chart folder {names.chart} was {older.chart} {when}"] = None
        for name, old in zip(names.files, older.files, strict=True):
            if name != old and Path(str(name)).name != Path(str(old)).name:
                self._renamed[f"{name} was {old} {when}"] = None

    def _parents(self, commit: Commit, names: Names, graph: _Graph) -> list[_Parent]:
        """The commits before this one, each with the names that the inputs had there."""
        entry = self.repository.entry
        present = [name for name in names.followed if entry(commit.id, name) is not None]
        same = [_Parent(parent, names, graph) for parent in commit.parents]
        # A side of a merge without any commit under these names is missing in ``same``.
        whole = len(same) >= self.repository.merge_sides(commit.id)
        if same and whole and all(entry(p.commit, n) is not None for p in same for n in present):
            return same  # nothing is new here; this is the usual case
        older = [
            _Parent(parent, self._older_names(parent, commit.id, names), None)
            for parent in self.repository.parents(commit.id)
        ]
        return same if all(parent.names == names for parent in older) else older

    def _nearest(self, parent: _Parent) -> tuple[State | None, tuple[str, ...]]:
        """The values at *parent*, or at the nearest commit before it that can be read."""
        skipped: list[str] = []
        while True:
            state = self.states.at(parent.commit, parent.names)
            if not state.error:
                self.readable = self.readable or state is not EMPTY
                return state, tuple(skipped)
            graph = parent.graph or self._log(parent.commit, parent.names)
            # Another start than asked for: the commits between them do not touch the inputs.
            commit = graph.get(parent.commit) if parent.graph else graph.first()
            if commit is None:
                return None, tuple(skipped)
            skipped.append(commit.short)
            self.errors.setdefault(commit.short, state.error)
            parents = self._parents(commit, parent.names, graph)
            if not parents:
                return None, tuple(skipped)
            parent = parents[0]

    # ----- all commits -------------------------------------------------------
    def changes(self) -> Iterator[CommitChange]:
        """Every commit that changed a value, newest first."""
        now = self.states.working_folder()
        self._find_key(now)
        patterns = self._patterns(now)
        self.history.current = {
            path: self._side(now, path, value, patterns)
            for path, value in now.leaves(self.history.key).items()
        }
        head = self.repository.head()
        names = self._older_names(head, None, self.states.names)
        committed, skipped = self._nearest(_Parent(head, names, None))
        if committed is not None:
            values = self._compare(committed, now, EVERYTHING)
            if values:
                yield CommitChange(None, values, first=committed is EMPTY, skipped=skipped)
        self._searches = [_Search(head, names, EVERYTHING)]
        done = 0
        while self._searches and self.history.complete:
            if done == MAX_SEARCHES:
                self.history.complete = False
                self.history.notes.append("Stopped: too many renames in branches side by side")
                return
            done += 1
            yield from self._search(self._searches.pop(0))

    def _find_key(self, now: State) -> None:
        """A name with a dot in it is found without escaping, as in --explain."""
        key, name = self.request.key, self.request.name
        if not key or not name or now.at(key) is not MISSING or now.result is None:
            return
        paths = flatten_values(now.result.values)
        same = {p[:i] for p in paths for i in range(1, len(p) + 1) if path_text(p[:i]) == name}
        if len(same) == 1:
            self.history.key = same.pop()

    def _search(self, search: _Search) -> Iterator[CommitChange]:
        graph = self._log(search.start, search.names)
        first = graph.first()
        waiting = {} if first is None else {first.id: search.followed}
        for commit in graph:
            if not waiting:
                return
            active = waiting.pop(commit.id, None)
            if not active:
                continue
            if self.stopped():
                self.history.complete = False
                return
            if self.states.resolved > MAX_STATES:
                self.history.complete = False
                self.history.notes.append(
                    f"Stopped after {MAX_STATES} versions of the values; older commits were "
                    "not read"
                )
                return
            yield from self._step(commit, active, search.names, graph, waiting)

    def _step(
        self,
        commit: Commit,
        active: _Followed,
        names: Names,
        graph: _Graph,
        waiting: dict[str, _Followed],
    ) -> Iterator[CommitChange]:
        """Compare one commit with its parents, and pass the values on to them."""

        def follow(parent: _Parent, paths: _Followed) -> None:
            if not paths:
                return
            if parent.graph is not None:
                known = waiting.get(parent.commit)
                waiting[parent.commit] = paths if known is None else known | paths
                return
            self.side_by_side = self.side_by_side or bool(waiting) or bool(self._searches)
            for search in self._searches:
                if (search.start, search.names) == (parent.commit, parent.names):
                    search.followed |= paths
                    return
            self._searches.append(_Search(parent.commit, parent.names, paths))

        parents = self._parents(commit, names, graph)
        self._count(commit, names, parents)
        state = self.states.at(commit.id, names)
        if state.error:
            self.errors.setdefault(commit.short, state.error)
            if parents:
                follow(parents[0], active)
            return
        self.readable = self.readable or state is not EMPTY

        before, skipped, main = None, (), None
        for parent in parents:
            before, skipped = self._nearest(parent)
            if before is not None:
                main = parent
                break
        if main is None or before is None:  # nothing is before it, or nothing readable
            values = self._compare(EMPTY, state, active)
            if values:
                yield CommitChange(commit, values, first=True, skipped=skipped)
            return
        different = set(self._differences(before, state, active))
        elsewhere: set[PathKey] = set()
        for parent in parents:
            left = different - elsewhere
            if not left:
                break
            other = None if parent is main else self._nearest(parent)[0]
            if other is None:
                continue
            same = left - set(self._differences(other, state, _Followed(False, frozenset(left))))
            follow(parent, _Followed(False, frozenset(same)))
            elsewhere |= same
        values = self._compare(before, state, _Followed(False, frozenset(different - elsewhere)))
        if values:
            yield CommitChange(commit, values, first=before is EMPTY, skipped=skipped)
        follow(main, active.without(elsewhere))

    def _count(self, commit: Commit, names: Names, parents: list[_Parent]) -> None:
        """Count a commit when it touched the inputs; with links, all commits are looked at."""
        prints = self.states.fingerprint
        mine = prints(commit.id, names)
        if any(mine.values()) and all(
            parent.names != names or prints(parent.commit, parent.names) != mine
            for parent in parents
        ):
            self._read.add(commit.id)
            self.history.commits = len(self._read)

    # ----- comparing ---------------------------------------------------------
    def _differences(self, before: State, after: State, followed: _Followed) -> Iterator[PathKey]:
        if before is after:
            return
        old, new = before.leaves(self.history.key), after.leaves(self.history.key)
        for path in {**old, **new}:
            if path in followed:
                left, right = old.get(path, MISSING), new.get(path, MISSING)
                if left is MISSING or right is MISSING or not _equal_values(left, right):
                    yield path

    def _patterns(self, *states: State) -> list[str] | None:
        if self.request.patterns is None:
            return None
        patterns = list(self.request.patterns)
        for state in states:
            if state.result is not None:
                patterns = with_context(patterns, state.result)
        return patterns

    @staticmethod
    def _side(state: State, path: PathKey, value: Any, patterns: list[str] | None) -> Side:
        if value is MISSING:
            return ABSENT
        winner = state.winner(path)
        shown = value if patterns is None else redact_value(value, path, patterns)
        return Side(True, shown, winner.location if winner else None)

    def _compare(self, before: State, after: State, followed: _Followed) -> tuple[ValueChange, ...]:
        paths = sorted(self._differences(before, after, followed), key=path_text)
        if not paths:
            return ()
        patterns = self._patterns(before, after)
        old, new = before.leaves(self.history.key), after.leaves(self.history.key)
        changes = []
        for path in paths:
            left = self._side(before, path, old.get(path, MISSING), patterns)
            right = self._side(after, path, new.get(path, MISSING), patterns)
            changes.append(ValueChange(path, left, right, _reason(path, before, after)))
        return tuple(changes)

    # ----- the end -----------------------------------------------------------
    def finish(self) -> History:
        history, states = self.history, self.states
        if self.errors and not self.readable:
            commit, why = next(iter(self.errors.items()))
            raise GitError(
                f"None of the {len(self.errors)} commits that touch these files can be read. "
                f"{commit}: {why}"
            )
        notes = history.notes
        if states.outside:
            notes.append(
                "Not in this Git repository, so the content of today is used at every commit: "
                f"{', '.join(states.outside)}"
            )
        if self._renamed:
            shown = list(self._renamed)[:5]
            more = f", and {len(self._renamed) - 5} more" if len(self._renamed) > 5 else ""
            notes.append(f"Renamed: {'; '.join(shown)}{more}")
        if self.errors:
            shown = [f"{commit}: {why}" for commit, why in list(self.errors.items())[:3]]
            more = f" (and {len(self.errors) - 3} more)" if len(self.errors) > 3 else ""
            notes.append(f"Commits that could not be read were skipped: {'; '.join(shown)}{more}")
        if states.stubs:
            notes.append(
                "charts/ is not in Git, so the default values of these subcharts are not "
                f"known: {', '.join(states.stubs)}"
            )
        if states.copies:
            notes.append(
                "Not in Git, so today's copy in charts/ is used at every commit: "
                f"{', '.join(states.copies)}"
            )
        filtered = self.repository.filtered(states.names.paths())
        if filtered and any(change.commit is None for change in history.changes):
            notes.append(
                f"Git changes these files when it checks them out: {', '.join(filtered)}. Such a "
                'difference is listed as "not committed yet"'
            )
        if history.complete and self.repository.is_shallow():
            history.complete = False
            notes.append(
                "This is a shallow clone: older commits are missing. "
                "Run 'git fetch --unshallow' to see them"
            )
        if self.side_by_side:
            history.changes = self._in_order(history.changes)
        return history

    def _in_order(self, changes: list[CommitChange]) -> list[CommitChange]:
        """One entry for each commit, newest first, as in ``git log``."""
        found: dict[str, CommitChange] = {}
        for change in changes:
            key = change.commit.id if change.commit else ""
            known = found.get(key)
            if known is not None:
                values = sorted((*known.values, *change.values), key=lambda v: path_text(v.path))
                change = replace(known, values=tuple(values))
            found[key] = change
        place = self.repository.order(self.history.head, set(found) - {""})
        return sorted(found.values(), key=lambda c: place[c.commit.id] if c.commit else -1)


# --------------------------------------------------------------------------- the reason
_DEFAULTS = {0: "the subchart's default", 1: "the chart's default"}


def _used(state: State, winner: Assignment) -> str:
    return f"{_DEFAULTS.get(state.rank(winner), winner.source)} is used ({winner.location})"


def _null_over(state: State, path: PathKey) -> tuple[PathKey, Assignment] | None:
    """The null that removes this value, or a section around it."""
    if state.result is not None:
        for removed, assignment in removed_by_null(state.result):
            if path[: len(removed)] == removed:
                return removed, assignment
    return None


def _whole_over(state: State, path: PathKey) -> tuple[PathKey, Assignment] | None:
    """The single value or list that stands where a section with this value could be."""
    for length in range(1, len(path)):
        value = state.at(path[:length])
        if value is MISSING:
            return None
        if not isinstance(value, dict):
            winner = state.winner(path[:length])
            return (path[:length], winner) if winner is not None else None
    return None


def _reason(path: PathKey, before: State, after: State) -> str:
    """What happened, in one line. Names files, lines and keys, never a value."""
    if after.result is None:
        return "the chart was removed"
    old = None if before.is_section(path) else before.winner(path)
    new = None if after.is_section(path) else after.winner(path)
    if new is None:
        return _reason_gone(path, old, after)
    if old is None:
        return _reason_new(path, new, before, after)
    was, now = before.rank(old), after.rank(new)
    if now > was:
        return f"{new.location} sets it now, instead of {_DEFAULTS.get(was, old.source)}"
    if now < was:
        return f"{old.source} no longer sets it, so {_used(after, new)}"
    return f"{new.location} was changed"


def _reason_gone(path: PathKey, old: Assignment | None, after: State) -> str:
    null = _null_over(after, path)
    if null is not None:
        what = "it" if null[0] == path else path_text(null[0])
        return f"{null[1].location} sets {what} to null, so Helm removes it"
    whole = _whole_over(after, path)
    if whole is not None:
        return f"{whole[1].location} replaces all of {path_text(whole[0])}"
    source = old.source if old is not None else "the old file"
    if after.is_section(path):
        return f"{source} no longer sets one value here; it is a section now"
    return f"{source} no longer sets it"


def _reason_new(path: PathKey, new: Assignment, before: State, after: State) -> str:
    rank = after.rank(new)
    for found, what in (
        (_null_over(before, path), "no longer removes it with null"),
        (_whole_over(before, path), "no longer replaces all of {}"),
    ):
        if found is not None and before.rank(found[1]) > rank:
            what = what.format(path_text(found[0]))
            return f"{found[1].source} {what}, so {_used(after, new)}"
    if before.is_section(path):
        return f"{new.location} sets one value here now, instead of a section"
    if rank == 0:
        return f"new default of a subchart ({new.location})"
    if rank == 1:
        return f"new in the chart's defaults ({new.location})"
    return f"{new.location} sets it now"


# --------------------------------------------------------------------------- the entry point
def _repository_of(request: HistoryRequest) -> Repository:
    """The repository that holds the chart."""
    found = Repository.containing(request.chart.resolve())
    if found is not None:
        return found
    files = [path.resolve().parent for path in request.values_files if not is_piped(path)]
    if any(Repository.containing(folder) for folder in files):
        raise GitError(
            f"{request.chart} is not in a Git repository, only its values files are. history "
            "needs the chart and its values in Git; clone the chart's repository first"
        )
    raise GitError(
        f"{request.chart} is not in a Git repository. history reads the commits of the "
        "repository that holds the chart"
    )


def read_history(request: HistoryRequest, stopped: Callable[[], bool] = lambda: False) -> History:
    """Resolve the values at every commit that touches them and list what changed.

    *stopped* is asked at every commit; True ends the search. Raises ``GitError`` when there
    is no history to read, and ``ValueTraceError`` or ``ChartError`` when today's files are
    broken.
    """
    if request.limit is not None and request.limit < 1:
        raise ValueTraceError("--limit needs a number of 1 or more")
    with (
        _repository_of(request) as repository,
        tempfile.TemporaryDirectory(prefix="valuetrace-history-") as folder,
        helm3_values_documents(request.helm_major_version != 4),
        collect_rounded_numbers(),  # one warning for each commit would help nobody
    ):
        head = repository.head()
        reader = _Reader(request, repository, States(request, repository, Path(folder)), stopped)
        history = reader.history
        history.head, history.branch = head, repository.branch()
        for change in reader.changes():
            if request.limit is not None and len(history.changes) >= request.limit:
                history.complete, history.limited = False, True
                break
            history.changes.append(change)
        return reader.finish()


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
