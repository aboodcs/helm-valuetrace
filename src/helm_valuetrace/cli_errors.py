"""Command-line mistakes explained in plain English, without echoing input.

What a user typed can contain a password (``--set db.password=...``), so argparse's
own messages are never shown as they are. Option names and allowed choices come
from this program and are safe; everything the user supplied is left out.
"""

from __future__ import annotations

import argparse
import difflib
import re
from collections.abc import Iterable
from typing import NoReturn

from .exceptions import ValueTraceError

COMMANDS = ("diff", "render-check", "impact", "diagnose", "whynot", "autopsy")


def did_you_mean(typed: str, known: Iterable[str]) -> str:
    """Return `` Did you mean 'x'?`` for a near miss, or an empty string."""
    close = difflib.get_close_matches(typed, list(known), n=1, cutoff=0.7)
    return f" Did you mean {close[0]!r}?" if close else ""


class SafeArgumentParser(argparse.ArgumentParser):
    """An argument parser whose errors say what to fix but never repeat a value."""

    def error(self, message: str) -> NoReturn:
        raise ValueTraceError(f"{self._explain(message)} See: {self.prog} --help")

    def _explain(self, message: str) -> str:
        if message.startswith("unrecognized arguments"):
            for word in message.partition(":")[2].split():
                if word.startswith("-"):
                    options = [o for o in self._option_string_actions if o.startswith("--")]
                    hint = did_you_mean(word.partition("=")[0], options)
                    if hint:
                        return f"Unrecognized arguments (values omitted).{hint}"
            return "Unrecognized arguments (values omitted)."
        if message.startswith("the following arguments are required"):
            return f"These arguments are required: {message.partition(': ')[2]}."
        if "could match" in message:
            return f"That option is ambiguous; it could be {message.partition('could match ')[2]}."
        named = re.match(r"argument ([^:]+): (.*)", message, re.DOTALL)
        if named is None:
            return "Invalid arguments (values omitted)."
        name, problem = named.groups()
        action = next((a for a in self._actions if self._label(a) == name), None)
        if action is not None and action.choices and problem.startswith("invalid choice"):
            allowed = ", ".join(map(str, action.choices))
            return f"{name}: invalid choice (value omitted). Use one of: {allowed}."
        if problem.startswith("expected"):
            return f"{name}: {problem}."
        if problem.startswith(("invalid int", "invalid float")):
            return f"{name}: expected a number (value omitted)."
        return f"{name}: invalid value (value omitted)."

    @staticmethod
    def _label(action: argparse.Action) -> str:
        return "/".join(action.option_strings) or str(action.metavar or action.dest)
