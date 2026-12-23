"""YAML look-alike traps: what you wrote is not what Helm reads.

Detected by comparing the *text* of the winning line in the user's values file with the
*value* the engine recorded (the same value real Helm templates see, verified against
Helm 3 and 4). Sensitive values are never inspected or echoed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .analysis import Analysis
from .engine_api import PathKey, final_assignment, path_text

_BOOL_WORDS = {"yes", "no", "on", "off", "y", "n"}
_LINE = re.compile(
    r"""^\s*(?:-\s+)?["']?(?P<key>[^:"'#]+?)["']?\s*:\s+(?P<val>[^#]*?)\s*(?:#.*)?$"""
)
_OCTAL = re.compile(r"^0[0-7]+$")
_DECIMAL = re.compile(r"^[+-]?\d+\.\d+$")
_MAX_FILE = 5_000_000


@dataclass(frozen=True)
class Trap:
    path: PathKey
    location: str  # "values.yaml:3" style, as shown to the user
    written: str  # the text the user wrote, e.g. NO
    title: str
    detail: str
    fix: str


class _Lines:
    def __init__(self) -> None:
        self._cache: dict[Path, list[str] | None] = {}

    def line(self, file: Path, number: int) -> str | None:
        if file not in self._cache:
            try:
                if file.stat().st_size > _MAX_FILE:
                    self._cache[file] = None
                else:
                    text = file.read_text(encoding="utf-8", errors="replace")
                    self._cache[file] = text.splitlines()
            except OSError:
                self._cache[file] = None
        lines = self._cache[file]
        return lines[number - 1] if lines and 1 <= number <= len(lines) else None


def find_traps(a: Analysis) -> list[Trap]:
    reader = _Lines()
    out: list[Trap] = []
    for path in a.leaf_paths:
        last = path[-1] if path else None
        if not isinstance(last, str):
            continue
        # By name, not by value: the trap quotes what was written, and under a secret
        # name that text is the secret even when YAML turned it into a boolean.
        if a.redaction_enabled and a.is_sensitive_name(path):
            continue
        loc = a.final_location(path)
        label, sep, num = (loc or "").rpartition(":")
        if not (sep and num.isdigit()):
            continue
        idx = a.layer_index(label)
        layer = a.layers[idx] if idx is not None else None
        if layer is None or layer.file is None or layer.kind != "values-file":
            continue
        text = reader.line(layer.file, int(num))
        m = _LINE.match(text) if text is not None else None
        if not m or m.group("key").strip() != last:
            continue
        written = m.group("val").strip()
        if not written or written[0] in "\"'|>[{&*!":
            continue  # quoted, block, flow, anchor/alias, tag: the author was explicit
        value = _final_value(a, path)
        where = a.short_location(loc)
        name = path_text(path)
        if isinstance(value, bool) and written.lower() in _BOOL_WORDS:
            word = "true" if value else "false"
            out.append(
                Trap(
                    path,
                    where,
                    written,
                    f"{written} is read as {word}",
                    f"{name} is written as {written} (no quotes), but YAML treats yes/no/on/off "
                    f"as booleans, so Helm sees {word}.",
                    f'If you meant the text, quote it: {last}: "{written}"',
                )
            )
        elif isinstance(value, int) and not isinstance(value, bool) and _OCTAL.match(written):
            out.append(
                Trap(
                    path,
                    where,
                    written,
                    f"{written} is read as {value}",
                    f"{name} is written as {written}; a leading zero makes YAML read it as octal, "
                    f"so Helm sees the number {value}.",
                    f'If you meant the text, quote it: {last}: "{written}"',
                )
            )
        elif isinstance(value, float) and _DECIMAL.match(written) and _num_text(value) != written:
            out.append(
                Trap(
                    path,
                    where,
                    written,
                    f"{written} is read as {_num_text(value)}",
                    f"{name} is written as {written}, but it is a number, so Helm sees "
                    f"{_num_text(value)} (the trailing zero is lost).",
                    f'For versions and tags, quote it: {last}: "{written}"',
                )
            )
    return out


def _num_text(value: float) -> str:
    return repr(value)


def _final_value(a: Analysis, path: PathKey):
    final = final_assignment(path, a.result.history)
    return final.value if final is not None else None
