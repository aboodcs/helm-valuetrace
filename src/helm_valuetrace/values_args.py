"""``-f`` arguments read the way Helm reads them (B3, N3).

Helm 3 and 4 read each ``-f`` argument as one CSV line: ``-f a.yaml,b.yaml`` is two
files, ``-f '"x,y.yaml"'`` is one file whose name has a comma, spaces are kept, and
``-f ''`` adds nothing. ``-f -`` reads the values from standard input.

Standard input and pipes (``-f <(sops -d secrets.yaml)``, a named pipe) are read once, at
parse time, into a private temporary file that is deleted at exit, also after an error,
Ctrl+C or ``kill``. They are shown as ``<stdin>``, ``<pipe 1>`` or the name of the pipe.
Helm accepts the same input twice (the second read is empty); ValueTrace refuses it, because
the second file would silently be empty. Devices and sockets are refused.
"""

from __future__ import annotations

import argparse
import atexit
import contextlib
import os
import re
import select
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .exceptions import ValueTraceError

STDIN_LABEL = "<stdin>"
MAX_STDIN_BYTES = 8 * 1024 * 1024
PIPE_NOTICE_SECONDS = 3  # say what we wait for
PIPE_TIMEOUT_SECONDS = 120  # without any data; a password prompt may take a while
_COPIES: dict[Path, str] = {}  # temporary copy -> how it is shown
_OWN_DESCRIPTOR = re.compile(r"/dev/fd/(\d+)|/proc/(?:self|thread-self|(\d+))/fd/(\d+)")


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
    """How a values file is shown: ``<stdin>`` or ``<pipe 1>``, else the path as given."""
    return _COPIES.get(path, str(path))


def is_piped(path: Path) -> bool:
    """True for the temporary copy of standard input or a pipe: it is gone after this run."""
    return path in _COPIES


def refuse_piped_export(option: str, files: Iterable[Path]) -> None:
    """An export names the values files, so that Helm can be run again with them."""
    for path in files:
        if is_piped(path):
            raise ValueTraceError(
                f"{option} needs values files that stay: {values_label(path)} can be read only "
                "once. Save it to a file first"
            )


def _private_copy(data: bytes, label: str) -> Path:
    """Write *data* where only this user can read it (700/600); deleted at exit."""
    folder = tempfile.mkdtemp(prefix="valuetrace-values-")
    atexit.register(shutil.rmtree, folder, ignore_errors=True)
    path = Path(folder) / "values.yaml"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
    _COPIES[path] = _COPIES[path.resolve()] = label
    return path


def _read_stdin() -> Path:
    stream = getattr(sys.stdin, "buffer", None)
    if stream is None:
        raise ValueTraceError("-f -: standard input is not available")
    data = stream.read(MAX_STDIN_BYTES + 1)
    if len(data) > MAX_STDIN_BYTES:
        raise ValueTraceError(f"-f -: standard input is larger than {MAX_STDIN_BYTES} bytes")
    return _private_copy(data, STDIN_LABEL)


def _own_descriptor(name: str) -> int | None:
    """The number in ``/dev/fd/63`` (``<(command)``) or ``/dev/stdin``, if it is ours."""
    full = str(Path(name).absolute())
    if full == "/dev/stdin":
        return 0
    match = _OWN_DESCRIPTOR.fullmatch(full)
    if match is None or (match[2] and int(match[2]) != os.getpid()):
        return None
    return int(match[1] or match[3])


