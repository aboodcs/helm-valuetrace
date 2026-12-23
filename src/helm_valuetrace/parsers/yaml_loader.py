"""
YAML loader with line and column tracking for Helm values files.

Preserves structural location metadata (1-indexed line and column numbers)
for leaf keys and mappings so that provenance reporting can pinpoint exact
source locations.
"""

from __future__ import annotations

import math
import re
import struct
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from helm_valuetrace.exceptions import ValueTraceError
from helm_valuetrace.fileio import InputLimitError, read_local
from helm_valuetrace.models import PathKey


def collect_location_info(
    node: Node | None,
    prefix: PathKey = (),
) -> tuple[dict[PathKey, int], dict[PathKey, int]]:
    """Recursively collect line and column numbers from a YAML node tree.

    Returns two dicts: lines (1-indexed) and columns (1-indexed).
    Both use the same PathKey. Values are collected at the deepest leaf
    that has location information.
    """
    if node is None:
        return {}, {}

    if isinstance(node, MappingNode):
        if not node.value and prefix:
            line = node.start_mark.line + 1
            col = node.start_mark.column + 1
            return {prefix: line}, {prefix: col}
        lines: dict[PathKey, int] = {}
        cols: dict[PathKey, int] = {}
        for key_node, value_node in node.value:
            if not isinstance(key_node, ScalarNode):
                continue
            child_path = prefix + (str(key_node.value),)
            child_lines, child_cols = collect_location_info(value_node, child_path)
            lines.update(child_lines)
            cols.update(child_cols)
        return lines, cols

    if isinstance(node, SequenceNode):
        lines, cols = {}, {}
        if prefix:
            lines[prefix] = node.start_mark.line + 1
            cols[prefix] = node.start_mark.column + 1
        for index, child in enumerate(node.value):
            child_lines, child_cols = collect_location_info(child, (*prefix, index))
            lines.update(child_lines)
            cols.update(child_cols)
        return lines, cols

    if prefix:
        line = node.start_mark.line + 1
        col = node.start_mark.column + 1
        return {prefix: line}, {prefix: col}
    return {}, {}


_collect_location_info = collect_location_info


def collect_line_numbers(node: Node | None, prefix: PathKey = ()) -> dict[PathKey, int]:
    """Collect line numbers only (backward-compatible helper)."""
    lines, _ = collect_location_info(node, prefix)
    return lines


_collect_line_numbers = collect_line_numbers


MAX_INPUT_BYTES = 8 * 1024 * 1024
MAX_DEPTH = 64
MAX_NODES = 100_000
_TOO_BIG = (
    f"YAML exceeds depth or node limit ({MAX_DEPTH} levels, {MAX_NODES:,} entries, "
    "counting repeated anchors). Split the file or remove nested anchors"
)


class _ValuesLoader(yaml.SafeLoader):
    """Safe YAML construction with bounded composition and Helm scalar rules."""

    def __init__(self, stream: str):
        super().__init__(stream)
        self._depth = 0
        self._nodes = 0

    def resolve(self, kind, value, implicit):
        tag = super().resolve(kind, value, implicit)
        if tag == "tag:yaml.org,2002:float" and implicit[0]:
            clean = value.replace("_", "")
            if "e" in clean.lower() and not math.isfinite(float(clean)):
                return "tag:yaml.org,2002:str"
        if tag == "tag:yaml.org,2002:value":  # a plain "=", special in YAML 1.1 only
            return "tag:yaml.org,2002:str"
        return tag

    def compose_node(self, parent, index):
        self._depth += 1
        self._nodes += 1
        try:
            if self._depth > MAX_DEPTH or self._nodes > MAX_NODES:
                raise ValueTraceError(_TOO_BIG)
            node = super().compose_node(parent, index)
            # "<<" merges only as a mapping key (which has no index); elsewhere it is text.
            is_key = isinstance(parent, MappingNode) and index is None
            if node is not None and node.tag == "tag:yaml.org,2002:merge" and not is_key:
                node.tag = "tag:yaml.org,2002:str"
            return node
        finally:
            self._depth -= 1


def _construct_number(loader: _ValuesLoader, node: ScalarNode):
    return _parse_number(node)


def _parse_integer(raw: str) -> int:
    clean = raw.replace("_", "")
    signless = clean.lstrip("+-")
    base = 0 if signless.lower().startswith(("0x", "0b", "0o")) else 10
    if len(signless) > 1 and signless.startswith("0") and base == 10:
        base = 8
    return int(clean, base)


