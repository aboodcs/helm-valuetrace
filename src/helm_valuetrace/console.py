"""Behaviour shared by the command-line entry points of both programs."""

from __future__ import annotations

import contextlib
import os
import sys
from collections.abc import Callable

# A closed pipe (``| head``) ends a command quietly with the shell's SIGPIPE status.
BROKEN_PIPE_STATUS = 141


def _quiet_stdout() -> None:
    """Point stdout at /dev/null so the interpreter's final flush cannot fail again."""
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)
    except (OSError, ValueError, AttributeError):
        pass


def _escape_unprintable() -> None:
    """Escape what the terminal's encoding cannot show (``\\xe9``) instead of crashing.

    With ``PYTHONIOENCODING=ascii`` or a C locale, printing ``café`` raised
    UnicodeEncodeError and the command failed with an internal error (C2).
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        with contextlib.suppress(ValueError, OSError):
            reconfigure(errors="backslashreplace")


def run_main(func: Callable[[list[str] | None], int], argv: list[str] | None = None) -> int:
    """Run an entry point; a reader that stops early (``| head -1``) is not an error."""
    _escape_unprintable()
    try:
        code = func(argv)
        sys.stdout.flush()
    except BrokenPipeError:
        _quiet_stdout()
        return BROKEN_PIPE_STATUS
    return code
