"""
Static template analysis — finds .Values.foo references in Helm templates.

IMPORTANT LIMITATIONS (documented honestly):
- Only detects static string references via regex matching .Values.<key>
- Many dynamic patterns are NOT detected (see LIMITATIONS list below)
- This analysis is purely informational — never causes exit code 2

LIMITATIONS:
  - Dynamic indexing (index .Values.foo .bar) is not detected
  - tpl calls with dynamic keys are not detected
  - with/range context changes may cause false negatives
  - include/template helper calls are not analyzed
  - Computed paths and variables are not detected
  - Whitespace control (- in {%- tags) does not affect detection
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Iterable, Sequence
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

from helm_valuetrace.fileio import InputLimitError, iter_text_files
from helm_valuetrace.models import PathKey, UnknownValue, path_text

ROOT_VALUES_PATTERN = re.compile(r"\.Values(?![\w.])")
VALUES_REF_PATTERN = re.compile(r"\.Values\.([a-zA-Z0-9_.[\]]+)")

LIMITATIONS: list[str] = [
    "Dynamic indexing (index .Values.foo .bar) is not detected",
    "tpl calls and dynamic key generation are not detected",
    "with/range context switching may cause references to be missed",
    "Helper files are scanned, but helper execution and arguments are not resolved",
    "Computed paths, variables, and subchart context are not detected",
]


# The static scan of templates for .Values references. One scanner, with file and line:
# find_value_reference_locations. find_value_references (files only), referenced_keys
# and still_unknown are built on it, for the report, --template-analysis, unknown keys
# and the terminal app.
TEMPLATE_COMMENT_PATTERN = re.compile(r"{{-?\s*/\*.*?\*/\s*-?}}", re.DOTALL)
TEMPLATE_ACTION_PATTERN = re.compile(r"{{-?(?P<body>.*?)-?}}", re.DOTALL)
TEMPLATE_STRING_PATTERN = re.compile(r'"(?:\\.|[^"\\])*"|`[^`]*`|\'(?:\\.|[^\'\\])*\'', re.DOTALL)


def _without_template_comments(text: str) -> str:
    """Mask Go-template comments without moving match offsets or line numbers."""

    def mask(match: re.Match[str]) -> str:
        return "".join("\n" if char == "\n" else " " for char in match.group())

    return TEMPLATE_COMMENT_PATTERN.sub(mask, text)


def _without_template_strings(text: str) -> str:
    """Mask quoted Go-template string literals without moving source offsets."""

    def mask(match: re.Match[str]) -> str:
        return "".join("\n" if char == "\n" else " " for char in match.group())

    return TEMPLATE_STRING_PATTERN.sub(mask, text)


def find_value_reference_locations(chart_dir: Path) -> dict[str, list[tuple[str, int]]]:
    """Return static reference locations as ``{path: [(template, line), ...]}``.

    One-based lines of direct matches inside Go-template actions only; template
    comments and quoted action strings are excluded. Files are read through the
    bounded ``iter_text_files``, and at most 100,000 matches are read.
    """
    refs: dict[str, list[tuple[str, int]]] = {}
    templates_dir = chart_dir / "templates"
    occurrences = 0
    with closing(iter_text_files(templates_dir, {".yaml", ".yml", ".tpl", ".txt"})) as files:
        for relative_path, raw in files:
            relative = str(Path("templates") / relative_path)
            text = _without_template_comments(raw)
            for action in TEMPLATE_ACTION_PATTERN.finditer(text):
                body_start = action.start("body")
                body = _without_template_strings(action.group("body"))
                for pattern, fixed_key in ((ROOT_VALUES_PATTERN, ""), (VALUES_REF_PATTERN, None)):
                    for match in pattern.finditer(body):
                        occurrences += 1
                        if occurrences > 100000:
                            raise InputLimitError
                        key = fixed_key if fixed_key is not None else match.group(1)
                        line = text.count("\n", 0, body_start + match.start()) + 1
                        refs.setdefault(key, []).append((relative, line))
    return {key: sorted(locations) for key, locations in refs.items()}


def find_value_references(chart_dir: Path) -> dict[str, list[str]]:
    """Return ``{key: [template_file, ...]}`` for each static reference."""
    return {
        key: sorted({template for template, _line in locations})
        for key, locations in find_value_reference_locations(chart_dir).items()
    }


def referenced_keys(chart_dir: Path) -> set[str]:
    """Keys the chart's templates name directly: ``.Values.a.b`` gives ``a.b``.

    ``.Values`` used as a whole (passed to a helper, ``toYaml .Values``) names no key
    and is not included. A chart too large to scan gives an empty set.
    """
    try:
        found = find_value_references(chart_dir)
    except (InputLimitError, OSError):
        return set()
    return {key.rstrip(".") for key in found if key.strip(".")}


# How alike (difflib) two names must be for one to be a typo of the other.
NEAR_MISS = 0.8


def still_unknown(
    unknown: Iterable[UnknownValue],
    referenced: set[str],
    defaults: Sequence[tuple[PathKey, Any]],
) -> list[UnknownValue]:
    """The unknown keys that the chart's templates do not explain (B6, N2).

    A key is known when a template writes it, or a key below it. A template that only
    mentions a section around it (``with .Values.image``) may read any key in there, so
    the key is known too, unless it looks like a typo of a key that the chart defines in
    the same place: ``image.tagg`` next to ``image.tag``.

    ``defaults`` holds the chart's own values and those of its subcharts, each with the
    path where it belongs. Both programs use this one function.
    """
    left = []
    for item in unknown:
        path = item.path if item.path is not None else tuple(item.key.split("."))
        covered = _named_part(path, referenced)
        if covered == 0:
            left.append(item)
        elif covered < len(path):
            meant = _near_miss(path, covered, defaults)
            if meant is not None:
                left.append(replace(item, suggestion=path_text(meant), path=path))
    return left


def _named_part(path: PathKey, referenced: set[str]) -> int:
    """How many parts of *path*, from its start, a template writes literally."""
    key = path_text(path)
    if key in referenced or any(ref.startswith((key + ".", key + "[")) for ref in referenced):
        return len(path)
    return next((n for n in range(len(path) - 1, 0, -1) if path_text(path[:n]) in referenced), 0)


def _near_miss(
    path: PathKey, covered: int, defaults: Sequence[tuple[PathKey, Any]]
) -> PathKey | None:
    """The key that the first undefined part of *path* is probably a typo of."""
    for at in range(covered, len(path)):
        siblings = _defined_names(path[:at], defaults)
        name = str(path[at])
        if name not in siblings:
            close = difflib.get_close_matches(name, sorted(siblings), n=1, cutoff=NEAR_MISS)
            return (*path[:at], close[0]) if close else None
    return None


def _defined_names(section: PathKey, defaults: Sequence[tuple[PathKey, Any]]) -> set[str]:
    """The keys the chart itself defines directly in *section*."""
    names: set[str] = set()
    for prefix, values in defaults:
        if section[: len(prefix)] != prefix:
            if section == prefix[: len(section)]:
                names.add(str(prefix[len(section)]))
            continue
        node = values
        for part in section[len(prefix) :]:
            node = node.get(part) if isinstance(node, dict) else None
        if isinstance(node, dict):
            names.update(str(key) for key in node)
    return names
