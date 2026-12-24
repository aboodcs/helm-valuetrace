"""Passwords that a command line gives without a name: ``mysql -pX``, ``curl -u me:X``.

The option alone says nothing (``mkdir -p dir``, ``docker run -p 8080:80``), so it counts
only after a program that is known to take a password there. The program can stand in the
same text, in the same list of arguments, or in ``command:`` next to ``args:``. Text is read
word by word, once, so the time grows with its length only.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class _Program:
    letter: str  # the short option
    separate: bool = True  # the password may be the next word: ``-p X``
    pair: bool = False  # the option takes ``user:password``
    after: str = ""  # only after this word: ``docker login``
    first: bool = False  # another command follows its options: ``sshpass -p X ssh -p 22``


_MYSQL = _Program("p", separate=False)  # ``mysql -p db`` asks for the password
_MONGO = _Program("p")
_LOGIN = _Program("p", after="login")
_LDAP = _Program("w")
_CURL = _Program("u", pair=True)
_HTTPIE = _Program("a", pair=True)
_MYSQL_TOOLS = ("", "dump", "admin", "check", "import", "show", "slap", "sh", "pump")
_PROGRAMS: dict[str, _Program] = {
    **{"mysql" + tool: _MYSQL for tool in _MYSQL_TOOLS},
    **{"mariadb" + tool: _MYSQL for tool in ("", "-dump", "-admin", "-check", "-import", "-show")},
    **dict.fromkeys(("mongo", "mongosh", "mongodump", "mongorestore"), _MONGO),
    **dict.fromkeys(("mongoexport", "mongoimport", "cqlsh"), _MONGO),
    **dict.fromkeys(("docker", "podman", "nerdctl", "buildah", "skopeo"), _LOGIN),
    **dict.fromkeys(("helm", "oras", "crane"), _LOGIN),
    **dict.fromkeys(("ldapsearch", "ldapadd", "ldapmodify", "ldapdelete", "ldapwhoami"), _LDAP),
    **dict.fromkeys(("http", "https", "xh"), _HTTPIE),
    "redis-cli": _Program("a"),
    "sshpass": _Program("p", first=True),
    "curl": _CURL,
}
# One of these stands in every text that can matter; looking for them is very fast.
_HINTS = ("mysql", "mariadb", "mongo", "cqlsh", "login", "ldap", "http ", "https ", "xh ")
_HINTS += ("redis-cli", "sshpass", "curl")
_CURL_LONG = ("--user", "--proxy-user")
# curl's short options without a value; they can stand before the u: ``-sSfu me:X``
_CURL_SHORT = re.compile(r"-[a-zA-Z0-9#]{0,20}?[uU](?P<value>.*)", re.DOTALL)
_CURL_SWITCHES = frozenset("sSfLkvigGNnqjJaIlOR#0123456")

_BREAKS = frozenset(";|&\n")
_NAME_START = re.compile(r"[/\\(=`]")
_WORD = re.compile(r"[;|&\n]|[^\s;|&]+")
_EXEC_COMMA = re.compile(r"[\"'][ \t]{0,8},[ \t]{0,8}[\"']")
_PORTS = re.compile(r"(?:[\d.]{1,15}:)?\d{1,5}:\d{1,5}(?:/\w{1,4})?")
_REFERENCE = re.compile(r"\$\{[^}]{0,200}\}|\$\(\w{1,128}\)|\$\w{1,128}|<[\w\- ]{1,64}>|%\w{1,64}%")
_TEMPLATE = re.compile(r"\{\{[^{}]{0,200}\}\}")
_EDGE = "\"'`()[]{},"  # around a word
_QUOTES = "\"'[],"  # around a value: ``${X}`` keeps its braces


def _is_password(text: str) -> bool:
    """False for nothing, ``$PASSWORD``, ``$(cat file)`` and a port mapping."""
    text = text.strip(_QUOTES)
    if not text or text.startswith(("$(", "`")) or _PORTS.fullmatch(text):
        return False
    return bool(_REFERENCE.sub("", text).strip("*"))


def _is_pair(text: str) -> bool:
    """``user:X``; a long name with nothing after the colon is a token."""
    user, colon, password = text.strip(_QUOTES).partition(":")
    if user.startswith("${") and "}" not in user:  # ``${USER:-me}:X``
        user, colon, password = text.rpartition(":")
    if not colon:
        return False
    return _is_password(password) if password else len(_REFERENCE.sub("", user)) >= 16


class _Reader:
    """Reads the words of one command line; says for each whether it holds a password."""

    def __init__(self) -> None:
        self.program: _Program | None = None
        self.ready = False  # the word in ``after`` was seen, if the program needs one
        self.waiting = False  # the next word is the password

    def reset(self) -> None:
        self.program, self.ready, self.waiting = None, False, False

    def read(self, word: str) -> bool:
        program = self.program
        if program is None and word.isalnum() and word.lower() not in _PROGRAMS:
            return False  # by far the most words
        if self.waiting and program is not None:
            self.waiting = False
            return _is_pair(word) if program.pair else _is_password(word)
        bare = word.strip(_EDGE + "$=")
        if bare == "--":
            self.reset()
            return False
        if not bare.startswith("-"):
            name = bare.lower()
            if name not in _PROGRAMS:  # ``/usr/bin/mysql``, ``$(mysql``
                name = _NAME_START.split(name[-160:])[-1]
            if name in _PROGRAMS:
                self.program = _PROGRAMS[name]
                self.ready = not self.program.after
            elif program is not None and program.after and name == program.after:
                self.ready = True
            elif program is not None and program.first:
                self.reset()
            return False
        return program is not None and self.ready and self._option(word.lstrip(_EDGE), program)

    def _option(self, word: str, program: _Program) -> bool:
        if program is _CURL:
            if word in ("-u", "-U"):
                self.waiting = True
                return False
            name, equals, value = word.partition("=")
            if name.rstrip(_EDGE) in _CURL_LONG:
                self.waiting = not equals
                return bool(equals) and _is_pair(value)
            found = _CURL_SHORT.fullmatch(word)
            if word.startswith("--") or found is None:
                return False
            if not set(word[1 : found.start("value") - 1]) <= _CURL_SWITCHES:
                return False
            value = found["value"]
        elif word.startswith("-" + program.letter):
            value = word[2:]
        else:
            return False
        if value.strip(_EDGE):
            return _is_pair(value) if program.pair else _is_password(value)
        self.waiting = program.separate and not value
        return False


def _words(text: str) -> Iterable[str]:
    text = text.replace('\\"', '"').replace("\\\r\n", " ").replace("\\\n", " ")
    if "{{" in text:
        text = _TEMPLATE.sub("$T", text)
    # the list form of a Dockerfile: ["mysql", "-pX"]
    return _WORD.findall(_EXEC_COMMA.sub(" ", text))


def _read_text(reader: _Reader, text: str) -> bool:
    for word in _words(text):
        if word in _BREAKS:
            reader.reset()
        elif reader.read(word):
            return True
    return False


def has_command_password(text: str, command: Any = None) -> bool:
    """True when *text* holds a command line with a password. *command* is what stands
    before it, for ``args: -h db -pX`` next to ``command: mysql``."""
    if command is None:
        lower = text.lower()
        if not any(hint in lower for hint in _HINTS):
            return False
    return _read_text(_after(command), text)


def _after(command: Any) -> _Reader:
    reader = _Reader()
    for item in command if isinstance(command, list) else [command]:
        if isinstance(item, str):
            _read_text(reader, item)
    return reader


def password_items(items: list[Any], command: Any = None) -> set[int]:
    """The places in a list of arguments that hold a password."""
    reader = _after(command)
    found = set()
    for index, item in enumerate(items):
        if isinstance(item, (dict, list, bool)) or item is None:
            reader.waiting = False
        elif reader.read(str(item)):
            found.add(index)
    return found


_ENV_LINE = re.compile(
    r"(?:^|\n|;)[ \t#>\-]{0,20}(?:env|setenv)[ \t]{1,8}"
    r"([\w.\-]{1,128})[ \t]{1,8}(\S)([^\s\"']{0,200})",
    re.IGNORECASE,
)


def env_lines(text: str) -> Iterable[str]:
    """The names in ``ENV NAME value`` lines (Dockerfile, csh) that have a real value."""
    for match in _ENV_LINE.finditer(text):
        if _is_password(match[2] + match[3]):
            yield match[1]
