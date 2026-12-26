"""The engine's Git history for one analysis, with the names the screens use."""

from __future__ import annotations

import threading
from collections import Counter

from . import engine_api as eng
from .analysis import Analysis

_STOP = threading.Event()


class NoHistory(Exception):
    """There is nothing to read; the text says why and is safe to show."""


def stop() -> None:
    """End a running search: quitting never waits for a long history."""
    _STOP.set()


def load(a: Analysis) -> eng.History:
    """Every commit that changed a value of this setup, newest first. Runs in a thread."""
    _STOP.clear()
    names = Counter(path.name for path in a.request.values_files)
    files = [layer for layer in a.layers if layer.kind == "values-file"]
    entries = eng.parse_all_set_arguments(
        **{
            f"{kind.replace('-', '_')}_args": [
                option.raw for option in a.request.set_options if option.kind == kind
            ]
            for kind in ("set", "set-string", "set-file", "set-json", "set-literal")
        },
        helm_major_version=a.helm.major,
    )
    request = eng.HistoryRequest(
        chart=a.chart.path,
        values_files=a.request.values_files,
        set_entries=tuple(entries),
        helm_major_version=a.helm.major,
        patterns=None if a.patterns is None else tuple(a.base_patterns or ()),
        shown_chart="",
        shown_files=tuple(
            path.name if names[path.name] == 1 else layer.display
            for path, layer in zip(a.request.values_files, files, strict=True)
        ),
    )
    try:
        return eng.read_history(request, _STOP.is_set)
    except (eng.ValueTraceError, eng.ChartError) as exc:
        raise NoHistory(eng.terminal_safe(str(exc))) from None
    except Exception:  # like the engine's command line: never show values in an error
        raise NoHistory("The history could not be read") from None
