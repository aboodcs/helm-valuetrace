"""Display a values file with sensitive values masked, and map lines to key paths.

The file is composed with PyYAML only to learn node positions for display; values
come from the engine. Masking keeps line numbers stable so the engine's recorded
``file:line`` locations stay valid.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from .analysis import REDACTED_TEXT, FileStamp
from .engine_api import (
    PathKey,
    hides_next_item,
    is_secret_entry,
    looks_like_secret,
    terminal_safe,
)

MAX_BYTES = 8 * 1024 * 1024
MAX_LINES = 20000
_BREAKS = re.compile(r"\r\n|[\n\r\x85\u2028\u2029]")


@dataclass
class SourceView:
    lines: list[str] = field(default_factory=list)
    line_paths: dict[int, PathKey] = field(default_factory=dict)  # 0-based line -> path
    masked_lines: set[int] = field(default_factory=set)
    stale: bool = False
    truncated: bool = False
    error: str | None = None

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def line_for_path(self, path: PathKey) -> int | None:
        for line, p in self.line_paths.items():
            if p == path:
                return line
        return None


class _Masker:
    def __init__(
        self, lines: list[str], is_sensitive: Callable[[PathKey], bool], enabled: bool = True
    ) -> None:
        self.lines = lines
        self.is_sensitive = is_sensitive
        # With masking on, the text alone can also show a secret: an env entry's
        # ``value`` next to a secret ``name``, or a URL with a password.
        self.enabled = enabled
        self.line_paths: dict[int, PathKey] = {}
        self.masked: set[int] = set()
        self.seen: set[int] = set()

    def note(self, line: int, path: PathKey) -> None:
        current = self.line_paths.get(line)
        if current is None or len(path) > len(current):
            self.line_paths[line] = path

    def _mask_span(self, key: ScalarNode, value: Node, flow: bool, alias: bool) -> None:
        start, end = value.start_mark, value.end_mark
        first, last = start.line, end.line
        if end.column == 0 and last > first:
            last -= 1
        for line in range(first, min(last, len(self.lines) - 1) + 1):
            text = self.lines[line]
            if line == first:
                col = start.column
                if alias or (line == key.start_mark.line and not flow):
                    col = min(col, len(text))
                head = text[:col]
                tail = text[end.column :] if (flow and line == last) else ""
                self.lines[line] = head + REDACTED_TEXT + tail
            else:
                indent = text[: len(text) - len(text.lstrip())]
                tail = text[end.column :] if (flow and line == last) else ""
                self.lines[line] = indent + REDACTED_TEXT + tail
            self.masked.add(line)
        if alias:
            key_line = key.start_mark.line
            text = self.lines[key_line]
            colon = text.find(":", key.end_mark.column)
            if colon != -1:
                self.lines[key_line] = text[: colon + 1] + " " + REDACTED_TEXT
                self.masked.add(key_line)

    def _mask_item(self, item: ScalarNode, flow: bool) -> None:
        """Mask a list item that is itself a secret (``- postgres://u:p@db``)."""
        start, end = item.start_mark, item.end_mark
        last = end.line - 1 if end.column == 0 and end.line > start.line else end.line
        for line in range(start.line, min(last, len(self.lines) - 1) + 1):
            text = self.lines[line]
            col = start.column if line == start.line else len(text) - len(text.lstrip())
            tail = text[end.column :] if (flow and line == last) else ""
            self.lines[line] = text[:col] + REDACTED_TEXT + tail
            self.masked.add(line)

    def walk(self, node: Node, path: PathKey, masked: bool = False) -> None:
        """Walk the node tree. ``masked`` is True inside an already-masked subtree so
        that only the outermost sensitive node is rewritten (offsets stay valid)."""
        if isinstance(node, MappingNode):
            flow = bool(node.flow_style)
            env_secret = self.enabled and is_secret_entry(
                (k.value, v.value)
                for k, v in node.value
                if isinstance(k, ScalarNode) and isinstance(v, ScalarNode)
            )
            for key, value in node.value:
                if not isinstance(key, ScalarNode):
                    continue
                key_path = (*path, str(key.value))
                self.note(key.start_mark.line, key_path)
                alias = id(value) in self.seen
                child_masked = masked
                by_text = (
                    self.enabled
                    and isinstance(value, ScalarNode)
                    and ((env_secret and key.value == "value") or looks_like_secret(value.value))
                )
                if not masked and (by_text or self.is_sensitive(key_path)):
                    self._mask_span(key, value, flow, alias)
                    child_masked = True
                if alias:
                    continue
                self.seen.add(id(value))
                self.walk(value, key_path, child_masked)
        elif isinstance(node, SequenceNode):
            for index, item in enumerate(node.value):
                item_path = (*path, index)
                self.note(item.start_mark.line, item_path)
                if id(item) in self.seen:
                    continue
                if (
                    not masked
                    and self.enabled
                    and isinstance(item, ScalarNode)
                    and (
                        looks_like_secret(item.value)
                        or self.is_sensitive(item_path)
                        or (index and self._after_secret_option(node.value[index - 1], item))
                    )
                ):
                    self._mask_item(item, bool(node.flow_style))
                self.seen.add(id(item))
                self.walk(item, item_path, masked)

    @staticmethod
    def _after_secret_option(before: Node, item: ScalarNode) -> bool:
        return isinstance(before, ScalarNode) and hides_next_item(before.value, item.value)

    def mask_comments(self) -> None:
        """A commented-out secret (``# password: x``) is still a secret."""
        for number, line in enumerate(self.lines):
            start = 0 if line.lstrip().startswith("#") else line.find(" #")
            if start >= 0 and looks_like_secret(line[start:]):
                hash_at = line.index("#", start)
                self.lines[number] = line[: hash_at + 1] + " " + REDACTED_TEXT
                self.masked.add(number)


def stale_check(file: Path, stamp: FileStamp | None) -> bool:
    if stamp is None:
        return False
    try:
        st = file.stat()
    except OSError:
        return True
    return (st.st_mtime_ns, st.st_size) != (stamp.mtime_ns, stamp.size)


def load_source(
    file: Path,
    is_sensitive: Callable[[PathKey], bool] | None,
    stamp: FileStamp | None = None,
) -> SourceView:
    """Read ``file`` for display. ``is_sensitive=None`` disables masking."""
    view = SourceView(stale=stale_check(file, stamp))
    try:
        with file.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
    except OSError as exc:
        view.error = f"Cannot read file: {exc.strerror}"
        return view
    if len(raw) > MAX_BYTES:
        view.error = "File exceeds the 8 MiB size limit"
        return view
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        view.error = "File is not valid UTF-8"
        return view
    lines = _BREAKS.split(text)
    if len(lines) > MAX_LINES:
        lines = lines[:MAX_LINES]
        view.truncated = True

    masker = _Masker(lines, is_sensitive or (lambda _p: False), is_sensitive is not None)
    try:
        for document in yaml.compose_all(text, Loader=yaml.SafeLoader):
            if document is not None:
                masker.seen.add(id(document))
                masker.walk(document, ())
        if masker.enabled:
            masker.mask_comments()
    except (yaml.YAMLError, RecursionError):
        if is_sensitive is not None:
            # Cannot locate secrets reliably in unparsable text: refuse to show it.
            view.error = "File could not be parsed, so it is not displayed while redaction is on"
            return view
    view.lines = [terminal_safe(line) for line in masker.lines]
    view.line_paths = masker.line_paths
    view.masked_lines = masker.masked
    return view
