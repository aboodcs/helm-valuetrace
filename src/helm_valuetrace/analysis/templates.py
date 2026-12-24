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

import contextlib
import difflib
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

from helm_valuetrace.fileio import InputLimitError, InputReadError, iter_text_files, read_local
from helm_valuetrace.models import Assignment, PathKey, SourceType, UnknownValue, path_text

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


# Names in the lists that Kubernetes reads: env, tolerations, ports, volumes, hosts... A chart
# often has such a list empty, so its own values cannot say which names are right.
_LIST_NAMES = frozenset(
    {"name", "value", "valueFrom", "key", "operator", "effect", "tolerationSeconds", "optional"}
    | {"secretKeyRef", "configMapKeyRef", "secretRef", "configMapRef", "fieldRef", "fieldPath"}
    | {"mountPath", "subPath", "readOnly", "configMap", "secret", "secretName", "emptyDir"}
    | {"hostPath", "persistentVolumeClaim", "claimName", "items", "port", "containerPort"}
    | {"targetPort", "nodePort", "protocol", "host", "hosts", "path", "pathType", "paths"}
    | {"image", "command", "args", "env", "envFrom", "volumeMounts", "resources"}
)
MAX_SCHEMA_BYTES = 8 * 1024 * 1024
_WORD_IN_TEMPLATE = re.compile(r"[.\"`$]([A-Za-z_][\w\-]{0,127})")


def words_in_chart(chart_dirs: Iterable[Path]) -> Callable[[], set[str]]:
    """Every name that a template or a schema mentions in any way, read when first needed.

    A name in there is never taken for swapped letters or for a typo in a list.
    """
    known: set[str] | None = None

    def words() -> set[str]:
        nonlocal known
        if known is None:
            known = set()
            for folder in chart_dirs:
                known |= _words_of(Path(folder))
        return known

    return words


def _words_of(chart_dir: Path) -> set[str]:
    found: set[str] = set()
    with contextlib.suppress(InputLimitError, OSError):
        texts = iter_text_files(chart_dir / "templates", {".yaml", ".yml", ".tpl", ".txt"})
        with closing(texts) as files:
            for _path, text in files:
                found.update(_WORD_IN_TEMPLATE.findall(text))
    with contextlib.suppress(InputLimitError, InputReadError, OSError):
        schema = read_local(chart_dir / "values.schema.json", MAX_SCHEMA_BYTES)
        found.update(_WORD_IN_TEMPLATE.findall(schema.decode("utf-8", "replace")))
    return found


def _is_slip(typed: str, meant: str) -> bool:
    """``tga`` for ``tag`` (two neighbours swapped), ``prto`` for ``port`` (one letter moved,
    in a name of four letters or more) or ``Tag`` (another case).

    Names in capitals are left alone: ``http_proxy`` next to ``HTTP_PROXY`` is no mistake.
    """
    if len(typed) != len(meant) or typed == meant or len(typed) < 3:
        return False
    if typed.lower() == meant.lower():
        return not (typed.isupper() or meant.isupper())
    wrong = [i for i, (a, b) in enumerate(zip(typed, meant, strict=True)) if a != b]
    if not wrong or (len(typed) < 4 and len(wrong) > 2):
        return False
    here, there = typed[wrong[0] : wrong[-1] + 1], meant[wrong[0] : wrong[-1] + 1]
    # The part that differs is the same letters with one of them moved from end to end.
    return here == there[1:] + there[0] or here == there[-1] + there[:-1]


def _slip_of(name: str, names: Iterable[str], words: Callable[[], set[str]] | None) -> str | None:
    meant = next((n for n in sorted(names) if _is_slip(name, n)), None)
    return meant if meant is not None and words is not None and name not in words() else None


