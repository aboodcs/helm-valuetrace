"""A private, bounded copy of a chart, taken before anything in it is read."""

from __future__ import annotations

import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .fileio import InputLimitError, InputReadError, open_local, read_descriptor


class SnapshotError(Exception):
    """The chart cannot be copied. The text is a fixed code, never file content."""


class UnsafeChartLink(SnapshotError):
    """A link in the chart that is not followed; names the link (a chart path) and why."""

    def __init__(self, link: str, reason: str):
        super().__init__("UNSUPPORTED_INPUT_SYMLINK")
        self.detail = f"{link} {reason}"


class UnsafeChartFile(SnapshotError):
    """A file in the chart that is not read (a pipe, socket or device); names it and why."""

    def __init__(self, path: str, reason: str):
        super().__init__("UNSUPPORTED_INPUT_FILE")
        self.detail = f"{path} {reason}"


@dataclass(frozen=True)
class SnapshotLimits:
    max_input_bytes: int = 32 * 1024 * 1024
    max_files: int = 4096


def checked_link_target(root: str, parts: tuple[str, ...]) -> str:
    """The real path of the link at *parts* in the chart *root*, if the chart may follow it.

    Refused (UnsafeChartLink, naming the link): a target outside the chart, also through
    a second link; a missing target; a loop of links; a folder that contains the link.
    The caller must still open the result without following links, so that a link
    replaced afterwards fails instead of leaving the chart.
    """
    import errno

    shown = "/".join(parts)
    try:
        real = os.path.realpath(Path(root).joinpath(*parts), strict=True)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise UnsafeChartLink(shown, "is a loop of links") from None
        raise UnsafeChartLink(shown, "points to nothing (its target does not exist)") from None
    if os.path.commonpath([real, root]) != root:
        raise UnsafeChartLink(shown, "points outside the chart folder")
    location = str(Path(root).joinpath(*parts[:-1]))
    if os.path.commonpath([real, location]) == real:
        raise UnsafeChartLink(shown, "points to a folder that contains it (a loop)")
    return real


def chart_file(chart: Path, name: str) -> Path:
    """Path to read for the chart's own file *name*: a link is followed only inside the chart."""
    path = chart / name
    if not path.is_symlink():
        return path
    real = Path(checked_link_target(os.path.realpath(chart), (name,)))
    if not real.is_file():
        raise UnsafeChartLink(name, "points to a folder or special file, not a file")
    return real


