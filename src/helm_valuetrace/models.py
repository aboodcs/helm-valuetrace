"""
Typed data models for Helm ValueTrace.

These are the central data structures that flow through the entire system —
from parsers through the coalescing engine, analysis layers, and output formatters.
All models use frozen dataclasses for immutability where appropriate.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class SourceType(str, Enum):
    """Identifies which mechanism introduced a value.

    Using str as base class guarantees that JSON serialization produces
    the plain string value (e.g., "set") rather than Python internals.
    """

    VALUES_FILE = "values-file"
    SET = "set"
    SET_STRING = "set-string"
    SET_FILE = "set-file"
    SET_JSON = "set-json"
    SET_LITERAL = "set-literal"
    DEFAULT = "default"
    DEPENDENCY = "dependency"
    GLOBAL = "global"


PathKey = tuple[str | int, ...]


def path_text(path: PathKey) -> str:
    """Convert an internal PathKey to a human-readable dotted string.

    List indexes are rendered with bracket notation to distinguish
    ``servers[0].port`` from ``servers.0.port``.

    Examples:
        ("image", "repository")    -> "image.repository"
        ("servers", 0, "port")     -> "servers[0].port"
        ("a.b",)                   -> "a.b"          (escaped dot key)
    """
    parts: list[str] = []
    for i, segment in enumerate(path):
        if isinstance(segment, int):
            parts.append(f"[{segment}]")
        else:
            if i > 0 and not isinstance(path[i - 1], int):  # noqa: SIM114
                parts.append(f".{segment}")
            elif i > 0:
                parts.append(f".{segment}")
            else:
                parts.append(segment)
    return "".join(parts)


def canonical_path_text(path: PathKey) -> str:
    """Render a PathKey using canonical Helm-style escaping (Line A; used by diff).

    Merge note: Line A made this the global ``path_text``. Here it is separate so
    trace/explain/TUI keep Line B's ``path_text`` output unchanged.

    This is the single human-facing representation of a path. It is
    compatible with ``_parse_key_path`` so structurally distinct paths cannot
    share a display value. For example, ``("service", "annotations")``
    renders as ``service.annotations``, while ``("service.annotations",)``
    renders as ``service\\.annotations``.
    """
    parts: list[str] = []
    for segment in path:
        if isinstance(segment, int):
            parts.append(f"[{segment}]")
        else:
            escaped = "".join("\\" + char if char in "\\.[]=," else char for char in segment)
            parts.append(("." if parts else "") + escaped)
    return "".join(parts)


def path_text_simple(path: PathKey) -> str:
    """Dot-only version of path_text; used for legacy compatibility."""
    return ".".join(str(s) for s in path)


@dataclass(frozen=True)
class Assignment:
    """A single recorded write to a value path.

    Preserved in insertion order so the full chain of assignments is
    available for provenance visualization.

    Attributes:
        source:       Human-readable source label (e.g. "values.yaml" or "--set[1]").
        source_type:  Machine-readable SourceType enum value.
        line:         1-indexed YAML line number; None for CLI flags.
        column:       1-indexed YAML column number; None when unavailable.
        value:        The value at the time of this assignment.
    """

    source: str
    source_type: SourceType
    line: int | None
    column: int | None
    value: Any

    @property
    def location(self) -> str:
        """``source:line`` if line is known, otherwise just ``source``."""
        if self.line is None:
            return self.source
        return f"{self.source}:{self.line}"

    def to_dict(self) -> dict[str, Any]:
        """Stable dict representation suitable for JSON/YAML serialization."""
        return {
            "source": self.source,
            "source_type": self.source_type.value,
            "line": self.line,
            "column": self.column,
            "value": self.value,
        }


@dataclass(frozen=True)
class UnknownValue:
    """A key supplied in overrides or --set that is not in the chart schema."""

    key: str
    source: str
    suggestion: str | None = None
    # Structured path behind ``key``. Display keys do not escape literal dots, so
    # code that walks the schema must use this, not re-parse ``key``. Internal:
    # not part of equality, repr or any report.
    path: PathKey | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class MissingValue:
    """A key present in the reference structure but absent from the result."""

    key: str
    reference: str


@dataclass(frozen=True)
class SchemaError:
    """A JSON Schema validation failure.

    Distinct from UnknownValue — a schema error means the key exists in
    the schema but its value fails a type/enum/pattern/range constraint.
    """

    key: str
    message: str
    schema_path: str


@dataclass
class TraceResult:
    """The complete analysis output from trace_values().

    All public fields are collections that may be empty but are never None.
    """

    values: dict[str, Any]

    history: dict[PathKey, list[Assignment]]

    unknown: list[UnknownValue] = field(default_factory=list)

    missing: list[MissingValue] = field(default_factory=list)

    schema_errors: list[SchemaError] = field(default_factory=list)

    used_by_templates: dict[str, list[str]] = field(default_factory=dict)

    # Subcharts left enabled once tags and conditions were applied.
    subcharts: list[SubchartInfo] = field(default_factory=list)


@dataclass(frozen=True)
class DeniedSource:
    """A source rejected by a file glob or CLI override policy."""

    source: str
    pattern: str


@dataclass
class SubchartInfo:
    """Discovered subchart metadata and loaded values."""

    name: str
    alias: str
    path_prefix: PathKey
    chart_dir: Any
    values: dict[str, Any]
    lines: dict[PathKey, int]
    cols: dict[PathKey, int]
    source_label: str
    condition: str = ""
    version: str = ""
    # Every dependency entry of the parent chart, also those that matched no chart.
    # None means the parent lists no dependencies at all; Helm then skips selection.
    parent_declarations: list[dict[str, Any]] | None = None
    # (path in this chart, path in the parent) per import-values item, and the
    # position of its entry: of two overlapping imports, the first declared wins.
    imports: tuple[tuple[str, PathKey], ...] = ()
    index: int = 0


class DiffChange(str, Enum):
    """Independent value and provenance dimensions of a resolved comparison."""

    ADDED = "ADDED"
    REMOVED = "REMOVED"
    MODIFIED = "MODIFIED"
    TYPE_CHANGED = "TYPE_CHANGED"
    WINNING_SOURCE_CHANGED = "WINNING_SOURCE_CHANGED"
    CONTRIBUTING_SOURCES_CHANGED = "CONTRIBUTING_SOURCES_CHANGED"


class ValueType(str, Enum):
    """JSON value types, with absence distinct from an explicit null."""

    ABSENT = "absent"
    NULL = "null"
    BOOLEAN = "boolean"
    INTEGER = "integer"
    NUMBER = "number"
    STRING = "string"
    OBJECT = "object"
    ARRAY = "array"


@dataclass(frozen=True)
class DiffSource:
    """Value-free source evidence; identity is source type plus the original label."""

    source: str
    source_type: SourceType
    line: int | None
    column: int | None
    redacted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "source_type": self.source_type.value,
            "line": self.line,
            "column": self.column,
            "redacted": self.redacted,
        }


@dataclass(frozen=True)
class DiffValue:
    """A detached, redacted view of one side; never retains an Assignment or TraceResult."""

    present: bool
    value: Any
    value_type: ValueType
    winning_source: DiffSource | None
    contributing_sources: tuple[DiffSource, ...]
    sensitive: bool
    provenance_complete: bool
    composite: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "present": self.present,
            "value": copy.deepcopy(self.value),
            "value_type": self.value_type.value,
            "winning_source": self.winning_source.to_dict() if self.winning_source else None,
            "contributing_sources": [s.to_dict() for s in self.contributing_sources],
            "composite": self.composite,
            "sensitive": self.sensitive,
            "provenance_complete": self.provenance_complete,
        }


@dataclass(frozen=True)
class DiffEntry:
    """One comparison boundary; path strings may be scrubbed when they contain known secrets."""

    path: PathKey
    changes: tuple[DiffChange, ...]
    before: DiffValue
    after: DiffValue
    path_redacted: bool = False

    @property
    def key(self) -> str:
        return canonical_path_text(self.path)

    @property
    def sensitive(self) -> bool:
        return self.before.sensitive or self.after.sensitive

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "path": list(self.path),
            "path_redacted": self.path_redacted,
            "changes": [change.value for change in self.changes],
            "before": self.before.to_dict(),
            "after": self.after.to_dict(),
            "sensitive": self.sensitive,
        }


@dataclass(frozen=True)
class DiffResult:
    """Safe reusable comparison data, independent of report transports and integrations."""

    entries: tuple[DiffEntry, ...]
    before_value_count: int
    after_value_count: int
    before_provenance_complete: bool
    after_provenance_complete: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "changes": [entry.to_dict() for entry in self.entries],
            "summary": {
                "changed_paths": len(self.entries),
                "categories": {
                    category.value: sum(category in entry.changes for entry in self.entries)
                    for category in DiffChange
                },
            },
            "metadata": {
                "comparison_version": 1,
                "arrays": "atomic",
                "source_identity": ["source_type", "source"],
                "source_locations_affect_identity": False,
                "contributor_order_affects_identity": False,
                "before_value_count": self.before_value_count,
                "after_value_count": self.after_value_count,
                "before_provenance_complete": self.before_provenance_complete,
                "after_provenance_complete": self.after_provenance_complete,
            },
        }