# Integers above 2**53 are rounded by Helm; a collector (see collect_rounded_numbers)
# records the line of each, so the caller can warn with file, line and key.
_ROUNDED: ContextVar[list[int] | None] = ContextVar("rounded_numbers", default=None)


@contextmanager
def collect_rounded_numbers() -> Iterator[list[tuple[str, int, str]]]:
    """Collect ``(file, line, key)`` for every integer Helm would round, while active."""
    found: list[tuple[str, int, str]] = []
    token = _ROUNDED_FILES.set(found)
    try:
        yield found
    finally:
        _ROUNDED_FILES.reset(token)


_ROUNDED_FILES: ContextVar[list[tuple[str, int, str]] | None] = ContextVar(
    "rounded_number_files", default=None
)


def _helm_integer(raw: str, integer: int) -> int | float | str:
    """What Helm makes of a YAML integer: values pass through JSON, so beyond 2**53 an
    integer becomes the nearest float64. A hex, octal or binary integer that does not
    fit in 64 bits is not a number for Helm's YAML parser: it stays text."""
    if abs(integer) <= 2**53:
        return integer
    signless = raw.replace("_", "").lstrip("+-")
    decimal = not signless.lower().startswith(("0x", "0b", "0o")) and not (
        len(signless) > 1 and signless.startswith("0")
    )
    if decimal or -(2**63) <= integer < 2**64:
        return float(integer)
    return raw


def _parse_number(node: ScalarNode) -> int | float | str:
    try:
        if node.tag.endswith(":int"):
            integer = _parse_integer(node.value)
            result = _helm_integer(node.value, integer)
            if result is not integer:
                lines = _ROUNDED.get()
                if lines is not None:
                    lines.append(node.start_mark.line + 1)
            return result
        number = float(node.value.replace("_", ""))
        if not math.isfinite(number):
            raise ValueTraceError("Non-finite YAML numbers are unsupported")
        return number
    except (ValueError, OverflowError):
        raise ValueTraceError("Invalid or unsupported YAML numeric value") from None


def _construct_binary(loader: _ValuesLoader, node: ScalarNode):
    return loader.construct_yaml_binary(node).decode("utf-8", errors="replace")


_ValuesLoader.yaml_implicit_resolvers = {
    key: [
        (tag, regex)
        for tag, regex in entries
        if tag
        not in {"tag:yaml.org,2002:timestamp", "tag:yaml.org,2002:int", "tag:yaml.org,2002:float"}
    ]
    for key, entries in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_ValuesLoader.add_implicit_resolver(
    "tag:yaml.org,2002:int",
    re.compile(r"^[+-]?(?:0[bB][01_]+|0[xX][0-9a-fA-F_]+|0[oO][0-7_]+|0[0-7_]+|[1-9][0-9_]*|0)$"),
    list("-+0123456789"),
)
_ValuesLoader.add_implicit_resolver(
    "tag:yaml.org,2002:float",
    re.compile(
        r"^[+-]?(?:[0-9][0-9_]*(?:\.[0-9_]*)?(?:[eE][+-]?[0-9][0-9_]*)?|\.[0-9_]+(?:[eE][+-]?[0-9][0-9_]*)?|\.(?:inf|Inf|INF|nan|NaN|NAN))$"
    ),
    list("-+0123456789."),
)
_ValuesLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile(r"^(?:y|Y|n|N)$"), list("yYnN")
)
_ValuesLoader.bool_values = {**yaml.SafeLoader.bool_values, "y": True, "n": False}
_ValuesLoader.add_constructor("tag:yaml.org,2002:int", _construct_number)
_ValuesLoader.add_constructor("tag:yaml.org,2002:float", _construct_number)
_ValuesLoader.add_constructor("tag:yaml.org,2002:timestamp", yaml.SafeLoader.construct_scalar)
_ValuesLoader.add_constructor("tag:yaml.org,2002:binary", _construct_binary)


def _float_key(number: float) -> str:
    """Spell a float key as Helm does: shortest 32-bit form, exponent from 1e+06 up."""
    try:
        single = struct.unpack("<f", struct.pack("<f", number))[0]
    except OverflowError:
        return ".inf" if number > 0 else "-.inf"
    for precision in range(9):
        text = f"{single:.{precision}e}"
        if struct.unpack("<f", struct.pack("<f", float(text)))[0] == single:
            break
    exponent = int(text.partition("e")[2])
    return text if not -4 <= exponent < 6 else f"{float(text):.{max(precision - exponent, 0)}f}"


