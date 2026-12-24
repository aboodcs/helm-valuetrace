"""Plain-language view of the analysis: one flat row per value, and a short "why" story.

Everything here derives from the engine's recorded history through ``Analysis``;
sensitive values go through the same redaction as the rest of the UI.
"""

from __future__ import annotations

from dataclasses import dataclass

from .analysis import Analysis
from .engine_api import PathKey, path_text
from .usage import ADDED_BY_HELM

# STATE column words (kept short and non-technical).
DEFAULT = "default"  # untouched chart default
CHANGED = "changed"  # a later file or --set replaced an earlier value
ADDED = "added"  # set by a file/--set but absent from the chart's own defaults
SECRET = "secret"  # hidden by redaction

PROBLEM = "problems"  # filter: only rows that have a warning or an error
UNUSED = "unused"  # no rendered field reacted to the value
UNSURE = "not sure"  # not seen, but not every switch could be tested
FILTERS = ("all", CHANGED, ADDED, SECRET, PROBLEM)


@dataclass(frozen=True)
class Row:
    path: PathKey
    name: str
    value: str
    source: str
    state: str
    flag: str = ""  # "!" warning, "E" error: the value has a problem (see the why box)


_PROBLEMS: dict[int, tuple[Analysis, dict[PathKey, list]]] = {}


def problems(a: Analysis) -> dict[PathKey, list]:
    """Errors and warnings that point at one value (computed once per analysis)."""
    hit = _PROBLEMS.get(id(a))
    if hit is not None and hit[0] is a:
        return hit[1]
    from .diagnostics import build_diagnostics

    found: dict[PathKey, list] = {}
    for d in build_diagnostics(a):
        if d.path is not None and d.severity in ("error", "warning"):
            found.setdefault(d.path, []).append(d)
    if len(_PROBLEMS) > 3:
        _PROBLEMS.clear()
    _PROBLEMS[id(a)] = (a, found)
    return found


def _final_kind(a: Analysis, path: PathKey) -> str:
    loc = a.final_location(path)
    if not loc:
        return "default"
    label, sep, line = loc.rpartition(":")
    idx = a.layer_index(label) if sep and line.isdigit() else a.layer_index(loc)
    return a.layers[idx].kind if idx is not None else "values-file"


def state_of(a: Analysis, path: PathKey) -> str:
    if a.redaction_enabled and a.is_sensitive(path):
        return SECRET
    if a.assignment_count(path) > 1:
        return CHANGED
    kind = _final_kind(a, path)
    return DEFAULT if kind in ("default", "subchart-default") else ADDED


def make_row(a: Analysis, path: PathKey) -> Row:
    found = problems(a).get(path, [])
    flag = "E" if any(d.severity == "error" for d in found) else ("!" if found else "")
    return Row(
        path,
        path_text(path),
        a.preview(path, 48),
        a.short_location(a.final_location(path)),
        state_of(a, path),
        flag,
    )


def rows(a: Analysis, mode: str = "all", text: str = "", limit: int | None = None) -> list[Row]:
    needle = text.strip().lower()
    out: list[Row] = []
    for path in a.leaf_paths:
        # match the name or the *shown* value (never the raw one: secrets stay hidden)
        if (
            needle
            and needle not in path_text(path).lower()
            and needle not in a.preview(path, 200).lower()
        ):
            continue
        row = make_row(a, path)
        if mode == PROBLEM:
            if not row.flag:
                continue
        elif mode != "all" and row.state != mode:
            continue
        out.append(row)
        if limit is not None and len(out) >= limit:
            break
    return out


def unused(a: Analysis, usage, text: str = "") -> list[tuple[Row, str]]:
    """Values without effect and the word for each, the ones the user set first."""
    if usage is None or not usage.ok:
        return []  # nothing is claimed without a finished check
    words = {"unused": UNUSED, "not seen, unsure": UNSURE}
    found = [
        (row, words[usage.of(row.path)])
        for row in rows(a, text=text)
        # a global that Helm copied into a subchart is listed once, where it was set
        if usage.of(row.path) in words and usage.origin(row.path) == row.path
    ]
    return sorted(found, key=lambda x: (x[0].state == DEFAULT, x[1] != UNUSED))


def about(a: Analysis, path: PathKey) -> list[tuple[str, str]]:
    """What is wrong with one value: ``[(style, text), ...]``, one per line."""
    out: list[tuple[str, str]] = []
    for d in problems(a).get(path, []):
        out.append(("bold red" if d.severity == "error" else "yellow", f"{d.severity}: {d.title}"))
        out.append(("", f"{d.detail} {d.why if d.category == 'yaml trap' else ''}".rstrip()))
    return out


def why(a: Analysis, path: PathKey, usage=None) -> list[tuple[str, str]]:
    """Plain sentences below the history: why the last one won, and where the value goes."""
    doc = a.trace(path)
    if not doc.present:
        return [("", doc.reason)]
    out: list[tuple[str, str]] = []
    state = state_of(a, path)
    if state == CHANGED:
        out.append(("", "Later files beat earlier ones, and --set beats every file."))
    elif state == ADDED:
        out.append(("", "Not in the chart's own defaults. Check the spelling."))
    elif state == DEFAULT:
        out.append(("dim", "Nobody changed the chart's own value."))
    elif state == SECRET:
        out.append(("", "Hidden, because the name looks sensitive (password, token, key...)."))
    if doc.generated:
        out.append(("dim", "Helm made this empty list slot because a later index was set."))
    if doc.final_source is None:
        out.append(("yellow", "The source of this value cannot be told."))
    out.append(("", ""))
    out.extend(_usage_lines(path, usage))
    return out


def _usage_lines(path: PathKey, usage) -> list[tuple[str, str]]:
    """Plain "where does it go" lines from the usage report (None while it is computing)."""
    if usage is None:
        return [("dim", "Used in: checking the rendered manifests...")]
    if not usage.ok:
        return [("dim", f"Used in: unknown ({usage.reason})")]
    path = usage.origin(path)
    uses = usage.uses.get(path, [])
    verdict = usage.of(path)
    if verdict == "unused":
        return [
            (
                "yellow",
                "Used in: nothing seen. No rendered field changed when this value changed. The "
                "chart may ignore it (or hide it in a hash). Check before deleting.",
            )
        ]
    if verdict == "not seen, unsure":
        return [
            (
                "dim",
                "Used in: not seen, but some on/off switches could not be tested, so it may be "
                "used behind them (see: valuetrace-tui --usage).",
            )
        ]
    if usage.why.get(path) == ADDED_BY_HELM:
        return [("dim", f"Used in: not tested. {ADDED_BY_HELM}.")]
    if verdict == "not probed" or not uses:
        reason = usage.why.get(path, "empty, null or decimal value")
        return [("dim", f"Used in: not tested ({reason}).")]
    out: list[tuple[str, str]] = []
    cond = f"  [{usage.when[path]}]" if path in usage.when else ""
    for i, u in enumerate(uses[:3]):
        head = "Used in: " if i == 0 else "         "
        tag = "" if u.how == "exact" else f"  ({u.how})"
        out.append(("", f"{head}{u.resource}  {u.field}{tag}{cond}"))
    if len(uses) > 3:
        out.append(("dim", f"         ... and {len(uses) - 3} more places"))
    return out
