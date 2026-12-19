"""Validation of user-selected values files before analysis."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .engine_api import ValueTraceError, load_values_file, terminal_safe


@dataclass(frozen=True)
class FileCheck:
    ok: bool
    message: str  # error when not ok; otherwise a short description
    warning: str | None = None


def check_values_file(path: Path, chart_dir: Path | None = None) -> FileCheck:
    """Parse with the engine loader; the file must be a YAML/JSON mapping."""
    if not path.exists():
        return FileCheck(False, f"File not found: {path}")
    if not path.is_file():
        return FileCheck(False, f"Not a file: {path}")
    try:
        values, _lines, _cols = load_values_file(path.resolve())
    except ValueTraceError as exc:
        return FileCheck(False, terminal_safe(str(exc)))
    warning = None
    if path.name == "Chart.yaml":
        warning = "Chart.yaml is chart metadata, not normally a values file"
    elif chart_dir is not None:
        try:
            rel = path.resolve().relative_to(chart_dir.resolve())
            if rel.parts and rel.parts[0] == "templates":
                warning = "File is inside the chart's templates/ directory"
        except ValueError:
            pass
    return FileCheck(True, f"{len(values)} top-level key(s)", warning)