def typos_in_lists(
    history: Mapping[PathKey, Sequence[Assignment]],
    defaults: Sequence[tuple[PathKey, Any]],
    words: Callable[[], set[str]],
) -> list[UnknownValue]:
    """Keys inside list items that look like a typo: ``env[0].nmae``.

    The names in the chart's own items of the same list are the right ones. When it has none,
    only swapped letters in a name that Kubernetes knows are reported. An item that also has
    the right name is left alone, and so is every name that the chart mentions.
    """
    items: dict[tuple[str, PathKey], set[str]] = {}
    for path, assignments in history.items():
        for assignment in assignments:
            if assignment.source_type in _CHART_SOURCES:
                continue
            for section, name in _keys_in_items(path, assignment.value):
                items.setdefault((assignment.source, section), set()).add(name)
    found = []
    for (source, section), typed in items.items():
        right = _names_in_items(section, defaults)
        for name in sorted(typed - right):
            if right:
                close = difflib.get_close_matches(name, sorted(right), n=1, cutoff=NEAR_MISS)
                meant = close[0] if close else _slip_of(name, right, words)
            else:
                meant = None if name in _LIST_NAMES else _slip_of(name, _LIST_NAMES, words)
            if meant is None or meant in typed or name in words():
                continue
            path = (*section, name)
            found.append(UnknownValue(path_text(path), source, path_text((*section, meant)), path))
    return found


def _keys_in_items(path: PathKey, value: Any) -> Iterator[tuple[PathKey, str]]:
    """Every key below a list item in one written value, with the section it stands in."""
    first = next((i for i, part in enumerate(path) if isinstance(part, int)), len(path))
    for at in range(first + 1, len(path)):  # --set 'env[0].name=x'
        if isinstance(path[at], str):
            yield path[:at], str(path[at])
    pending: list[tuple[PathKey, Any]] = [(path, value)]
    while pending:
        section, node = pending.pop()
        if isinstance(node, list):
            pending.extend(((*section, i), node[i]) for i in reversed(range(len(node))))
        elif isinstance(node, dict):
            in_item = any(isinstance(part, int) for part in section)
            if in_item:
                yield from ((section, str(key)) for key in node)
            pending.extend(((*section, str(key)), node[key]) for key in reversed(node))


_CHART_SOURCES = (SourceType.DEFAULT, SourceType.DEPENDENCY, SourceType.GLOBAL)


def _names_in_items(section: PathKey, defaults: Sequence[tuple[PathKey, Any]]) -> set[str]:
    """The keys the chart defines at *section*, in any item of the lists on the way."""
    names: set[str] = set()
    for prefix, values in defaults:
        if section[: len(prefix)] != prefix:
            continue
        nodes = [values]
        for part in section[len(prefix) :]:
            if isinstance(part, int):
                nodes = [item for node in nodes if isinstance(node, list) for item in node]
            else:
                nodes = [node[part] for node in nodes if isinstance(node, dict) and part in node]
        names.update(str(key) for node in nodes if isinstance(node, dict) for key in node)
    return names


def still_unknown(
    unknown: Iterable[UnknownValue],
    referenced: set[str],
    defaults: Sequence[tuple[PathKey, Any]],
    words: Callable[[], set[str]] | None = None,
) -> list[UnknownValue]:
    """The unknown keys that the chart's templates do not explain (B6, N2).

    A key is known when a template writes it, or a key below it. A template that only
    mentions a section around it (``with .Values.image``) may read any key in there, so
    the key is known too, unless it looks like a typo of a key that the chart defines in
    the same place: ``image.tagg`` next to ``image.tag``.

    ``defaults`` holds the chart's own values and those of its subcharts, each with the
    path where it belongs. ``words`` gives the names the chart mentions anywhere; with it,
    swapped letters in short names count too (``image.tga``). Both programs use this function.
    """
    left = []
    for item in unknown:
        path = item.path if item.path is not None else tuple(item.key.split("."))
        covered = _named_part(path, referenced)
        if covered == 0:
            left.append(item)
        elif covered < len(path):
            meant = _near_miss(path, covered, defaults, words)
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
    path: PathKey,
    covered: int,
    defaults: Sequence[tuple[PathKey, Any]],
    words: Callable[[], set[str]] | None = None,
) -> PathKey | None:
    """The key that the first undefined part of *path* is probably a typo of."""
    for at in range(covered, len(path)):
        siblings = _defined_names(path[:at], defaults)
        name = str(path[at])
        if name not in siblings:
            close = difflib.get_close_matches(name, sorted(siblings), n=1, cutoff=NEAR_MISS)
            meant = close[0] if close else _slip_of(name, siblings, words)
            return (*path[:at], meant) if meant is not None else None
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
