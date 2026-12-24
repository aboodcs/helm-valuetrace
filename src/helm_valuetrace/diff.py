"""Offline comparison of independently resolved values and their surviving sources.

Only already-redacted snapshots leave this module. Original values and source
identities are compared locally; resolver inputs, assignments, and run-local
event identifiers are never retained in the returned result.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Iterable
from functools import lru_cache
from typing import Any

from .analysis.secrets import (
    DEFAULT_SENSITIVE_PATTERNS,
    REDACTED,
    looks_like_secret,
    redact_value,
    with_context,
)
from .core import MISSING, ProvenanceHistory, final_assignment, flatten_values
from .exceptions import ValueTraceError
from .models import (
    Assignment,
    DiffChange,
    DiffEntry,
    DiffResult,
    DiffSource,
    DiffValue,
    PathKey,
    SourceType,
    TraceResult,
    ValueType,
    canonical_path_text,
)
from .parsers.set_parser import _parse_key_path
from .parsers.yaml_loader import MAX_DEPTH, MAX_NODES


def _value_type(value: Any) -> ValueType:
    if value is MISSING:
        return ValueType.ABSENT
    types = {
        type(None): ValueType.NULL,
        bool: ValueType.BOOLEAN,
        int: ValueType.INTEGER,
        float: ValueType.NUMBER,
        str: ValueType.STRING,
        dict: ValueType.OBJECT,
        list: ValueType.ARRAY,
    }
    kind = types.get(type(value))
    if kind is None or (kind is ValueType.NUMBER and not math.isfinite(value)):
        raise ValueTraceError("Diff requires finite JSON-compatible resolved values")
    return kind


def _validate_values(value: Any) -> None:
    if type(value) is not dict:
        raise ValueTraceError("Diff requires resolved mapping roots")
    pending = [(value, 0, frozenset())]
    nodes = 0
    while pending:
        current, depth, ancestors = pending.pop()
        nodes += 1
        if depth > MAX_DEPTH or nodes > MAX_NODES:
            raise ValueTraceError("Resolved diff values exceed supported limits")
        kind = _value_type(current)
        if kind not in (ValueType.OBJECT, ValueType.ARRAY):
            continue
        if id(current) in ancestors:
            raise ValueTraceError("Cyclic resolved values are unsupported in diff")
        if kind is ValueType.OBJECT and any(type(key) is not str for key in current):
            raise ValueTraceError("Diff requires string mapping keys")
        children = current.values() if kind is ValueType.OBJECT else current
        parents = ancestors | {id(current)}
        pending.extend((child, depth + 1, parents) for child in children)


def _equal_values(before: Any, after: Any) -> bool:
    """Compare JSON trees with type identity at every depth, including atomic arrays."""
    kind = _value_type(before)
    if kind is not _value_type(after):
        return False
    if kind is ValueType.OBJECT:
        return before.keys() == after.keys() and all(
            _equal_values(value, after[key]) for key, value in before.items()
        )
    if kind is ValueType.ARRAY:
        return len(before) == len(after) and all(
            _equal_values(left, right) for left, right in zip(before, after, strict=True)
        )
    return before == after


def _is_sensitive(path: PathKey, patterns: list[str], cache: dict[PathKey, bool]) -> bool:
    # Assignment histories revisit the same paths for every layer. Keep this
    # cache local to a comparison; neither policy nor secrets survive the call.
    if path not in cache:
        cache[path] = redact_value(None, path, patterns) == REDACTED
    return cache[path]


def _protected_strings(
    value: Any, patterns: list[str], cache: dict[PathKey, bool], path: PathKey = ()
) -> set[str]:
    protected: set[str] = set()
    sensitive = _is_sensitive(path, patterns, cache)
    if isinstance(value, dict):
        # Keys inside a wholly sensitive object are data too, e.g. tokens used as keys.
        if sensitive and redact_value(value, path, patterns) == REDACTED:
            protected.update(key for key in value if key)
        for key, child in value.items():
            protected.update(_protected_strings(child, patterns, cache, (*path, key)))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            protected.update(_protected_strings(child, patterns, cache, (*path, index)))
    elif (sensitive and not isinstance(value, bool)) or looks_like_secret(value):
        if isinstance(value, str):
            if value:
                protected.add(value)
        else:
            # Source labels are strings even when a sensitive scalar is numeric/null/bool.
            protected.add(str(value))
            if value is None:
                protected.add("null")
            elif isinstance(value, bool):
                protected.add(str(value).lower())
    return protected


def _contains_sensitive(
    value: Any, path: PathKey, patterns: list[str], cache: dict[PathKey, bool]
) -> bool:
    if _is_sensitive(path, patterns, cache):
        return True
    if isinstance(value, dict):
        return any(
            _contains_sensitive(child, (*path, key), patterns, cache)
            for key, child in value.items()
        )
    if isinstance(value, list):
        return any(
            _contains_sensitive(child, (*path, index), patterns, cache)
            for index, child in enumerate(value)
        )
    return False


def _secret_scrubber(protected: set[str]):
    """Mask literal occurrences without compiling secret-bearing regular expressions.

    Large secrets must not expand into a regex parse tree or enter Python's
    global regex cache. Overlapping matches are masked together. Excessive
    match counts conservatively mask the whole string, bounding intermediate
    memory and report expansion. The small text cache dies with this call.
    """
    needles = sorted(protected, key=lambda value: (len(value), value))
    lengths = [len(value) for value in needles]

    @lru_cache(maxsize=512)
    def scrub(text: str) -> str:
        if not needles or text == REDACTED:
            return text
        if text in protected:
            return REDACTED
        matches: list[tuple[int, int]] = []
        for needle in needles[: bisect_right(lengths, len(text))]:
            start = text.find(needle)
            while start >= 0:
                matches.append((start, start + len(needle)))
                if len(matches) >= 4096:
                    return REDACTED
                # Include overlaps (e.g. 'aba' in 'ababa') to avoid exposing
                # any part of a second sensitive occurrence.
                start = text.find(needle, start + 1)
        if not matches:
            return text
        spans: list[tuple[int, int]] = []
        for start, end in sorted(matches):
            if spans and start <= spans[-1][1]:
                spans[-1] = (spans[-1][0], max(end, spans[-1][1]))
            else:
                spans.append((start, end))
        parts: list[str] = []
        cursor = 0
        for start, end in spans:
            parts.extend((text[cursor:start], REDACTED))
            cursor = end
        parts.append(text[cursor:])
        return "".join(parts)

    return scrub


def _identity(source: Assignment | None) -> tuple[SourceType, str] | None:
    return (source.source_type, source.source) if source else None


def _provenance(
    trace: TraceResult, path: PathKey, present: bool
) -> tuple[Assignment | None, list[Assignment], bool]:
    if not present:
        return None, [], isinstance(trace.history, ProvenanceHistory)
    winner = final_assignment(path, trace.history)
    complete = isinstance(trace.history, ProvenanceHistory)
    contributors = (
        trace.history.contributors.get(path, []) if complete else [winner] if winner else []
    )
    return winner, contributors, complete


_VALUE_CHANGES = frozenset(
    (DiffChange.ADDED, DiffChange.REMOVED, DiffChange.MODIFIED, DiffChange.TYPE_CHANGED)
)


def compare_traces(
    before: TraceResult,
    after: TraceResult,
    *,
    redact_patterns: Iterable[str] = (),
    redact_paths: Iterable[str | PathKey] = (),
    selected_paths: Iterable[PathKey] = (),
    redact_literals: Iterable[str] = (),
    include_source_changes: bool = True,
) -> DiffResult:
    """Compare raw effective values; return only detached, redacted comparison data.

    Maps recurse, arrays stay atomic, and a map/scalar/array type transition
    produces one entry at the replaced parent. Source labels are compared
    exactly along with SourceType; locations and event IDs are not identities.
    Extra redaction rules extend automatic protection and cannot disable it.
    Optional typed selectors match descendants and atomic/replaced ancestors
    before path scrubbing; protection still examines both complete input trees.
    With ``include_source_changes=False`` a path whose value and type are equal on
    both sides is not reported even if its sources differ (the diff command's default).
    """
    if not isinstance(before, TraceResult) or not isinstance(after, TraceResult):
        raise ValueTraceError("Diff requires two resolved TraceResult instances")
    for trace in (before, after):
        _validate_values(trace.values)
        if not isinstance(trace.history, dict):
            raise ValueTraceError("Diff requires resolved provenance mappings")

    if isinstance(redact_patterns, (str, bytes)) or isinstance(redact_paths, (str, bytes)):
        raise ValueTraceError("Diff redaction rules must be collections, not strings")
    patterns = list(DEFAULT_SENSITIVE_PATTERNS)
    for pattern in redact_patterns:
        if not isinstance(pattern, str):
            raise ValueTraceError("Diff redaction patterns must be strings")
        patterns.append(pattern)
    for selector in redact_paths:
        try:
            path = (
                _parse_key_path(selector)
                if isinstance(selector, str)
                else selector
                if isinstance(selector, tuple)
                and selector
                and all(type(segment) in (str, int) for segment in selector)
                else None
            )
            if path is None:
                raise ValueTraceError("Invalid diff redaction path")
            if _parse_key_path(canonical_path_text(path)) != path:
                raise ValueTraceError("Invalid diff redaction path")
            patterns.append("path:" + canonical_path_text(path))
        except ValueTraceError:
            raise ValueTraceError("Invalid diff redaction path") from None

    selectors = tuple(selected_paths)
    for path in selectors:
        if (
            not isinstance(path, tuple)
            or not path
            or any(type(segment) not in (str, int) for segment in path)
        ):
            raise ValueTraceError("Diff selectors must be nonempty typed paths")

    # An env-style entry's ``value`` is secret when its ``name`` is, on either side.
    patterns = with_context(with_context(patterns, before), after)
    sensitivity_cache: dict[PathKey, bool] = {}
    protected = _protected_strings(before.values, patterns, sensitivity_cache) | _protected_strings(
        after.values, patterns, sensitivity_cache
    )
    if isinstance(redact_literals, (str, bytes)):
        raise ValueTraceError("Diff redaction literals must be a collection")
    for literal in redact_literals:
        if not isinstance(literal, str):
            raise ValueTraceError("Diff redaction literals must be strings")
        if literal:
            protected.add(literal)
    # Overwritten secrets can still occur in a surviving file label for another
    # value. History extends transient scrubbing only, never comparison dimensions.
    for trace in (before, after):
        for path, assignments in trace.history.items():
            for assignment in assignments:
                protected.update(
                    _protected_strings(assignment.value, patterns, sensitivity_cache, path)
                )
    scrub = _secret_scrubber(protected)

    def safe_source(assignment: Assignment) -> DiffSource:
        label = scrub(assignment.source)
        return DiffSource(
            label,
            assignment.source_type,
            assignment.line,
            assignment.column,
            redacted=label != assignment.source,
        )

    def safe_tree(value: Any) -> Any:
        if isinstance(value, str):
            return value if value == REDACTED else scrub(value)
        if isinstance(value, dict):
            original_keys = sorted(value)
            keys = [scrub(key) for key in original_keys]
            if len(set(keys)) != len(keys):
                return REDACTED
            return {
                key: safe_tree(value[original])
                for key, original in zip(keys, original_keys, strict=True)
            }
        if isinstance(value, list):
            return [safe_tree(child) for child in value]
        # A known secret may be copied into a nonsensitive field as a JSON
        # number, boolean, or null. Preserve its original type metadata while
        # hiding the displayed scalar, just as for copied string secrets.
        return REDACTED if str(value) in protected else value

    def snapshot(trace: TraceResult, value: Any, path: PathKey) -> DiffValue:
        present = value is not MISSING
        winner, contributors, complete = _provenance(trace, path, present)
        locations = {(a.source_type.value, a.source, a.line, a.column): a for a in contributors}
        ordered = sorted(locations, key=lambda k: (k[0], k[1], k[2] or 0, k[3] or 0))
        safe_value = safe_tree(redact_value(value, path, patterns)) if present else None
        return DiffValue(
            present=present,
            value=safe_value,
            value_type=_value_type(value),
            winning_source=safe_source(winner) if winner else None,
            contributing_sources=tuple(safe_source(locations[key]) for key in ordered),
            sensitive=present
            and (
                _contains_sensitive(value, path, patterns, sensitivity_cache)
                or not _equal_values(value, safe_value)
            ),
            provenance_complete=complete,
            composite=len({_identity(a) for a in contributors}) > 1,
        )

    entries: list[tuple[PathKey, DiffEntry]] = []

    def compare(path: PathKey, left: Any, right: Any) -> None:
        if selectors and not any(
            path[: len(selector)] == selector or selector[: len(path)] == path
            for selector in selectors
        ):
            return
        changes: list[DiffChange] = []
        if left is MISSING:
            changes.append(DiffChange.ADDED)
        elif right is MISSING:
            changes.append(DiffChange.REMOVED)
        else:
            if not _equal_values(left, right):
                changes.append(DiffChange.MODIFIED)
            if _value_type(left) is not _value_type(right):
                changes.append(DiffChange.TYPE_CHANGED)
            old_winner, old_sources, old_complete = _provenance(before, path, True)
            new_winner, new_sources, new_complete = _provenance(after, path, True)
            if old_winner and new_winner and _identity(old_winner) != _identity(new_winner):
                changes.append(DiffChange.WINNING_SOURCE_CHANGED)
            if (
                old_complete
                and new_complete
                and {_identity(a) for a in old_sources} != {_identity(a) for a in new_sources}
            ):
                changes.append(DiffChange.CONTRIBUTING_SOURCES_CHANGED)
        if not changes:
            return
        if not include_source_changes and not set(changes) & _VALUE_CHANGES:
            return  # only the sources differ; the value is the same
        left_view = snapshot(before, left, path)
        right_view = snapshot(after, right, path)
        safe_path = tuple(scrub(p) if isinstance(p, str) else p for p in path)
        entries.append(
            (path, DiffEntry(safe_path, tuple(changes), left_view, right_view, safe_path != path))
        )

    def walk(left: Any, right: Any, path: PathKey = ()) -> None:
        if isinstance(left, dict) and isinstance(right, dict):
            keys = left.keys() | right.keys()
            if not keys and path:
                compare(path, left, right)
            for key in sorted(keys):
                walk(left.get(key, MISSING), right.get(key, MISSING), (*path, key))
        elif left is MISSING and isinstance(right, dict) and right:
            for child, value in flatten_values(right, path).items():
                compare(child, MISSING, value)
        elif right is MISSING and isinstance(left, dict) and left:
            for child, value in flatten_values(left, path).items():
                compare(child, value, MISSING)
        elif path:
            compare(path, left, right)

    walk(before.values, after.values)
    # Sort before metadata scrubbing so redacted labels cannot change traversal order.
    return DiffResult(
        tuple(
            entry for _path, entry in sorted(entries, key=lambda pair: canonical_path_text(pair[0]))
        ),
        len(flatten_values(before.values)),
        len(flatten_values(after.values)),
        isinstance(before.history, ProvenanceHistory),
        isinstance(after.history, ProvenanceHistory),
    )
