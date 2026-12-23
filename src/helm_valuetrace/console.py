"""Behaviour shared by the command-line entry points of both programs."""

from __future__ import annotations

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


def run_main(func: Callable[[list[str] | None], int], argv: list[str] | None = None) -> int:
    """Run an entry point; a reader that stops early (``| head -1``) is not an error."""
    try:
        code = func(argv)
        sys.stdout.flush()
    except BrokenPipeError:
        _quiet_stdout()
        return BROKEN_PIPE_STATUS
    return code
