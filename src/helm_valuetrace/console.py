"""Behaviour shared by the command-line entry points of both programs."""

from __future__ import annotations

import contextlib
import os
import signal
import sys
import threading
from collections.abc import Callable, Iterator
from typing import NoReturn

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


def _end(signum: int, _frame: object) -> NoReturn:
    raise SystemExit(128 + signum)


@contextlib.contextmanager
def _clean_end_on_signals() -> Iterator[None]:
    """Let ``kill`` and a closed terminal end the program like a normal exit.

    By default they end Python at once: a running Helm and private temporary files would
    be left behind. A handler that somebody else has set is kept.
    """
    old = {}
    if threading.current_thread() is threading.main_thread():
        for name in ("SIGTERM", "SIGHUP"):
            number = getattr(signal, name, None)  # no SIGHUP on Windows
            if number is not None and signal.getsignal(number) is signal.SIG_DFL:
                old[number] = signal.signal(number, _end)
    try:
        yield
    finally:
        for number, handler in old.items():
            signal.signal(number, handler)


def run_main(func: Callable[[list[str] | None], int], argv: list[str] | None = None) -> int:
    """Run an entry point; a reader that stops early (``| head -1``) is not an error."""
    _escape_unprintable()
    try:
        with _clean_end_on_signals():
            code = func(argv)
        sys.stdout.flush()
    except BrokenPipeError:
        _quiet_stdout()
        return BROKEN_PIPE_STATUS
    except KeyboardInterrupt:
        return 128 + signal.SIGINT  # Ctrl+C is not an error either: no traceback
    return code
