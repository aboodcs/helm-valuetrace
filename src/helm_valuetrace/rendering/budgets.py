"""Shared bounded accounting for retained immutable experiment evidence."""

from dataclasses import fields, is_dataclass


class EvidenceBudget:
    def __init__(self, maximum, failure):
        self.failure = failure
        self.maximum = maximum
        self.bytes = 0
        self.nodes = 0

    def charge(self, value, depth=0):
        self.nodes += 1
        if self.nodes > 500000 or depth > 128:
            raise self.failure()
        if isinstance(value, bytes):
            self.bytes += len(value)
        elif isinstance(value, str):
            self.bytes += len(value.encode("utf-8"))
        elif isinstance(value, tuple):
            for child in value:
                self.charge(child, depth + 1)
        elif is_dataclass(value):
            for field in fields(value):
                self.charge(getattr(value, field.name), depth + 1)
        if self.bytes > self.maximum:
            raise self.failure()