def _stringify_keys(node: MappingNode) -> None:
    """Turn number and boolean keys into strings, as Helm's YAML-to-JSON step does.

    ``80: http`` becomes the key "80" and ``on: x`` becomes "true". The nodes are
    edited in place so that values and line numbers agree on the final key.
    """
    origin: dict[str, str] = {}
    for key, _ in node.value:
        if not isinstance(key, ScalarNode):
            raise ValueTraceError(
                f"Line {key.start_mark.line + 1}: a mapping key must be plain text, "
                "not a list or a mapping"
            )
        kind = key.tag.rpartition(":")[2]
        if kind == "merge":
            continue
        if kind == "bool":
            key.value = "true" if _ValuesLoader.bool_values[key.value.lower()] else "false"
        elif kind == "int":
            number = _parse_integer(key.value)
            if not -(2**63) <= number < 2**63:
                raise ValueTraceError(
                    f"Line {key.start_mark.line + 1}: this number is too large to be a "
                    "mapping key; write it in quotes"
                )
            key.value = str(number)
        elif kind == "float":
            key.value = _float_key(_parse_number(key))
        elif kind not in ("str", "timestamp"):
            raise ValueTraceError(
                f"Line {key.start_mark.line + 1}: a mapping key cannot be {kind}; "
                "write it in quotes"
            )
        key.tag = "tag:yaml.org,2002:str"
        # Helm picks one of `80:` and `"80":` at random, so neither can be trusted.
        if origin.setdefault(key.value, kind) != kind:
            raise ValueTraceError(
                f"Line {key.start_mark.line + 1}: this key appears twice in different "
                'forms (for example 80 and "80"); keep only one'
            )


def _validate_node_graph(node: Node | None, *, stringify_keys: bool = True) -> None:
    """Bound expanded aliases before construction, and settle every mapping key.

    Values files follow Helm, which turns ``80:`` into "80". Rendered manifests do
    not go through that step, so their reader refuses such keys instead.
    """
    if node is None:
        return
    active: set[int] = set()
    stack = [(node, 0, False)]
    count = 0
    while stack:
        current, depth, exiting = stack.pop()
        if exiting:
            active.remove(id(current))
            continue
        count += 1
        if count > MAX_NODES or depth > MAX_DEPTH:
            raise ValueTraceError(_TOO_BIG)
        if id(current) in active:
            raise ValueTraceError("Recursive YAML aliases are unsupported")
        if current.tag not in {
            "tag:yaml.org,2002:map",
            "tag:yaml.org,2002:seq",
            "tag:yaml.org,2002:str",
            "tag:yaml.org,2002:null",
            "tag:yaml.org,2002:bool",
            "tag:yaml.org,2002:int",
            "tag:yaml.org,2002:float",
            "tag:yaml.org,2002:timestamp",
            "tag:yaml.org,2002:binary",
        }:
            raise ValueTraceError("Unsupported YAML tag")
        active.add(id(current))
        stack.append((current, depth, True))
        if isinstance(current, MappingNode):
            if stringify_keys:
                _stringify_keys(current)
            elif not all(
                isinstance(key, ScalarNode) and key.tag.endswith((":str", ":merge"))
                for key, _ in current.value
            ):
                raise ValueTraceError("YAML mapping keys must be strings")
            stack.extend((value, depth + 1, False) for _, value in reversed(current.value))
        elif isinstance(current, SequenceNode):
            stack.extend((child, depth + 1, False) for child in reversed(current.value))


def _replacement_paths(previous, incoming, prefix=()):
    replaced = set()
    for key, value in incoming.items():
        child = (*prefix, key)
        if isinstance(value, dict) and isinstance(previous.get(key), dict):
            replaced.update(_replacement_paths(previous[key], value, child))
        else:
            replaced.add(child)
    return replaced


_FIRST_DOCUMENT_ONLY: ContextVar[bool] = ContextVar("first_document_only", default=False)


@contextmanager
def helm3_values_documents(enabled: bool = True) -> Iterator[None]:
    """Within this block, values files use Helm 3's multi-document rule.

    Helm 3 reads only the first YAML document of a values file, even when it is
    empty, and never parses the rest; Helm 4 merges every document (checked with
    helm template 3.21.4 and 4.3.0).
    """
    token = _FIRST_DOCUMENT_ONLY.set(enabled)
    try:
        yield
    finally:
        _FIRST_DOCUMENT_ONLY.reset(token)


