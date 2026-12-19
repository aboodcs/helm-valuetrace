"""Bounded descriptor-relative local reads. Implicit inputs never follow links.

Explicit input boundaries may canonicalize a user-selected path once. All opens
then reject replacement links in every component. This is not an atomic snapshot
of multiple files or protection against hostile same-user/privileged mutation.
"""

from __future__ import annotations

import os
import stat
import time
from contextlib import contextmanager
from pathlib import Path

from .exceptions import ValueTraceError


class InputReadError(ValueTraceError):
    def __init__(self):
        super().__init__(
            "Unsafe or changing local input; require regular files and directories without symlinks"
        )


class InputLimitError(ValueTraceError):
    def __init__(self):
        super().__init__("Local input processing limit exceeded")


def _open_component(name, parent, *, directory):
    before = os.stat(name, dir_fd=parent, follow_symlinks=False)
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(before.st_mode):
        raise InputReadError
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if directory:
        flags |= os.O_DIRECTORY
    fd = os.open(name, flags, dir_fd=parent)
    try:
        after = os.fstat(fd)
        if not expected(after.st_mode) or (before.st_dev, before.st_ino) != (
            after.st_dev,
            after.st_ino,
        ):
            raise InputReadError
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def open_local(path: Path, *, directory=False, missing_ok=False):
    """Open without check/open link races; callers own only the yielded descriptor."""
    fd = None
    try:
        path = Path(path).absolute()
        if os.name != "posix" or ".." in path.parts:
            raise InputReadError
        fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        for index, part in enumerate(path.parts[1:]):
            child = _open_component(part, fd, directory=directory or index < len(path.parts) - 2)
            os.close(fd)
            fd = child
        if not directory and not stat.S_ISREG(os.fstat(fd).st_mode):
            raise InputReadError
    except FileNotFoundError:
        if fd is not None:
            os.close(fd)
            fd = None
        if not missing_ok:
            raise
    except OSError:
        if fd is not None:
            os.close(fd)
            fd = None
        raise InputReadError from None
    except BaseException:
        if fd is not None:
            os.close(fd)
            fd = None
        raise
    try:
        yield fd
    finally:
        if fd is not None:
            os.close(fd)


def read_descriptor(fd: int, maximum: int, *, deadline=None) -> bytes:
    before = os.fstat(fd)
    if not stat.S_ISREG(before.st_mode):
        raise InputReadError
    if before.st_size > maximum:
        raise InputLimitError
    chunks = []
    size = 0
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            raise InputLimitError
        data = os.read(fd, min(65536, maximum - size + 1))
        if not data:
            break
        size += len(data)
        if size > maximum:
            raise InputLimitError
        chunks.append(data)
    after = os.fstat(fd)
    if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
        after.st_size,
        after.st_mtime_ns,
        after.st_ctime_ns,
    ):
        raise InputReadError
    return b"".join(chunks)


def read_local(path: Path, maximum: int, *, missing_ok=False) -> bytes | None:
    with open_local(path, missing_ok=missing_ok) as fd:
        return None if fd is None else read_descriptor(fd, maximum)


def directory_entries(path: Path, *, missing_ok=False, maximum=4096):
    """List checked regular/directory entries; links and special entries fail closed."""
    with open_local(path, directory=True, missing_ok=missing_ok) as fd:
        if fd is None:
            return None
        entries: list[tuple[Path, bool]] = []
        with os.scandir(fd) as stream:
            for entry in stream:
                if len(entries) >= maximum:
                    raise InputLimitError
                info = entry.stat(follow_symlinks=False)
                if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                    raise InputReadError
                entries.append((path / entry.name, stat.S_ISDIR(info.st_mode)))
        return sorted(entries)


def iter_text_files(root: Path, suffixes):
    """Bounded implicit tree inspection, including checks on nonmatching entries."""
    entries = total = 0
    deadline = time.monotonic() + 20

    def scan(fd, prefix, depth):
        nonlocal entries, total
        if depth > 64 or time.monotonic() >= deadline:
            raise InputLimitError
        names = []
        before = os.fstat(fd)
        with os.scandir(fd) as stream:
            for entry in stream:
                entries += 1
                if entries > 4096:
                    raise InputLimitError
                names.append(entry.name)
        for name in sorted(names):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            is_dir = stat.S_ISDIR(info.st_mode)
            if not (is_dir or stat.S_ISREG(info.st_mode)):
                raise InputReadError
            child = _open_component(name, fd, directory=is_dir)
            try:
                relative = prefix / name
                if is_dir:
                    yield from scan(child, relative, depth + 1)
                elif Path(name).suffix in suffixes:
                    payload = read_descriptor(
                        child, min(8 * 1024 * 1024, 32 * 1024 * 1024 - total), deadline=deadline
                    )
                    total += len(payload)
                    yield relative, payload.decode("utf-8", errors="replace")
            finally:
                os.close(child)
        after = os.fstat(fd)
        if (before.st_mtime_ns, before.st_ctime_ns) != (after.st_mtime_ns, after.st_ctime_ns):
            raise InputReadError

    try:
        with open_local(root, directory=True, missing_ok=True) as fd:
            if fd is not None:
                yield from scan(fd, Path(), 0)
    except OSError:
        raise InputReadError from None
