"""Bounded POSIX Helm directory selection; no values merging or filesystem reads.

Rules follow Helm 3.21.4/4.3.0 pkg/ignore, including its non-git negation.
Matching follows Go filepath.Match chunk selection and UTF-8 byte/rune behavior.
Directory traversal/pruning belongs to the shared secure InputSnapshot.
"""

from __future__ import annotations

from dataclasses import dataclass

from .rendering.contracts import RenderFailure

MAX_IGNORE_BYTES = 65536
_MAX_RULES = 1024
_MAX_PATTERN = 1024
_MAX_WORK = 8_000_000
_SPACE = (
    "\t\n\v\f\r \u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005"
    "\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
)


def _compile(pattern):
    """Compile literals, rune tests and star-separated chunks without a regex."""
    chunks, tokens, star = [], [], False
    i = 0
    while i < len(pattern):
        c = pattern[i]
        i += 1
        if c == "*":
            if tokens:
                chunks.append((star, tuple(tokens)))
                tokens = []
            star = True
        elif c == "?":
            tokens.append(("?", None))
        elif c == "[":
            negate = i < len(pattern) and pattern[i] == "^"
            i += int(negate)
            ranges = []

            def character():
                nonlocal i
                if i >= len(pattern) or pattern[i] in "-]":
                    raise RenderFailure("INVALID_HELMIGNORE_PATTERN")
                if pattern[i] == "\\":
                    i += 1
                if i >= len(pattern):
                    raise RenderFailure("INVALID_HELMIGNORE_PATTERN")
                value = ord(pattern[i])
                i += 1
                return value

            while True:
                if i < len(pattern) and pattern[i] == "]" and ranges:
                    i += 1
                    break
                lo = hi = character()
                if i < len(pattern) and pattern[i] == "-":
                    i += 1
                    hi = character()
                ranges.append((lo, hi))
            tokens.append(("class", (negate, tuple(ranges))))
        else:
            if c == "\\":
                if i == len(pattern):
                    raise RenderFailure("INVALID_HELMIGNORE_PATTERN")
                c = pattern[i]
                i += 1
            tokens.append(("literal", c.encode("utf-8")))
    chunks.append((star, tuple(tokens)))
    return tuple(chunks)


@dataclass(frozen=True)
class _Rule:
    chunks: tuple
    basename: bool
    directory: bool
    negate: bool


class DirectoryRules:
    """One root ruleset and one cumulative work budget for one chart capture."""

    def __init__(self, data: bytes | None):
        self.work = 0
        self.rules: list[_Rule] = []
        try:
            text = (data or b"").decode("utf-8-sig")
        except UnicodeError:
            raise RenderFailure("UNSUPPORTED_HELMIGNORE_ENCODING") from None
        if len(data or b"") > MAX_IGNORE_BYTES:
            raise RenderFailure("HELMIGNORE_LIMIT")
        for line in [*text.split("\n"), "templates/.?*"]:
            pattern = line.strip(_SPACE)
            if not pattern or pattern.startswith("#"):
                continue
            if len(self.rules) >= _MAX_RULES or len(pattern) > _MAX_PATTERN:
                raise RenderFailure("HELMIGNORE_LIMIT")
            if "**" in pattern:
                raise RenderFailure("INVALID_HELMIGNORE_PATTERN")
            _compile(pattern)  # Validate before Helm's prefix/suffix processing.
            negate = pattern.startswith("!")
            if negate:
                pattern = pattern[1:]
            directory = pattern.endswith("/")
            if directory:
                pattern = pattern[:-1]
            if pattern.startswith("//"):
                # Helm3's mutable root-prefix closure differs from Helm4 here.
                raise RenderFailure("UNSUPPORTED_HELMIGNORE_PATTERN")
            anchored = pattern.startswith("/")
            if anchored:
                pattern = pattern[1:]
            try:
                chunks = _compile(pattern)
            except RenderFailure:
                raise RenderFailure("UNSUPPORTED_HELMIGNORE_PATTERN") from None
            self.rules.append(_Rule(chunks, not anchored and "/" not in pattern, directory, negate))

    def _charge(self, amount=1):
        self.work += amount
        if self.work > _MAX_WORK:
            raise RenderFailure("HELMIGNORE_MATCH_LIMIT")

    def _match(self, chunks, name):
        try:
            raw = name.encode("utf-8")
        except UnicodeError:
            raise RenderFailure("UNSUPPORTED_HELMIGNORE_ENCODING") from None
        self._charge(len(raw) + 1)  # Include UTF-8/rune preparation in the work bound.
        runes, offset = {}, 0
        for char in name:
            width = len(char.encode("utf-8"))
            runes[offset] = (ord(char), width)
            offset += width

        def chunk_end(tokens, start):
            pos = start
            for kind, value in tokens:
                self._charge()
                if pos >= len(raw):
                    return None
                if kind == "literal":
                    if not raw.startswith(value, pos):
                        return None
                    pos += len(value)
                else:
                    rune, width = runes.get(pos, (0xFFFD, 1))
                    if kind == "?":
                        if raw[pos] == 47:
                            return None
                    else:
                        negated, ranges = value
                        self._charge(len(ranges))
                        if any(lo <= rune <= hi for lo, hi in ranges) == negated:
                            return None
                    pos += width
            return pos

        pos = 0
        for index, (star, tokens) in enumerate(chunks):
            last = index == len(chunks) - 1
            if star and not tokens:
                self._charge(len(raw) - pos)
                return b"/" not in raw[pos:]
            start = pos
            while True:
                end = chunk_end(tokens, start)
                if end is not None and (not last or end == len(raw)):
                    pos = end
                    break
                if not star or start >= len(raw) or raw[start] == 47:
                    return False
                start += 1
                self._charge()
        return pos == len(raw)

    def ignores(self, name: str, directory: bool):
        if name in ("", ".", "./"):
            return False
        for rule in self.rules:
            self._charge()
            if rule.directory and not directory:
                if rule.negate:
                    return True
                continue
            selected = name.rsplit("/", 1)[-1] if rule.basename else name
            match = self._match(rule.chunks, selected)
            if rule.negate:
                if not match:
                    return True
            elif match:
                return True
        return False
