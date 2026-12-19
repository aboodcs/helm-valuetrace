"""Shared exclusive private-file publication; index.json is the completion marker."""

from __future__ import annotations

import contextlib
import os
import re
from pathlib import Path


class PrivateExportFailure(Exception):
    pass


def write_private_export(destination, payloads, chart, values_files, *, max_bytes):
    """Use the existing witness export's no-follow, no-overwrite publication policy.

    Payloads are prepared by trusted explicit exporters. No file is executable.
    Same-user races and residue after SIGKILL/power loss remain outside guarantees.
    """
    parent_fd = directory_fd = None
    created = []
    made_directory = committed = False
    name = None
    try:
        names = [filename for filename, _payload in payloads]
        if (
            not names
            or len(names) > 34
            or names[-1] != "index.json"
            or len(set(names)) != len(names)
            or any(not re.fullmatch(r"[a-z][a-z0-9.-]{0,63}", n) for n in names)
            or any(type(payload) is not bytes for _name, payload in payloads)
            or sum(len(payload) for _name, payload in payloads) > max_bytes
        ):
            raise PrivateExportFailure
        absolute = Path(destination).absolute()
        if ".." in absolute.parts or absolute.name in ("", ".", ".."):
            raise PrivateExportFailure
        resolved = absolute.resolve()
        if resolved.is_relative_to(chart.resolve()) or any(
            resolved == path.resolve() for path in values_files
        ):
            raise PrivateExportFailure
        parent_fd = os.open(absolute.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        for component in absolute.parts[1:-1]:
            child = os.open(
                component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd
            )
            os.close(parent_fd)
            parent_fd = child
        name = absolute.name
        os.mkdir(name, 0o700, dir_fd=parent_fd)
        made_directory = True
        directory_fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        for filename, payload in payloads:
            temporary_name = "." + filename + ".pending"
            created.extend((temporary_name, filename))
            fd = os.open(
                temporary_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory_fd,
            )
            with os.fdopen(fd, "wb") as output:
                output.write(payload)
                output.flush()
                os.fsync(output.fileno())
            os.link(
                temporary_name,
                filename,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
                follow_symlinks=False,
            )
            os.unlink(temporary_name, dir_fd=directory_fd)
        os.fsync(directory_fd)
        committed = True
    except Exception:
        raise PrivateExportFailure from None
    finally:
        if not committed and directory_fd is not None:
            for filename in created:
                with contextlib.suppress(OSError):
                    os.unlink(filename, dir_fd=directory_fd)
        if not committed and made_directory:
            with contextlib.suppress(OSError):
                os.rmdir(name, dir_fd=parent_fd)
        if directory_fd is not None:
            os.close(directory_fd)
        if parent_fd is not None:
            os.close(parent_fd)