class InputSnapshot:
    """Descriptor-relative traversal rejects devices, directory races and unsafe links.

    A link is followed only when its final target, after every hop, is a regular file
    or a folder inside the same chart (B12). The target is then opened from the chart's
    own descriptor, one component at a time and without following links, so a link
    replaced during the walk fails instead of leaving the chart. Links that leave the
    chart (also through a second link), loops, links to special files and folder links
    to a folder that contains them are refused, naming the link and the reason.
    """

    def __init__(self, limits: SnapshotLimits):
        self.limits = limits
        self.size = 0
        self.entries = 0

    def charge_entry(self):
        self.entries += 1
        if self.entries > self.limits.max_files:
            raise SnapshotError("INPUT_FILE_LIMIT")

    def read(self, fd: int) -> bytes:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise SnapshotError("UNSUPPORTED_INPUT_FILE")
        available = self.limits.max_input_bytes - self.size
        if before.st_size > available:
            raise SnapshotError("INPUT_SIZE_LIMIT")
        chunks = []
        while True:
            chunk = os.read(fd, min(65536, available + 1))
            if not chunk:
                break
            self.size += len(chunk)
            available -= len(chunk)
            if available < 0:
                raise SnapshotError("INPUT_SIZE_LIMIT")
            chunks.append(chunk)
        after = os.fstat(fd)
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            raise SnapshotError("INPUT_CHANGED_DURING_SNAPSHOT")
        return b"".join(chunks)

    def file(self, source: Path, destination: Path):
        self.charge_entry()
        with open_local(source) as fd:
            destination.write_bytes(self.read(fd))

    def chart(self, source: Path, destination: Path, *, apply_helmignore=True):
        from .chart_selection import MAX_IGNORE_BYTES, DirectoryRules

        with open_local(source, directory=True) as root_fd:
            self._root_fd = root_fd
            self._root_real = os.path.realpath(source)
            control = None
            if apply_helmignore:
                try:
                    fd = os.open(
                        ".helmignore", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root_fd
                    )
                except FileNotFoundError:
                    pass
                except OSError:
                    raise SnapshotError("UNSUPPORTED_INPUT_FILE") from None
                else:
                    try:
                        self.charge_entry()
                        if not stat.S_ISREG(os.fstat(fd).st_mode):
                            raise SnapshotError("UNSUPPORTED_INPUT_FILE")
                        control = read_descriptor(
                            fd, min(MAX_IGNORE_BYTES, self.limits.max_input_bytes - self.size)
                        )
                        self.size += len(control)
                    except InputLimitError:
                        raise SnapshotError("HELMIGNORE_LIMIT") from None
                    except InputReadError:
                        raise SnapshotError("INPUT_CHANGED_DURING_SNAPSHOT") from None
                    finally:
                        os.close(fd)
            rules = DirectoryRules(control) if apply_helmignore else None
            self.charge_entry()
            self._chart_directory(root_fd, destination, 0, (), rules, control)

    def _chart_directory(self, fd, destination, depth, prefix, rules, control=None):
        if depth > 64:
            raise SnapshotError("INPUT_DEPTH_LIMIT")
        destination.mkdir(mode=0o700)
        if control is not None:
            # Parse and retain exactly the same captured bytes, even if the rule
            # excludes its own control file. Helm will exclude it again on load.
            (destination / ".helmignore").write_bytes(control)
            (destination / ".helmignore").chmod(0o600)
        with os.scandir(fd) as listing:
            # Read in name order, so the first refused entry (and its message) is the same on
            # every file system. A folder with more entries than the whole budget is refused
            # before it is sorted, so the list kept in memory stays bounded.
            entries = []
            for entry in listing:
                if len(entries) >= self.limits.max_files:
                    raise SnapshotError("INPUT_FILE_LIMIT")
                entries.append(entry)
            entries.sort(key=lambda entry: entry.name)
            for entry in entries:
                parts = (*prefix, entry.name)
                if not entry.is_symlink():
                    self._chart_entry(
                        fd, entry.name, None, destination, depth, parts, rules, control
                    )
                    continue
                path = "/".join(parts)
                if rules is not None and rules.ignores(path, False) and rules.ignores(path, True):
                    continue  # skipped by .helmignore whatever it points to
                target = self._link_target(parts)
                try:
                    self._chart_entry(
                        fd, entry.name, target, destination, depth, parts, rules, control
                    )
                finally:
                    os.close(target)

    def _link_target(self, parts: tuple[str, ...]) -> int:
        """Open the final target of the link at *parts*, or refuse it with a reason."""
        shown = "/".join(parts)
        real = checked_link_target(self._root_real, parts)
        relative = Path(real).relative_to(self._root_real).parts
        current = os.dup(self._root_fd)
        try:
            for index, part in enumerate(relative):
                last = index == len(relative) - 1
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                if not last:
                    flags |= os.O_DIRECTORY
                child = os.open(part, flags, dir_fd=current)
                os.close(current)
                current = child
            mode = os.fstat(current).st_mode
        except OSError:
            os.close(current)
            raise SnapshotError("INPUT_CHANGED_DURING_SNAPSHOT") from None
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
            os.close(current)
            raise UnsafeChartLink(shown, "points to a special file, not a file or folder")
        return current

    def _chart_entry(self, fd, name, link_target, destination, depth, parts, rules, control):
        """Copy one entry; *link_target* is the open target when the entry is a link."""
        if link_target is None:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        else:
            info = os.fstat(link_target)
        is_directory = stat.S_ISDIR(info.st_mode)
        if not is_directory and not stat.S_ISREG(info.st_mode):
            reason = "is a special file (a pipe, socket or device), not a file or folder"
            raise UnsafeChartFile("/".join(parts), reason)
        if len(parts) == 1 and rules is not None and name == ".helmignore":
            if control is None:
                raise SnapshotError("INPUT_CHANGED_DURING_SNAPSHOT")
            return
        self.charge_entry()
        if rules is not None and rules.ignores("/".join(parts), is_directory):
            return
        target = destination / name
        if is_directory:
            if link_target is None:
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            else:
                child = os.dup(link_target)
            try:
                self._chart_directory(child, target, depth + 1, parts, rules)
            finally:
                os.close(child)
            return
        if link_target is None:
            child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        else:
            child = os.dup(link_target)
            os.lseek(child, 0, os.SEEK_SET)
        try:
            target.write_bytes(self.read(child))
            target.chmod(0o600)
        finally:
            os.close(child)


@dataclass(frozen=True, repr=False)
class CapturedInputs:
    chart: Path
    files: tuple[Path, ...]


@contextmanager
def capture_inputs(
    chart: Path,
    files: tuple[Path, ...] = (),
    limits: SnapshotLimits | None = None,
    *,
    apply_helmignore: bool = True,
) -> Iterator[CapturedInputs]:
    """Copy a chart and its values files once, without merging anything."""
    if os.name != "posix":
        raise SnapshotError("UNSUPPORTED_EXECUTION_PLATFORM")
    reader = InputSnapshot(limits or SnapshotLimits())
    with tempfile.TemporaryDirectory(prefix="valuetrace-inputs-") as temporary:
        root = Path(temporary)
        reader.chart(chart.absolute(), root / "chart", apply_helmignore=apply_helmignore)
        copies: dict[Path, Path] = {}
        for source in files:
            key = source.absolute()
            if key not in copies:
                copies[key] = root / f"values-{len(copies)}.yaml"
                reader.file(key, copies[key])
        yield CapturedInputs(root / "chart", tuple(copies[f.absolute()] for f in files))
