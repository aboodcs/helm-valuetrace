"""``-f`` arguments read the way Helm reads them (B3).

Helm 3 and 4 read each ``-f`` argument as one CSV line: ``-f a.yaml,b.yaml`` is two
files, ``-f '"x,y.yaml"'`` is one file whose name has a comma, spaces are kept, and
``-f ''`` adds nothing. ``-f -`` reads the values from standard input.

Standard input is read once, at parse time, into a private temporary file that is
deleted at exit; the file is shown as ``<stdin>``. Helm accepts ``-`` twice (the second
read is empty); ValueTrace refuses it, because the second file would silently be empty.
"""

from __future__ import annotations

import argparse
import atexit
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from .exceptions import ValueTraceError

STDIN_LABEL = "<stdin>"
MAX_STDIN_BYTES = 8 * 1024 * 1024
_STDIN_FILES: dict[Path, str] = {}


def split_values_argument(raw: str) -> list[str]:
    """Split one ``-f`` argument as Go's encoding/csv reads one line (pflag StringSlice)."""
    if raw == "":
        return []
    fields: list[str] = []
    i, n = 0, len(raw)
    while True:
        if i < n and raw[i] == '"':
            i += 1
            field: list[str] = []
            while True:
                if i >= n:
                    raise ValueTraceError('-f: a quoted file name has no closing "')
                if raw[i] == '"':
                    if i + 1 < n and raw[i + 1] == '"':
                        field.append('"')
                        i += 2
                        continue
                    i += 1
                    break
                field.append(raw[i])
                i += 1
            if i < n and raw[i] != ",":
                raise ValueTraceError('-f: unexpected text after a closing "')
            fields.append("".join(field))
        else:
            end = raw.find(",", i)
            end = n if end == -1 else end
            field_text = raw[i:end]
            if '"' in field_text:
                raise ValueTraceError('-f: a " inside a file name needs the whole name in quotes')
            fields.append(field_text)
            i = end
        if i >= n:
            return fields
        i += 1  # the comma
        if i == n:
            fields.append("")
            return fields


def values_label(path: Path) -> str:
    """How a values file is shown: ``<stdin>`` for ``-f -``, else the path as given."""
    return _STDIN_FILES.get(path, str(path))


def _read_stdin() -> Path:
    stream = getattr(sys.stdin, "buffer", None)
    if stream is None:
        raise ValueTraceError("-f -: standard input is not available")
    data = stream.read(MAX_STDIN_BYTES + 1)
    if len(data) > MAX_STDIN_BYTES:
        raise ValueTraceError(f"-f -: standard input is larger than {MAX_STDIN_BYTES} bytes")
    folder = tempfile.mkdtemp(prefix="valuetrace-stdin-")
    atexit.register(shutil.rmtree, folder, ignore_errors=True)
    path = Path(folder) / "stdin.yaml"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
    _STDIN_FILES[path] = STDIN_LABEL
    _STDIN_FILES[path.resolve()] = STDIN_LABEL
    return path


class ValuesFiles(argparse.Action):
    """``-f`` that appends every file of a comma list and reads ``-`` from stdin once."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        current = list(getattr(namespace, self.dest, None) or [])
        for name in split_values_argument(str(values)):
            if name == "-":
                if getattr(namespace, "_values_stdin_taken", False):
                    raise ValueTraceError(
                        "-f - (standard input) can be given only once; it can be read only once"
                    )
                namespace._values_stdin_taken = True
                current.append(_read_stdin())
            elif re.match(r"[A-Za-z][A-Za-z0-9+.\-]*://", name):
                # Helm downloads these; ValueTrace never fetches anything.
                raise ValueTraceError(
                    "-f: ValueTrace reads local files only; download the file and pass its path"
                )
            elif name == "":
                # Helm fails too ("open : no such file or directory").
                raise ValueTraceError("-f: empty file name (a comma at the start or end?)")
            else:
                current.append(Path(name))
        setattr(namespace, self.dest, current)
