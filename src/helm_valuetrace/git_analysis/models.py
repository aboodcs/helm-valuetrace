"""Typed local Git inputs and safe preparation failures."""

from __future__ import annotations

import math
import re
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from helm_valuetrace.snapshot_analysis import AnalysisLimits, AnalysisOutcome, SetterInputs
from helm_valuetrace.snapshot_analysis.filesystem import relative_parts


@dataclass(frozen=True)
class GitSnapshotConfig:
    revision: str = field(repr=False)
    chart: str = field(repr=False)
    values: tuple[str, ...] = field(default=(), repr=False)
    setters: SetterInputs = field(default_factory=SetterInputs, repr=False)
    helm_major_version: int | None = None
    reference_values: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class GitComparisonConfig:
    repository: Path = field(repr=False)
    base: GitSnapshotConfig = field(repr=False)
    head: GitSnapshotConfig = field(repr=False)
    object_format: str = "sha1"


@dataclass(frozen=True)
class GitPreparationLimits:
    max_objects: int = 4096
    max_tree_entries: int = 20_000
    max_tree_bytes: int = 2 * 1024**2
    max_commit_bytes: int = 64 * 1024
    max_reference_bytes: int = 2 * 1024**2
    max_object_store_entries: int = 20_000
    max_object_store_bytes: int = 256 * 1024**2
    max_temporary_bytes: int = 64 * 1024**2
    preparation_seconds: float = 20.0

    def validate(self):
        for name, value in vars(self).items():
            if name != "preparation_seconds" and (type(value) is not int or not 0 < value < 2**63):
                raise ValueError("Invalid Git resource configuration")
        if (
            type(self.preparation_seconds) not in (int, float)
            or not math.isfinite(self.preparation_seconds)
            or not 0 < self.preparation_seconds <= 300
        ):
            raise ValueError("Invalid Git resource configuration")


class GitAnalysisError(Exception):
    """Fixed code/outcome only: exception messages contain no Git stderr or input."""

    def __init__(self, code: str, outcome: AnalysisOutcome = AnalysisOutcome.INVALID_INPUT):
        super().__init__(code)
        self.code = code
        self.outcome = outcome


def limit(code):
    raise GitAnalysisError(code, AnalysisOutcome.RESOURCE_LIMIT)


def oid_valid(value, object_format):
    return (
        type(value) is str
        and re.fullmatch(r"[0-9a-f]{40}" if object_format == "sha1" else r"[0-9a-f]{64}", value)
        is not None
    )


def revision_valid(value, object_format):
    if oid_valid(value, object_format):
        return True
    if type(value) is not str or len(value) > 1024 or not value.startswith("refs/heads/"):
        return False
    if not re.fullmatch(r"refs/heads/[A-Za-z0-9][A-Za-z0-9._/-]*", value):
        return False
    return all(
        part and not part.startswith(".") and not part.endswith((".", ".lock")) and ".." not in part
        for part in value.split("/")
    )


def component_valid(value):
    return (
        bool(value)
        and value not in (".", "..")
        and value.casefold() != ".git"
        and not any(
            char in "/\\" or unicodedata.category(char) in ("Cc", "Cf", "Cs", "Zl", "Zp")
            for char in value
        )
    )


def git_path(value, *, root=False):
    parts = relative_parts(value, allow_root=root)
    if not all(component_valid(part) for part in parts):
        raise GitAnalysisError("INVALID_GIT_PATH")
    return parts


@dataclass
class GitBudget:
    analysis: AnalysisLimits
    preparation: GitPreparationLimits
    objects: int = 0
    entries: int = 0
    store_entries: int = 0
    store_bytes: int = 0
    files: int = 0
    bytes: int = 0
    deadline: float | None = None

    def tick(self):
        if self.deadline is not None and time.monotonic() >= self.deadline:
            limit("GIT_PREPARATION_TIME_LIMIT")

    @property
    def temporary_payload_bound(self):
        # Reserve all possible analyzer payloads and private control files up front.
        return self.bytes + self.analysis.max_total_input_bytes + 64 * 1024

    def temporary(self):
        if self.temporary_payload_bound > self.preparation.max_temporary_bytes:
            limit("GIT_TEMPORARY_BYTES_LIMIT")

    def object(self):
        self.tick()
        if self.objects >= self.preparation.max_objects:
            limit("GIT_OBJECTS_LIMIT")
        self.objects += 1

    def entry(self):
        self.tick()
        if self.entries >= self.preparation.max_tree_entries:
            limit("GIT_TREE_ENTRIES_LIMIT")
        self.entries += 1

    def store_entry(self, size=0):
        self.tick()
        if self.store_entries >= self.preparation.max_object_store_entries:
            limit("GIT_OBJECT_STORE_ENTRIES_LIMIT")
        self.store_entries += 1
        self.store_bytes += size
        if self.store_bytes > self.preparation.max_object_store_bytes:
            limit("GIT_OBJECT_STORE_BYTES_LIMIT")

    def depth(self, depth):
        self.tick()
        if depth > self.analysis.max_nesting_depth:
            limit("GIT_TRAVERSAL_DEPTH_LIMIT")

    def file(self, size):
        self.tick()
        if size > self.analysis.max_file_bytes:
            limit("GIT_BLOB_BYTES_LIMIT")
        if self.files >= self.analysis.max_input_files:
            limit("GIT_SELECTED_FILES_LIMIT")
        if self.bytes + size > self.analysis.max_total_input_bytes:
            limit("GIT_EXTRACTED_BYTES_LIMIT")
        self.files += 1
        self.bytes += size
        self.temporary()
