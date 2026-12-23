"""YAML look-alike traps: what you wrote is not what Helm reads.

Detected by comparing the *text* of the winning line in a values file with the *value* the
engine recorded (the same value real Helm templates see, verified against Helm 3 and 4).
List items are checked one by one (``- NO``, ``[NO, yes]``, ``enabled: no`` inside an item).
The chart's own defaults are checked too; those traps are marked ``chart_default`` so they
can be reported as notes: the user may not own the chart. Sensitive values are never
inspected or echoed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from . import engine_api as eng
from .analysis import Analysis
from .engine_api import PathKey, final_assignment, path_text

_BOOL_WORDS = {"yes", "no", "on", "off", "y", "n"}
_LINE = re.compile(
    r"""^\s*(?:-\s+)?["']?(?P<key>[^:"'#]+?)["']?\s*:\s+(?P<val>[^#]*?)\s*(?:#.*)?$"""
)
_ITEM = re.compile(r"""^\s*-\s+(?P<val>[^#]*?)\s*(?:#.*)?$""")
# One item of a flat flow list, quoted or not, up to its comma.
_FLOW_ITEM = re.compile(r"""\s*("(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^,"']*)\s*,""")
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
    chart_default: bool = False  # in the chart's own values.yaml (or a subchart's)


class _Lines:
    def __init__(self) -> None:
        self._cache: dict[Path, list[str] | None] = {}
        self._items: dict[Path, dict[PathKey, int]] = {}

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

    def item_lines(self, file: Path) -> dict[PathKey, int]:
        """Line of every node in *file*, list items included (from the engine's loader)."""
        key = Path(str(file) + "\0items")
        if key not in self._items:
            try:
                self._items[key] = eng.load_values_file(file)[1]
            except (eng.ValueTraceError, OSError):
                self._items[key] = {}
        return self._items[key]


_LAYER_KINDS = {"values-file": False, "default": True, "subchart-default": True}


def find_traps(a: Analysis) -> list[Trap]:
    reader = _Lines()
    out: list[Trap] = []
    for path in a.leaf_paths:
        if not path or not isinstance(path[-1], str):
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
        if layer is None or layer.file is None or layer.kind not in _LAYER_KINDS:
            continue
        chart_default = _LAYER_KINDS[layer.kind]
        where = a.short_location(loc)
        value = _final_value(a, path)
        if isinstance(value, list):
            lines = reader.item_lines(layer.file)
            for item_path, item in _list_leaves(path, value):
                if a.redaction_enabled and a.is_sensitive_name(item_path):
                    continue
                number = lines.get(item_path)
                if number is None:
                    continue
                text = reader.line(layer.file, number)
                item_where = where.rpartition(":")[0] + f":{number}"
                for written, seen, last in _written_items(text, item_path, item):
                    trap = _trap(item_path, item_where, written, seen, last, chart_default)
                    if trap is not None:
                        out.append(trap)
            continue
        text = reader.line(layer.file, int(num))
        m = _LINE.match(text) if text is not None else None
        if not m or m.group("key").strip() != path[-1]:
            continue
        written = m.group("val").strip()
        trap = _trap(path, where, written, value, f'{path[-1]}: "{written}"', chart_default)
        if trap is not None:
            out.append(trap)
    return out


def _list_leaves(path: PathKey, value: list) -> list[tuple[PathKey, object]]:
    """Scalar items of a list, and scalar leaves of maps inside it, with their paths."""
    found: list[tuple[PathKey, object]] = []

    def walk(node: object, at: PathKey, depth: int) -> None:
        if depth > 32:
            return
        if isinstance(node, list):
            for index, child in enumerate(node):
                walk(child, (*at, index), depth + 1)
        elif isinstance(node, dict):
            for key, child in node.items():
                walk(child, (*at, key), depth + 1)
        else:
            found.append((at, node))

    walk(value, path, 0)
    return found


def _written_items(text: str | None, path: PathKey, value: object) -> list[tuple[str, object, str]]:
    """(written text, value, name to quote) for one list leaf on its line."""
    if text is None:
        return []
    last = path[-1]
    if isinstance(last, str):  # a key inside a list item: "- name: x" or "  enabled: no"
        m = _LINE.match(text)
        if m and m.group("key").strip() == last:
            written = m.group("val").strip()
            return [(written, value, f'{last}: "{written}"')]
        return []
    m = _ITEM.match(text)
    if m:  # "- NO"
        written = m.group("val").strip()
        return [(written, value, f'- "{written}"')]
    flow = _LINE.match(text)
    written = flow.group("val").strip() if flow else ""
    if written.startswith("[") and written.endswith("]") and not set(written[1:-1]) & set("[]{}"):
        items = [part.strip() for part in _FLOW_ITEM.findall(written[1:-1] + ",")]
        if 0 <= last < len(items):  # "[NO, yes]": the item at this index
            return [(items[last], value, f'"{items[last]}" in the list')]
    return []


def _trap(
    path: PathKey, where: str, written: str, value: object, quoted: str, chart_default: bool
) -> Trap | None:
    if not written or written[0] in "\"'|>[{&*!":
        return None  # quoted, block, flow, anchor/alias, tag: the author was explicit
    name = path_text(path)
    if isinstance(value, bool) and written.lower() in _BOOL_WORDS:
        word = "true" if value else "false"
        return Trap(
            path,
            where,
            written,
            f"{written} is read as {word}",
            f"{name} is written as {written} (no quotes), but YAML treats yes/no/on/off "
            f"as booleans, so Helm sees {word}.",
            f"If you meant the text, quote it: {quoted}",
            chart_default,
        )
    if isinstance(value, int) and not isinstance(value, bool) and _OCTAL.match(written):
        return Trap(
            path,
            where,
            written,
            f"{written} is read as {value}",
            f"{name} is written as {written}; a leading zero makes YAML read it as octal, "
            f"so Helm sees the number {value}.",
            f"If you meant the text, quote it: {quoted}",
            chart_default,
        )
    if isinstance(value, float) and _DECIMAL.match(written) and _num_text(value) != written:
        return Trap(
            path,
            where,
            written,
            f"{written} is read as {_num_text(value)}",
            f"{name} is written as {written}, but it is a number, so Helm sees "
            f"{_num_text(value)} (the trailing zero is lost).",
            f"For versions and tags, quote it: {quoted}",
            chart_default,
        )
    return None


def _num_text(value: float) -> str:
    return repr(value)


def _final_value(a: Analysis, path: PathKey):
    final = final_assignment(path, a.result.history)
    return final.value if final is not None else None
