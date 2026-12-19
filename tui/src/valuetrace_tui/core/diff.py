"""Compare two analyses of the same chart (different file sets, order or --set options).

Comparison uses the engine's resolved values from both runs; it never re-merges.
Values are compared raw (type-aware, so ``1``, ``1.0`` and ``true`` differ) and
displayed redacted, so a changed secret is reported as changed without being shown.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .analysis import MISSING, Analysis, display, strict_equal, value_kind
from .config import AnalysisRequest
from .engine_api import PathKey, path_text

STATUSES = ("added", "removed", "modified", "unchanged")
SYMBOL = {"added": "+", "removed": "-", "modified": "~", "unchanged": "="}


def flatten_deep(value: Any, prefix: PathKey = ()) -> dict[PathKey, Any]:
    """Leaves of a resolved tree, descending into non-empty maps *and* lists."""
    if isinstance(value, dict) and value:
        out: dict[PathKey, Any] = {}
        for key, child in value.items():
            out.update(flatten_deep(child, (*prefix, str(key))))
        return out
    if isinstance(value, list) and value:
        out = {}
        for index, child in enumerate(value):
            out.update(flatten_deep(child, (*prefix, index)))
        return out
    return {prefix: value} if prefix else {}


@dataclass(frozen=True)
class DiffEntry:
    path: PathKey
    status: str
    a_shown: str | None  # redacted, compact; None when absent
    b_shown: str | None
    a_kind: str | None
    b_kind: str | None
    sensitive: bool
    a_source: str | None
    b_source: str | None

    @property
    def key(self) -> str:
        return path_text(self.path)


@dataclass
class DiffResult:
    entries: list[DiffEntry]
    counts: dict[str, int]


def diff_analyses(a: Analysis, b: Analysis) -> DiffResult:
    flat_a = flatten_deep(a.values)
    flat_b = flatten_deep(b.values)
    entries: list[DiffEntry] = []
    counts = dict.fromkeys(STATUSES, 0)
    for path in sorted(flat_a.keys() | flat_b.keys(), key=path_text):
        va = flat_a.get(path, MISSING)
        vb = flat_b.get(path, MISSING)
        if va is MISSING:
            status = "added"
        elif vb is MISSING:
            status = "removed"
        else:
            status = "unchanged" if strict_equal(va, vb) else "modified"
        counts[status] += 1
        sensitive = a.is_sensitive(path) or b.is_sensitive(path)

        def shown(analysis: Analysis, value: Any, path: PathKey = path) -> str | None:
            if value is MISSING:
                return None
            return display(analysis.redact(value, path))

        entries.append(
            DiffEntry(
                path=path,
                status=status,
                a_shown=shown(a, va),
                b_shown=shown(b, vb),
                a_kind=None if va is MISSING else value_kind(va),
                b_kind=None if vb is MISSING else value_kind(vb),
                sensitive=sensitive,
                a_source=None if va is MISSING else a.final_location(path),
                b_source=None if vb is MISSING else b.final_location(path),
            )
        )
    return DiffResult(entries, counts)


def comparison_presets(request: AnalysisRequest) -> list[tuple[str, AnalysisRequest]]:
    """Meaningful alternative configurations to compare the current one against."""
    presets: list[tuple[str, AnalysisRequest]] = []
    if request.values_files or request.set_options:
        presets.append(("Chart defaults only", request.with_files(()).with_set_options(())))
    if request.values_files:
        presets.append(
            ("Without the last values file", request.with_files(request.values_files[:-1]))
        )
    if len(request.values_files) >= 2:
        reversed_files = tuple(reversed(request.values_files))
        if reversed_files != request.values_files:
            presets.append(("Values files in reverse order", request.with_files(reversed_files)))
    if request.set_options:
        presets.append(("Without --set options", request.with_set_options(())))
    return presets
