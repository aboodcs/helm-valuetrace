"""Shared bounded local input capture; independent of renderer implementation."""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from helm_valuetrace.fileio import InputLimitError, InputReadError, open_local, read_descriptor

from .contracts import ExecutionLimits, RenderFailure, validate_execution_limits


class InputSnapshot:
    """Descriptor-relative traversal rejects symlinks, devices and directory races."""

    def __init__(self, limits: ExecutionLimits, *, allow_packages: bool = False):
        validate_execution_limits(limits)
        self.allow_packages = allow_packages
        self.limits = limits
        self.size = 0
        self.entries = 0

    def charge_entry(self):
        self.entries += 1
        if self.entries > self.limits.max_files:
            raise RenderFailure("INPUT_FILE_LIMIT")

    def read(self, fd: int) -> bytes:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise RenderFailure("UNSUPPORTED_INPUT_FILE")
        available = self.limits.max_input_bytes - self.size
        if before.st_size > available:
            raise RenderFailure("INPUT_SIZE_LIMIT")
        chunks = []
        while True:
            chunk = os.read(fd, min(65536, available + 1))
            if not chunk:
                break
            self.size += len(chunk)
            available -= len(chunk)
            if available < 0:
                raise RenderFailure("INPUT_SIZE_LIMIT")
            chunks.append(chunk)
        after = os.fstat(fd)
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            raise RenderFailure("INPUT_CHANGED_DURING_SNAPSHOT")
        return b"".join(chunks)

    def file(self, source: Path, destination: Path):
        self.charge_entry()
        with open_local(source) as fd:
            destination.write_bytes(self.read(fd))

    def chart(self, source: Path, destination: Path, *, apply_helmignore=True):
        from helm_valuetrace.chart_selection import MAX_IGNORE_BYTES, DirectoryRules

        with open_local(source, directory=True) as root_fd:
            control = None
            if apply_helmignore:
                try:
                    fd = os.open(
                        ".helmignore", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd
                    )
                except FileNotFoundError:
                    pass
                except OSError:
                    raise RenderFailure("UNSUPPORTED_INPUT_FILE") from None
                else:
                    try:
                        self.charge_entry()
                        if not stat.S_ISREG(os.fstat(fd).st_mode):
                            raise RenderFailure("UNSUPPORTED_INPUT_FILE")
                        control = read_descriptor(
                            fd, min(MAX_IGNORE_BYTES, self.limits.max_input_bytes - self.size)
                        )
                        self.size += len(control)
                    except InputLimitError:
                        raise RenderFailure("HELMIGNORE_LIMIT") from None
                    except InputReadError:
                        raise RenderFailure("INPUT_CHANGED_DURING_SNAPSHOT") from None
                    finally:
                        os.close(fd)
            rules = DirectoryRules(control) if apply_helmignore else None
            self.charge_entry()
            self._chart_directory(root_fd, destination, 0, (), rules, control)

    def _chart_directory(self, fd, destination, depth, prefix, rules, control=None):
        if depth > 64:
            raise RenderFailure("INPUT_DEPTH_LIMIT")
        destination.mkdir(mode=0o700)
        if control is not None:
            # Parse and retain exactly the same captured bytes, even if the rule
            # excludes its own control file. Helm will exclude it again on load.
            (destination / ".helmignore").write_bytes(control)
            (destination / ".helmignore").chmod(0o600)
        with os.scandir(fd) as entries:
            for entry in entries:
                if entry.is_symlink():
                    raise RenderFailure("UNSUPPORTED_INPUT_SYMLINK")
                info = entry.stat(follow_symlinks=False)
                is_directory = stat.S_ISDIR(info.st_mode)
                if not is_directory and not stat.S_ISREG(info.st_mode):
                    raise RenderFailure("UNSUPPORTED_INPUT_FILE")
                if not prefix and rules is not None and entry.name == ".helmignore":
                    if control is None:
                        raise RenderFailure("INPUT_CHANGED_DURING_SNAPSHOT")
                    continue
                self.charge_entry()
                parts = (*prefix, entry.name)
                if rules is not None and rules.ignores("/".join(parts), is_directory):
                    continue
                target = destination / entry.name
                if is_directory:
                    child = os.open(
                        entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
                    )
                    try:
                        self._chart_directory(child, target, depth + 1, parts, rules)
                    finally:
                        os.close(child)
                else:
                    # Helm decompresses packaged dependencies internally. Reject them
                    # rather than hand an unchecked decompression bomb to the renderer.
                    # Tracing never renders; it unpacks them itself, within limits.
                    if not self.allow_packages and entry.name.lower().endswith((".tgz", ".tar.gz")):
                        raise RenderFailure("PACKAGED_DEPENDENCIES_UNSUPPORTED")
                    child = os.open(
                        entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd
                    )
                    try:
                        target.write_bytes(self.read(child))
                        target.chmod(0o600)
                    finally:
                        os.close(child)

    def signature(self, roots: tuple[Path, ...]) -> tuple:
        """Internal-only hashes; include entry names, additions and removals.

        Reapply the same input bounds on verification and never follow links.
        Hashes of input contents must never be exported as public fingerprints.
        """
        reader = InputSnapshot(self.limits)
        entries: dict[str, str | None] = {}

        def scan(fd: int, name: str, depth: int):
            reader.charge_entry()
            if depth > 64:
                raise RenderFailure("INPUT_DEPTH_LIMIT")
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                entries[name] = None
                with os.scandir(fd) as children:
                    for child in children:
                        child_fd = os.open(
                            child.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd
                        )
                        try:
                            scan(child_fd, name + "/" + child.name, depth + 1)
                        finally:
                            os.close(child_fd)
            else:
                entries[name] = hashlib.sha256(reader.read(fd)).hexdigest()

        for path in roots:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                scan(fd, path.name, 0)
            finally:
                os.close(fd)
        return tuple(sorted(entries.items()))


@dataclass(frozen=True, repr=False)
class CapturedInputs:
    chart: Path
    configurations: tuple[tuple[Path, ...], ...]
    roots: tuple[Path, ...]
    signature: tuple
    reader: InputSnapshot

    def verify(self) -> None:
        try:
            if self.reader.signature(self.roots) == self.signature:
                return
        except (OSError, RenderFailure):
            pass
        raise RenderFailure("PREPARED_INPUT_CHANGED")


@contextmanager
def capture_inputs(
    chart: Path,
    configurations: tuple[tuple[Path, ...], ...],
    limits: ExecutionLimits,
    *,
    apply_helmignore: bool = True,
    allow_packages: bool = False,
) -> Iterator[CapturedInputs]:
    """Capture a common chart and ordered file configurations once, without merging."""
    if os.name != "posix":
        raise RenderFailure("UNSUPPORTED_EXECUTION_PLATFORM")
    reader = InputSnapshot(limits, allow_packages=allow_packages)
    with tempfile.TemporaryDirectory(prefix="valuetrace-inputs-") as temporary:
        root = Path(temporary)
        reader.chart(chart.absolute(), root / "chart", apply_helmignore=apply_helmignore)
        files: dict[Path, Path] = {}
        captured = []
        for configuration in configurations:
            ordered = []
            for source in configuration:
                key = source.absolute()
                if key not in files:
                    destination = root / f"values-{len(files)}.yaml"
                    reader.file(key, destination)
                    files[key] = destination
                ordered.append(files[key])
            captured.append(tuple(ordered))
        roots = (root / "chart", *files.values())
        yield CapturedInputs(
            root / "chart", tuple(captured), roots, reader.signature(roots), reader
        )
