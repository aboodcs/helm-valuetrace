"""Descriptor-anchored copying of untrusted data into a private analysis directory.

This narrows file access; it is not a mount namespace or a same-UID sandbox.
"""

from __future__ import annotations

import os
import stat
from contextlib import contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath

from helm_valuetrace._analysis_budget import ProcessingBudget
from helm_valuetrace.exceptions import ValueTraceError


def relative_parts(value: str, *, allow_root: bool = False) -> tuple[str, ...]:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 4096
        or "\x00" in value
        or "\\" in value
        or PureWindowsPath(value).drive
    ):
        raise ValueTraceError("INVALID_SNAPSHOT_PATH")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or (not path.parts and not allow_root):
        raise ValueTraceError("INVALID_SNAPSHOT_PATH")
    return path.parts


def descriptor_support() -> bool:
    return (
        os.name == "posix"
        and hasattr(os, "O_NOFOLLOW")
        and hasattr(os, "O_DIRECTORY")
        and os.open in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
        and os.scandir in os.supports_fd
    )


def signature(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


class SnapshotReader:
    def __init__(self, root: str, destination: Path, budget: ProcessingBudget):
        self.budget = budget
        self.destination = destination
        self.destination.mkdir()
        self.root_path = root
        self.fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.root_signature = signature(os.fstat(self.fd))
        self.device = os.fstat(self.fd).st_dev
        self.files: dict[tuple[str, ...], tuple] = {}
        self.directories: dict[tuple[str, ...], tuple] = {}
        self.copied: set[tuple[str, ...]] = set()

    def close(self):
        os.close(self.fd)

    @contextmanager
    def directory(self, parts: tuple[str, ...]):
        current = os.dup(self.fd)
        try:
            for part in parts:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
                os.close(current)
                current = child
                if os.fstat(current).st_dev != self.device:
                    raise ValueTraceError("UNSUPPORTED_SNAPSHOT_FILE")
            yield current
        finally:
            os.close(current)

    def _regular(self, info):
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_dev != self.device:
            raise ValueTraceError("UNSUPPORTED_SNAPSHOT_FILE")

    def copy_file(self, parts: tuple[str, ...]) -> Path:
        if not parts:
            raise ValueTraceError("INVALID_SNAPSHOT_PATH")
        with self.directory(parts[:-1]) as parent:
            before = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            self._regular(before)
            self.budget.file(before.st_size)
            descriptor = os.open(
                parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
            )
            try:
                opened = os.fstat(descriptor)
                self._regular(opened)
                if signature(opened) != signature(before):
                    raise ValueTraceError("SNAPSHOT_MUTATED")
                target = self.destination.joinpath(*parts)
                if parts not in self.copied:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    consumed = 0
                    with target.open("xb") as output:
                        while True:
                            chunk = os.read(
                                descriptor, min(64 * 1024, before.st_size - consumed + 1)
                            )
                            if not chunk:
                                break
                            consumed += len(chunk)
                            if consumed > before.st_size:
                                raise ValueTraceError("SNAPSHOT_MUTATED")
                            output.write(chunk)
                    if consumed != before.st_size:
                        raise ValueTraceError("SNAPSHOT_MUTATED")
                    target.chmod(0o400)
                    self.copied.add(parts)
                if signature(os.fstat(descriptor)) != signature(before):
                    raise ValueTraceError("SNAPSHOT_MUTATED")
                if signature(os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)) != signature(
                    before
                ):
                    raise ValueTraceError("SNAPSHOT_MUTATED")
                previous = self.files.get(parts)
                if previous is not None and previous != signature(before):
                    raise ValueTraceError("SNAPSHOT_MUTATED")
                self.files[parts] = signature(before)
                return target
            finally:
                os.close(descriptor)

    def copy_chart(self, relative: str) -> Path:
        parts = relative_parts(relative, allow_root=True)
        with self.directory(parts[:-1]) as parent:
            info = (
                os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                if parts
                else os.fstat(parent)
            )
        if stat.S_ISDIR(info.st_mode):
            self._copy_directory(parts)
            return self.destination.joinpath(*parts)
        return self.copy_file(parts)

    def _copy_directory(self, parts):
        self.budget.depth(len(parts))
        with self.directory(parts) as descriptor:
            before = signature(os.fstat(descriptor))
            names = []
            with os.scandir(descriptor) as entries:
                for entry in entries:
                    self.budget.entry()
                    names.append(entry.name)
            self.destination.joinpath(*parts).mkdir(parents=True, exist_ok=True)
            for name in sorted(names):
                info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    self._copy_directory((*parts, name))
                else:
                    self.copy_file((*parts, name))
            if signature(os.fstat(descriptor)) != before:
                raise ValueTraceError("SNAPSHOT_MUTATED")
            self.directories[parts] = before

    def verify(self):
        if signature(Path(self.root_path).stat(follow_symlinks=False)) != self.root_signature:
            raise ValueTraceError("SNAPSHOT_MUTATED")
        if signature(os.fstat(self.fd)) != self.root_signature:
            raise ValueTraceError("SNAPSHOT_MUTATED")
        for parts, expected in self.directories.items():
            with self.directory(parts) as descriptor:
                if signature(os.fstat(descriptor)) != expected:
                    raise ValueTraceError("SNAPSHOT_MUTATED")
        for parts, expected in self.files.items():
            with self.directory(parts[:-1]) as descriptor:
                if (
                    signature(os.stat(parts[-1], dir_fd=descriptor, follow_symlinks=False))
                    != expected
                ):
                    raise ValueTraceError("SNAPSHOT_MUTATED")