def _yaml_hint(error: Exception) -> str:
    """Say what is usually wrong, without quoting the file."""
    if "'\\t'" in (getattr(error, "problem", None) or ""):
        return "There is a tab in the indentation; YAML allows only spaces"
    return (
        "Common causes: an unclosed quote or bracket, wrong indentation, or a missing "
        "space after ':'. Check that line and the one above it"
    )


def load_values_file(
    path: Path,
    *,
    missing_ok: bool = False,
    first_document_only: bool | None = None,
    display_path: Path | str | None = None,
) -> tuple[dict[str, Any], dict[PathKey, int], dict[PathKey, int]]:
    """Load a bounded, JSON-compatible YAML mapping with reliable locations.

    Multi-document YAML files (multiple ``---`` separators) are supported.
    By default all non-empty mapping documents are merged in order (Helm 4).
    With ``first_document_only`` (or inside :func:`helm3_values_documents`) only
    the first document is read, as Helm 3 does.

    ``display_path`` names the file in error messages when ``path`` is a private
    snapshot copy of what the user selected (it changes no loaded data).
    """
    shown = path if display_path is None else display_path
    if first_document_only is None:
        first_document_only = _FIRST_DOCUMENT_ONLY.get()
    loader = None
    rounded_lines: list[int] = []
    rounded_token = _ROUNDED.set(rounded_lines)
    try:
        raw = read_local(path, MAX_INPUT_BYTES, missing_ok=missing_ok)
        if raw is None:
            return {}, {}, {}
        text = raw.decode("utf-8")
        loader = _ValuesLoader(text)

        merged: dict[str, Any] = {}
        merged_lines: dict[PathKey, int] = {}
        merged_cols: dict[PathKey, int] = {}

        while loader.check_node():
            node = loader.get_node()
            if first_document_only:
                # Helm 3: the first document decides, even when empty; later
                # documents are not parsed (so they cannot fail the load).
                if node is None:
                    break
            elif node is None:
                continue
            _validate_node_graph(node)
            doc = loader.construct_document(node)
            if doc is None:
                if first_document_only:
                    break
                continue
            if not isinstance(doc, dict):
                raise ValueTraceError(
                    f"Top-level YAML value must be a mapping: {shown}. Write 'key: value' lines, "
                    "not a list or a single value"
                )
            doc_lines, doc_cols = collect_location_info(node)
            # Reuse the resolver's user-layer merge, without chart coalescing.
            # A local import avoids core -> YAML loader import initialization cycles.
            from helm_valuetrace.core import _apply_mapping
            from helm_valuetrace.models import SourceType

            replaced = _replacement_paths(merged, doc)
            for locations in (merged_lines, merged_cols):
                for key in tuple(locations):
                    if any(key[:i] in replaced for i in range(1, len(key) + 1)):
                        del locations[key]
            writes = {}
            _apply_mapping(
                merged, doc, str(path), SourceType.VALUES_FILE, doc_lines, doc_cols, writes
            )
            for target, incoming in ((merged_lines, doc_lines), (merged_cols, doc_cols)):
                target.update(
                    (key, value)
                    for key, value in incoming.items()
                    if any(key[:i] in writes for i in range(1, len(key) + 1))
                )
            if first_document_only:
                break

        lines, cols = merged_lines, merged_cols
        loaded = merged if merged else None

    except InputLimitError:
        raise ValueTraceError(
            f"{shown}: YAML file exceeds 8 MiB size limit. Split it into several -f files"
        ) from None
    except FileNotFoundError:
        raise ValueTraceError(f"Values file not found: {shown}") from None
    except UnicodeError:
        raise ValueTraceError(f"Values file must be UTF-8: {shown}") from None
    except OSError as exc:
        raise ValueTraceError(f"Cannot read file {shown}: {exc.strerror}") from None
    except (yaml.YAMLError, RecursionError) as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise ValueTraceError(
            f"Cannot parse YAML from {shown}{location}. {_yaml_hint(exc)}"
        ) from None
    finally:
        _ROUNDED.reset(rounded_token)
        if loader is not None:
            loader.dispose()

    if loaded is None:
        loaded = {}
    collector = _ROUNDED_FILES.get()
    if collector is not None and rounded_lines:
        from helm_valuetrace.models import path_text

        by_line: dict[int, PathKey] = {}
        for key, line in lines.items():
            if line not in by_line or len(key) > len(by_line[line]):
                by_line[line] = key
        for line in sorted(set(rounded_lines)):
            key = by_line.get(line)
            collector.append((str(shown), line, path_text(key) if key else "(list item)"))
    return loaded, lines, cols
