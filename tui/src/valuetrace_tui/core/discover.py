"""Find Helm charts near the user so nobody has to type a path.

Read-only: lists directory names and checks for a ``Chart.yaml`` file. Never opens values.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

SKIP = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".cache",
    ".local",
    ".npm",
    ".cargo",
    "snap",
    "site-packages",
    "charts",  # sub-charts live inside their parent chart
    "templates",
}


def has_chart(folder: Path) -> bool:
    """True if ``folder`` holds a Chart.yaml; an unreadable folder is simply not a chart.

    ``Path.is_file`` re-raises PermissionError (e.g. another user's private
    folder in /tmp), which crashed the picker while drawing the folder tree.
    """
    try:
        return (Path(folder) / "Chart.yaml").is_file()
    except OSError:
        return False


def demo_chart() -> Path | None:
    """The small chart shipped inside the package (None if it was stripped out)."""
    path = Path(__file__).resolve().parent.parent / "demo" / "shop"
    return path if has_chart(path) else None


def discover_charts(
    roots: list[Path], max_depth: int = 4, limit: int = 60, seconds: float = 2.5
) -> list[Path]:
    """Charts under ``roots`` (nearest first). Stops at ``limit`` results or ``seconds``."""
    deadline = time.monotonic() + seconds
    found: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        try:
            root = root.expanduser().resolve()
        except OSError:
            continue
        queue = [(root, 0)]
        while queue and len(found) < limit and time.monotonic() < deadline:
            here, depth = queue.pop(0)
            if here in seen:
                continue
            seen.add(here)
            try:
                entries = sorted(os.scandir(here), key=lambda e: e.name)
            except OSError:
                continue
            if any(e.name == "Chart.yaml" and e.is_file() for e in entries):
                found.append(here)
                continue  # do not descend into a chart
            if depth >= max_depth:
                continue
            for entry in entries:
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if is_dir and entry.name not in SKIP and not entry.name.startswith("."):
                    queue.append((Path(entry.path), depth + 1))
    return found
