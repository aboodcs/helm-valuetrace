"""Opt-in processing guards. Trusted CLI calls have no active analysis budget."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from .exceptions import ChartError, ValueTraceError


class AnalysisLimitError(ValueTraceError):
    """Contains a fixed diagnostic code, never input data."""


@dataclass
class ProcessingBudget:
    max_files: int
    max_bytes: int
    max_file_bytes: int
    max_keys: int
    max_events: int
    max_depth: int
    files: int = 0
    bytes: int = 0
    keys: int = 0
    events: int = 0
    directory_entries: int = 0
    exceeded: str | None = None

    def fail(self, code: str) -> None:
        self.exceeded = code
        raise AnalysisLimitError(code)

    def file(self, size: int) -> None:
        if size > self.max_file_bytes:
            self.fail("FILE_BYTES_LIMIT")
        if self.files >= self.max_files:
            self.fail("INPUT_FILES_LIMIT")
        self.add_bytes(size)
        self.files += 1

    def add_bytes(self, size: int) -> None:
        if self.bytes + size > self.max_bytes:
            self.fail("TOTAL_INPUT_BYTES_LIMIT")
        self.bytes += size

    def entry(self) -> None:
        if self.directory_entries >= 4 * self.max_files:
            self.fail("INPUT_ENTRIES_LIMIT")
        self.directory_entries += 1

    def depth(self, depth: int) -> None:
        if depth > self.max_depth:
            self.fail("NESTING_DEPTH_LIMIT")

    def assignment(self, path: tuple) -> None:
        self.depth(len(path))
        if self.events >= self.max_events:
            self.fail("ASSIGNMENT_EVENTS_LIMIT")
        self.events += 1

    def resolved(self, values: Any) -> int:
        count = 0
        nodes = 0
        pending = [(values, 0, True)]
        while pending:
            value, depth, count_leaf = pending.pop()
            nodes += 1
            if nodes > 100_000:
                self.fail("RESOLVED_NODES_LIMIT")
            self.depth(depth)
            if isinstance(value, dict) and value:
                pending.extend((child, depth + 1, count_leaf) for child in value.values())
            else:
                if depth and count_leaf:
                    if self.keys >= self.max_keys:
                        self.fail("RESOLVED_KEYS_LIMIT")
                    self.keys += 1
                    count += 1
                if isinstance(value, list):
                    pending.extend((child, depth + 1, False) for child in value)
        return count


_ACTIVE: ContextVar[ProcessingBudget | None] = ContextVar("snapshot_analysis_budget", default=None)


@contextmanager
def budget_scope(budget: ProcessingBudget):
    token = _ACTIVE.set(budget)
    try:
        yield budget
    finally:
        _ACTIVE.reset(token)


def check_depth(depth: int, nodes: int = 0) -> None:
    budget = _ACTIVE.get()
    if budget is not None:
        budget.depth(depth)
        if nodes > 100_000:
            budget.fail("INPUT_NODES_LIMIT")


def record_assignment(path: tuple) -> None:
    budget = _ACTIVE.get()
    if budget is not None:
        budget.assignment(path)


def archive_entry(size: int, regular: bool, name: str) -> None:
    budget = _ACTIVE.get()
    if budget is not None:
        parts = PurePosixPath(name).parts
        if ".." in parts:
            raise ChartError("Unsupported archive path")
        budget.depth(len(parts))
        budget.entry()
        if regular:
            budget.file(size)