def _read_open_file(descriptor: int, label: str) -> bytes:
    """Read to the end, at most MAX_STDIN_BYTES. Never waits for data without a word."""
    data = bytearray()
    waiting_since = time.monotonic()
    noticed = False
    poll = select.poll()
    poll.register(descriptor, select.POLLIN)
    while True:
        limit = PIPE_TIMEOUT_SECONDS if noticed else PIPE_NOTICE_SECONDS
        left = waiting_since + limit - time.monotonic()
        if not poll.poll(max(0, left) * 1000):
            if noticed:
                raise ValueTraceError(
                    f"-f {label}: no data for {PIPE_TIMEOUT_SECONDS} seconds; "
                    "is a program writing to this pipe?"
                )
            noticed = True
            print(f"Waiting for data from {label} (Ctrl+C to stop)...", file=sys.stderr, flush=True)
            continue
        chunk = os.read(descriptor, 65536)
        if not chunk:
            return bytes(data)
        data += chunk
        waiting_since = time.monotonic()
        if len(data) > MAX_STDIN_BYTES:
            raise ValueTraceError(f"-f {label}: larger than {MAX_STDIN_BYTES} bytes")


def _special_kind(mode: int) -> str | None:
    if stat.S_ISSOCK(mode):
        return "a socket"
    return "a device" if stat.S_ISCHR(mode) or stat.S_ISBLK(mode) else None


def open_values_file(name: str, namespace: argparse.Namespace | None = None) -> Path:
    """The path to read for one values file: *name*, or a private copy of a pipe.

    ``namespace`` remembers what was read, so the same pipe is not silently empty the
    second time. A missing file is left to the caller, which knows the option.
    """
    path = Path(name)
    try:
        info = path.stat()
    except (OSError, ValueError):
        if _own_descriptor(name) is not None:
            raise ValueTraceError(
                f"{name} is not open here. Helm does not pass a <(command) pipe on to its "
                "plugins: use -f - with a normal pipe, or run helm-valuetrace directly"
            ) from None
        return path
    kind = _special_kind(info.st_mode)
    if kind is not None:
        raise ValueTraceError(f"{name} is {kind}; -f needs a values file or a pipe")
    own = _own_descriptor(name)
    pipe = stat.S_ISFIFO(info.st_mode)
    if not pipe and (own is None or not stat.S_ISREG(info.st_mode)):
        return path
    taken = getattr(namespace, "_values_pipes", {})
    number = 1 + sum(label.startswith("<pipe ") for label in taken.values())
    label = STDIN_LABEL if own == 0 else name if own is None else f"<pipe {number}>"
    identity = (info.st_dev, info.st_ino)
    if pipe and identity in taken:
        raise ValueTraceError(f"-f {taken[identity]} can be given only once; it is read only once")
    try:
        # A new open of a pipe whose writer has already finished would wait for ever, so our
        # own descriptor is used. Opening a named pipe must not wait for a writer.
        descriptor = os.dup(own) if pipe and own is not None else _open_now(name)
        try:
            data = _read_open_file(descriptor, label)
        finally:
            os.close(descriptor)
    except OSError as error:
        raise ValueTraceError(f"-f {label}: cannot read it: {error.strerror}") from None
    if namespace is not None:
        namespace._values_pipes = {**taken, identity: label}
    return _private_copy(data, label)


def _open_now(name: str) -> int:
    return os.open(name, os.O_RDONLY | os.O_NONBLOCK)


class ValuesFile(argparse.Action):
    """An option that takes one values file, or a pipe, each time it is given."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        path = open_values_file(str(values), namespace)
        if self.default is None:
            setattr(namespace, self.dest, path)
        else:
            setattr(namespace, self.dest, [*(getattr(namespace, self.dest) or []), path])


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
                with contextlib.suppress(OSError, ValueError):
                    info = os.fstat(0)
                    taken = getattr(namespace, "_values_pipes", {})
                    namespace._values_pipes = {**taken, (info.st_dev, info.st_ino): "-"}
            elif re.match(r"[A-Za-z][A-Za-z0-9+.\-]*://", name):
                # Helm downloads these; ValueTrace never fetches anything.
                raise ValueTraceError(
                    "-f: ValueTrace reads local files only; download the file and pass its path"
                )
            elif name == "":
                # Helm fails too ("open : no such file or directory").
                raise ValueTraceError("-f: empty file name (a comma at the start or end?)")
            else:
                current.append(open_values_file(name, namespace))
        setattr(namespace, self.dest, current)
