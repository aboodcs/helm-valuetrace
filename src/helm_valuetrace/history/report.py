"""Print a history as text, JSON or YAML. Secrets are hidden before they get here."""

from __future__ import annotations

import json
from typing import Any

import yaml

from helm_valuetrace.models import path_text
from helm_valuetrace.output.safety import escaped_path, terminal_safe

from .replay import CommitChange, History, Side, ValueChange, is_hidden
from .states import HistoryRequest

VALUE_WIDTH = 60


def shown(side: Side, width: int | None = VALUE_WIDTH) -> str:
    """One value on one line: ``5``, ``"1.26"``, ``(not set)``."""
    if not side.present:
        return "(not set)"
    if side.value == "<redacted>":
        return "<redacted>"
    text = terminal_safe(json.dumps(side.value, ensure_ascii=False, separators=(",", ":")))
    return text if width is None or len(text) <= width else text[: width - 3] + "..."


def arrow(change: ValueChange, width: int | None = VALUE_WIDTH) -> str:
    text = f"{shown(change.before, width)} -> {shown(change.after, width)}"
    return text + "  (changed; both are hidden)" if is_hidden(change) else text


def title(change: CommitChange) -> str:
    """The commit on one line."""
    if change.commit is None:
        return "not committed yet"
    commit = change.commit
    return f"{commit.date[:10]}  {commit.short}  {commit.author}  {commit.subject}"


def _values(request: HistoryRequest) -> str:
    from helm_valuetrace.values_args import values_label

    names = [values_label(path) for path in request.values_files]
    names += [entry.source_label for entry in request.set_entries]
    chart = request.chart.resolve().name
    return f"{chart} with {', '.join(names)}" if names else chart


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


def _text(request: HistoryRequest, history: History, wide: bool) -> list[str]:
    width = None if wide else VALUE_WIDTH
    one = len(history.key) > 0
    name = path_text(history.key) if one else "every value"
    lines = [f"History of {name} in {_values(request)}", ""]
    for change in reversed(history.changes):
        lines.append(title(change))
        if change.first and not one:
            lines.append(f"    first version: {_plural(len(change.values), 'value')}")
        else:
            for value in change.values:
                alone = value.path == history.key
                key = "" if alone else f"{path_text(value.path)}  "
                if change.first:
                    source = f", {value.after.source}" if value.after.source else ""
                    where = f"  (first version{source})"
                    lines.append(f"    {key}{shown(value.after, width)}{where}")
                    continue
                lines.append(f"    {key}{arrow(value, width)}")
                lines.append(f"        {value.reason}")
        if change.skipped:
            lines.append(f"        or in {', '.join(change.skipped)}, which could not be read")
        lines.append("")
    if one and history.key in history.current:
        now = history.current[history.key]
        lines.append(f"Now: {shown(now, width)}" + (f"  ({now.source})" if now.source else ""))
    elif one and not history.current:
        lines.append("Now: (not set)")
    changed = sum(change.commit is not None for change in history.changes)
    if not history.changes:
        lines.append("No commit changed it." if one else "No commit changed a value.")
    else:
        what = "it" if one else "a value"
        read = "read so far" if not history.complete else "that touch these files"
        lines.append(f"{_plural(changed, 'commit')} changed {what}, of {history.commits} {read}.")
    lines += [f"Note: {note}" for note in history.notes]
    if history.limited:
        lines.append(f"There are older changes: --limit is {request.limit}.")
    return lines


def _side(side: Side) -> dict[str, Any]:
    return {"present": side.present, "value": side.value, "source": side.source}


def document(request: HistoryRequest, history: History) -> dict[str, Any]:
    from helm_valuetrace.values_args import values_label

    return {
        "changes": [
            {
                "commit": change.commit.id if change.commit else None,
                "date": change.commit.date if change.commit else None,
                "author": change.commit.author if change.commit else None,
                "subject": change.commit.subject if change.commit else None,
                "first_version": change.first,
                "unreadable_before": list(change.skipped),
                "values": [
                    {
                        "key": path_text(value.path),
                        "path": list(value.path),
                        "escaped_key": escaped_path(value.path),
                        "before": _side(value.before),
                        "after": _side(value.after),
                        "reason": value.reason,
                    }
                    for value in change.values
                ],
            }
            for change in reversed(history.changes)
        ],
        "current": [
            {"key": path_text(path), "path": list(path), **_side(side)}
            for path, side in sorted(history.current.items(), key=lambda i: path_text(i[0]))
        ],
        "notes": history.notes,
        "metadata": {
            "command": "history",
            "report_version": 1,
            "key": path_text(history.key) if history.key else None,
            "chart": str(request.chart),
            "values_files": [values_label(path) for path in request.values_files],
            "head": history.head,
            "branch": history.branch or None,
            "commits_read": history.commits,
            "complete": history.complete,
            "helm_major_version": request.helm_major_version or 3,
            "redaction_enabled": request.patterns is not None,
        },
    }


def render(request: HistoryRequest, history: History, output: str, wide: bool = False) -> str:
    if output == "table":
        return "\n".join(terminal_safe(line) for line in _text(request, history, wide))
    data = document(request, history)
    if output == "json":
        return json.dumps(data, indent=2, ensure_ascii=True, allow_nan=False)
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=False).rstrip()
