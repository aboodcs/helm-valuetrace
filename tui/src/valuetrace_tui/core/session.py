"""Optional, minimal session memory: recent chart directories and values file order.

Stores paths only. ``--set*`` options and every resolved value are deliberately
never persisted because they may contain secrets. The file is created with mode
0600 inside a 0700 directory and can be deleted at any time (``--clear-session``).
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

MAX_RECENT = 10


def default_session_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    if base:
        root = Path(base)
    elif os.name == "nt":  # pragma: no cover
        root = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    else:
        root = Path.home() / ".config"
    return root / "valuetrace-tui" / "session.json"


@dataclass
class RecentProject:
    chart: str
    files: list[str] = field(default_factory=list)
    last_used: float = 0.0


class SessionStore:
    def __init__(self, path: Path | None, enabled: bool = True) -> None:
        self.path = path
        self.enabled = enabled and path is not None
        self.recent: list[RecentProject] = []
        self.tour_seen = False
        if self.enabled:
            self._load()

    def _load(self) -> None:
        assert self.path is not None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            items = data.get("recent", [])
            self.tour_seen = data.get("tour_seen") is True
        except (OSError, ValueError, AttributeError):
            return
        for item in items:
            if (
                isinstance(item, dict)
                and isinstance(item.get("chart"), str)
                and isinstance(item.get("files", []), list)
                and all(isinstance(f, str) for f in item.get("files", []))
            ):
                self.recent.append(
                    RecentProject(
                        item["chart"], list(item.get("files", [])), float(item.get("last_used", 0))
                    )
                )
        self.recent = self.recent[:MAX_RECENT]

    def remember(self, chart: Path, files: tuple[Path, ...]) -> None:
        if not self.enabled:
            return
        chart_text = str(chart)
        self.recent = [r for r in self.recent if r.chart != chart_text]
        self.recent.insert(0, RecentProject(chart_text, [str(f) for f in files], time.time()))
        del self.recent[MAX_RECENT:]
        self._save()

    def mark_tour_seen(self) -> None:
        if self.enabled and not self.tour_seen:
            self.tour_seen = True
            self._save()

    def lookup(self, chart: Path) -> RecentProject | None:
        return next((r for r in self.recent if r.chart == str(chart)), None)

    def _save(self) -> None:
        assert self.path is not None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            payload = {
                "version": 1,
                "tour_seen": self.tour_seen,
                "recent": [r.__dict__ for r in self.recent],
            }
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".session-")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(payload, stream, indent=2)
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
        except OSError:
            self.enabled = False  # session memory is optional; never fail the app

    @staticmethod
    def clear(path: Path) -> bool:
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return False
