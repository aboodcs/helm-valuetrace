"""
Pattern-based sensitive key detection and value redaction.

Redaction is ON by default.  Callers must explicitly pass ``redact=False``
or supply ``--no-redact`` on the CLI to disable it.
"""

from __future__ import annotations

import base64
import binascii
import copy
import re
from collections.abc import Iterable
from fnmatch import translate
from functools import lru_cache
from typing import Any

from helm_valuetrace.analysis.command_secrets import (
    env_lines,
    has_command_password,
    password_items,
)
from helm_valuetrace.models import PathKey

REDACTED = "<redacted>"

DEFAULT_SENSITIVE_PATTERNS: list[str] = [
    "*password*",
    "*passwd*",
    "*secret*",
    "*token*",
    "*api_key*",
    "*apikey*",
    "*private_key*",
    "*privatekey*",
    "*access_key*",
    "*accesskey*",
    "*secret_key*",
    "*secretkey*",
    "*signing_key*",
    "*signingkey*",
    "*encryption_key*",
    "*encryptionkey*",
    "*enc_key*",
    "*ssh_key*",
    "*sshkey*",
    "*gpg_key*",
    "*gpgkey*",
    "*pgp_key*",
    "*pgpkey*",
    "*rsa_key*",
    "*rsakey*",
    "*tls_key*",
    "*tlskey*",
    "*jwt_key*",
    "*jwtkey*",
    "*session_key*",
    "*sessionkey*",
    "*master_key*",
    "*masterkey*",
    "*license_key*",
    "*licensekey*",
    "*licence_key*",
    "*licencekey*",
    "*account_key*",
    "*accountkey*",
    "*shared_key*",
    "*sharedkey*",
    "*hmac_key*",
    "*hmackey*",
    "*credential*",
    "*credentials*",
    "*auth*",
    "*passphrase*",
    "*connectionstring*",
    "*connection_string*",
    "*connection-string*",
]

# Short names that are secret as a whole word of the key: ``pwd``, ``dbPass``, ``db_pass``,
# ``DSN``. Matched on the words of the key, so ``bypass``, ``compass`` and ``passive`` stay
# visible. ``pass`` counts only as the last word (``passThrough`` is a setting, not a secret).
_SENSITIVE_WORDS: frozenset[str] = frozenset({"pwd", "dsn", "passphrase"})
_SENSITIVE_LAST_WORDS: frozenset[str] = frozenset({"pass"})
# Secret as the last word of the value's own name (``JWT``, ``GITHUB_PAT``), not of a section
# around it: ``jwt.issuer`` is a setting.
_SENSITIVE_OWN_WORDS: frozenset[str] = frozenset({"jwt", "pat"})

# A plain ``key`` is secret only in a TLS or certificate section (``tls.key``).
_CERTIFICATE_WORDS: frozenset[str] = frozenset(
    {"tls", "ssl", "mtls", "cert", "certs", "certificate", "certificates", "x509"}
)

# The login file of a registry, whatever its content looks like.
_LOGIN_FILE_NAMES: frozenset[str] = frozenset({"dockerconfigjson", "dockercfg"})

# Names that only point at a secret (the name of a Kubernetes Secret), not hold one.
_SECRET_REFERENCE_NAMES: frozenset[str] = frozenset(
    {
        "existingsecret",
        "secretname",
        "existingsecretname",
        "secretref",
        "existingsecretref",
        "secretkeyref",
    }
)

# Names inside a longer text, at the end of a word: ``DB_PASSWORD=``, ``"token":``. Texts are
# searched in lower case, which is much faster than ignoring case; ``dbPass=`` is looked for
# in the text as it is.
_TEXT_NAMES = (
    r"(?:passwd|password|passphrase|secret|token"
    r"|(?:api|access|private|secret|account|shared|signing|encryption|master|session|licen[sc]e)"
    r"[_-]?key"
    r"|(?<![a-z])(?:pwd|pass|jwt|pat))"
)
_CAMEL_NAMES = r"(?<=[a-z])(?:Pwd|Pass|Jwt|Pat)"
# What may stand after the name without being a secret: nothing, a switch, a comment, or
# only a reference to a value that is kept elsewhere.
_NOT_A_SECRET = (
    r"(?!(?:true|false|null|nil|none|yes|no|~)(?![\w\-]))(?!\#\s)"
    r"(?!(?:\$\{\w{1,99}\}|\$\(\w{1,99}\)|\{\{[^\"'`{}]{0,199}\}\})(?:[\s\"',;&]|$))"
)
# name=value, name: value, "name": "value", <name>value
_ASSIGNED = (
    r"(?:\\?[\"'])?(?:[ \t]{0,8}(?:=>|[:=])[ \t]{0,8}|>|%3[dD])"
    rf"(?:\\?[\"'])?{_NOT_A_SECRET}[^\s\"',;&<\\]"
)

# Secrets recognised by the value itself, whatever the key is called. Every pattern starts at
# a fixed text and its repeats are bounded or cannot run over another start, so a hostile
# megabyte is still read in linear time.
_SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"://[^\s/@:]*:[^\s/@]+@"),  # scheme://user:password@
    # https://TOKEN@host, but not a short plain user name such as git@
    re.compile(r"[hH][tT]{2}[pP][sS]?://(?![a-z]{1,8}:?@)[^\s/@:?#]+:?@"),
    re.compile(r"-----BEGIN (?:[A-Z0-9]{1,16} ){0,3}PRIVATE KEY-----"),  # PEM private key
    re.compile(_CAMEL_NAMES + _ASSIGNED),
    re.compile(r"(?:AKIA|ASIA)(?<![A-Za-z0-9]....)[A-Z0-9]"),  # AWS access key id
    re.compile(r"\.eyJ(?<=[\w\-]....)[\w\-]"),  # a JSON web token
)
_SECRET_LOWER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(_TEXT_NAMES + _ASSIGNED),
    re.compile(
        r"authorization\\?[\"']?[ \t]{0,8}[:=][ \t]{0,8}\\?[\"']?(?:bearer|basic)[ \t]+[^\s$]"
    ),
    re.compile(r"[?&](?:sig|x-amz-signature)=\w"),  # signed Azure and AWS links
    re.compile(r"hooks\.slack(?:-gov)?\.com/(?:services|workflows|triggers)/\w"),
    re.compile(r"(?<![a-z0-9])(?:gh[pousr]_|github_pat_|glpat-|xox[a-z]-|xapp-)\w"),
)
# ``Bearer x`` as the whole text or in quotes, and in a sentence when x looks like a token.
_BEARER = re.compile(r"(?<![\w])bearer[ \t]{1,8}([\w.~+/\-]+=*)")
_BASIC = re.compile(r"(?<![\w])[bB]asic[ \t]{1,8}([A-Za-z0-9+/]{4,}={0,2})(?![\w])")
_AFTER_BEARER: frozenset[str] = frozenset(
    {"token", "tokens", "auth", "authentication", "authorization", "scheme", "header"}
    | {"format", "type", "realm", "only", "or", "and", "is", "not"}
)
# base64 of a text that starts with ``{"``, or with ``{`` and white space
_B64_JSON = re.compile(r"(?<![A-Za-z0-9+/_\-])(?:ey[A-DI-L]|ew[k-r0-3])[A-Za-z0-9+/_\-]{12,}")
_B64_TEXT = re.compile(r"[A-Za-z0-9+/_\-\s]{16,}={0,2}\s*")
_LOGIN_AUTH = re.compile(
    r"\bauth\\{0,3}[\"']?[ \t]{0,8}:[ \t]{0,8}\\{0,3}[\"']?([A-Za-z0-9+/]{4,}={0,2})"
)
# ``--password x`` in one text: the name must be an option, checked in _has_secret_option.
_TEXT_OPTION = re.compile(rf"{_TEXT_NAMES}[ \t]+{_NOT_A_SECRET}[^\s\-]")
_OPTION = re.compile(r"--?([A-Za-z][\w.\-]{0,127})")
_OPTION_WITH_VALUE = re.compile(r"--?([A-Za-z][\w.\-]{0,127})=(.+)", re.DOTALL)
_SWITCH_TEXTS: frozenset[str] = frozenset({"true", "false", "null", "none", "yes", "no"})

_SAFE_LEAF_WORDS: frozenset[str] = frozenset(
    {
        "author",
        "coauthor",
        "authority",
        "authorities",
        "oauth",
        "key",
        "keys",
        "monkey",
        "donkey",
        "turkey",
        "hockey",
        "keyboard",
        "turnkey",
        "keyring",
        "keynote",
        "keystone",
        "keyword",
        "keypad",
        "keyframe",
        "keyspace",
        "keyname",
        "keyformat",
        "keytype",
        "sorting",
    }
)

_SAFE_LEAF_SUFFIXES: tuple[str, ...] = (
    "count",
    "_count",
    "mode",
    "_mode",
)

# A name that ends in one of these describes a secret, it does not hold one: ``authMethod``,
# ``tokenExpiry``, ``pwdPolicy``. Kept short on purpose: when in doubt, a value is hidden.
_PROPERTY_WORDS: frozenset[str] = frozenset(
    {"type", "issuer", "method", "methods", "port", "policy", "mode", "count", "algorithm"}
    | {"length", "ttl", "timeout", "expiry", "expiration", "expires", "lifetime", "duration"}
    | {"interval", "seconds", "minutes", "hours", "days"}
)
_AUTH_WORDS: frozenset[str] = frozenset({"auth", "oauth", "authentication", "authorization"})


def is_sensitive(
    key: str,
    patterns: list[str] = DEFAULT_SENSITIVE_PATTERNS,
) -> bool:
    """Return True if *key* matches any sensitive glob pattern.

    Only the leaf segment of a dotted key is examined so that a key like
    ``image.pullSecret`` is caught by ``*secret*`` without false-positives on
    parent segments.
    """
    leaf = re.sub(r"\[[0-9]+\]", "", key.split(".")[-1])
    return _matches_name(leaf, patterns)


def _words(name: str) -> list[str]:
    """Lower-case words of a key name: ``dbPass`` -> db, pass; ``tls.key`` -> tls, key."""
    words = []
    for part in re.split(r"[^A-Za-z0-9]+", name):
        words += re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+", part)
    return [word.lower() for word in words]


def _custom_globs(patterns: list[str]) -> list[str]:
    defaults = set(DEFAULT_SENSITIVE_PATTERNS)
    return [p.lower() for p in patterns if ":" not in p[:5] and p not in defaults]


# B16: the name rules ran fnmatch for every pattern on every key of every value shown; a
# chart has few distinct key names, so the answers are cached per (name, patterns) and the
# globs are compiled once into one expression. Same answers, much less work.
@lru_cache(maxsize=64)
def _glob_expression(globs: tuple[str, ...]) -> re.Pattern[str] | None:
    return re.compile("|".join(translate(g) for g in globs)) if globs else None


@lru_cache(maxsize=64)
def _custom_expression(patterns: tuple[str, ...]) -> re.Pattern[str] | None:
    return _glob_expression(tuple(_custom_globs(list(patterns))))


@lru_cache(maxsize=64)
def _default_expression(patterns: tuple[str, ...]) -> re.Pattern[str] | None:
    return _glob_expression(tuple(p.lower() for p in patterns if p in DEFAULT_SENSITIVE_PATTERNS))


def _matches_custom(name: str, patterns: list[str]) -> bool:
    """A user's own --redact-pattern; it wins over every exception below."""
    expression = _custom_expression(tuple(patterns))
    return bool(expression and expression.match(name.lower()))


def _matches_default(name: str, patterns: list[str]) -> bool:
    """The built-in name rules (globs, words), without the user's own patterns."""
    return _default_name_hit(name, tuple(patterns))


@lru_cache(maxsize=65536)
def _default_name_hit(name: str, patterns: tuple[str, ...], section: bool = False) -> bool:
    """*section* is True for a name with values below it: ``tokenPolicy`` is a setting, but
    what somebody puts below ``tokenPolicy`` can be anything."""
    lower = name.lower()
    if lower.replace("_", "").replace("-", "") in _SECRET_REFERENCE_NAMES:
        return False
    if re.sub(r"[^a-z0-9]", "", lower) in _LOGIN_FILE_NAMES:
        return True
    if lower in _SAFE_LEAF_WORDS or ("." not in lower and lower.endswith(_SAFE_LEAF_SUFFIXES)):
        return False
    words = _words(name)
    if not section and _is_property(words):
        return False
    expression = _default_expression(patterns)
    if expression and expression.match(lower):
        return True
    if any(word in _SENSITIVE_WORDS for word in words):
        return True
    if "-" in lower and expression and expression.match(lower.replace("-", "_")):
        return True  # api-key is api_key
    if words and words[-1] in _SENSITIVE_LAST_WORDS:
        return True
    return any(
        word == "key" and index and words[index - 1] in _CERTIFICATE_WORDS
        for index, word in enumerate(words)
    )


def _is_property(words: list[str]) -> bool:
    """``tokenExpiry``, ``tlsKeyName``, ``maxTokens``: about a secret, not a secret."""
    if len(words) < 2:
        return False
    return (
        words[-1] in _PROPERTY_WORDS
        or (words[-1] == "name" and words[-2] in ("key", "secret"))
        or (words[-1] == "tokens" and words[0] in ("max", "min"))
    )


@lru_cache(maxsize=4096)
def _is_auth_section(name: str, patterns: tuple[str, ...]) -> bool:
    """A section that is only named after authentication, like ``authentication``, ``oauth2``."""
    others = tuple(p for p in patterns if p != "*auth*")
    return bool(_AUTH_WORDS & set(_words(name))) and not _default_name_hit(name, others)


def _matches_name(leaf: str, patterns: list[str]) -> bool:
    """Match one complete mapping-key name, without interpreting its punctuation."""
    return _matches_custom(leaf, patterns) or _matches_default(leaf, patterns) or _is_own_word(leaf)


@lru_cache(maxsize=65536)
def _is_own_word(name: str) -> bool:
    return (_words(name) or [""])[-1] in _SENSITIVE_OWN_WORDS


def is_secret_name(name: str, patterns: list[str] = DEFAULT_SENSITIVE_PATTERNS) -> bool:
    """True when a key name, or the text of an ``env`` entry's ``name``, is secret."""
    return _matches_name(name, patterns)


def looks_like_secret(value: Any) -> bool:
    """True for a text that shows a secret whatever its key: a URL with ``user:password@``,
    a PEM private key, ``password=...`` or ``--token ...`` inside it, or a well-known token."""
    return isinstance(value, str) and (_shows_secret(value) or _encodes_secret(value))


def _shows_secret(value: str) -> bool:
    lower = value.lower()
    return (
        any(p.search(value) for p in _SECRET_VALUE_PATTERNS)
        or any(p.search(lower) for p in _SECRET_LOWER_PATTERNS)
        or _is_secret_option(value)
        or _has_secret_option(lower)
        or has_command_password(value)
        or any(is_secret_name(name) for name in env_lines(value))
        or _has_bearer(value, lower)
        or any(":" in _decoded(m[1]) for m in _BASIC.finditer(value))
        or any(":" in _decoded(m[1]) for m in _LOGIN_AUTH.finditer(value))
    )


def _has_bearer(text: str, lower: str) -> bool:
    for match in _BEARER.finditer(lower):
        word = match[1].strip(".")
        if word in _AFTER_BEARER or not word:
            continue
        before, after = (
            lower[max(0, match.start() - 1) : match.start()],
            lower[match.end() : match.end() + 1],
        )
        if before in ("", '"', "'") and after in ("", '"', "'", "\\", "\n"):
            return True
        if len(word) >= 8 and any(c.isdigit() for c in word):
            return True
        if len(word) >= 20 and "-" not in word:
            return True
    return False


def _decoded(text: str) -> str:
    """The text in base64 (also without padding, or the kind for URLs), or nothing."""
    text = text.rstrip("=").translate(str.maketrans("-_", "+/"))
    text = text[: len(text) - (len(text) % 4 == 1)]
    try:
        return base64.b64decode(text + "=" * (-len(text) % 4)).decode("utf-8", "replace")
    except (binascii.Error, ValueError):
        return ""


def _encodes_secret(value: str) -> bool:
    """A login file or another text with a secret, in base64."""
    if _B64_TEXT.fullmatch(value):
        plain = _decoded("".join(value.split()))
        # not text: a picture, a hash or a certificate that only happens to be base64
        return "\ufffd" not in plain[:-1] and _shows_secret(plain)
    return any(_shows_secret(_decoded(m.group())) for m in _B64_JSON.finditer(value))


def _is_secret_option(text: str) -> bool:
    """``--redis-auth=x``: one command argument with a secret name."""
    match = _OPTION_WITH_VALUE.fullmatch(text)
    if match is None or match[2].strip("\"' ").lower() in {"", *_SWITCH_TEXTS}:
        return False
    return is_secret_name(match[1])


def _has_secret_option(text: str) -> bool:
    """``run --password x``: the word that holds the name starts with a dash."""
    for match in _TEXT_OPTION.finditer(text):
        before = text[max(0, match.start() - 64) : match.start()]
        word = re.split(r"[\s\"',\[]", before)[-1]
        if word.startswith("-"):
            return True
    return False


def hides_next_item(item: Any, following: Any, patterns: list[str] | None = None) -> bool:
    """True for ``--password`` in a list of arguments, when *following* is its value."""
    if not isinstance(item, str) or isinstance(following, (bool, dict, list)):
        return False
    match = _OPTION.fullmatch(item)
    if match is None or following is None:
        return False
    text = str(following)
    if text.startswith("--") or text.lower() in {"", *_SWITCH_TEXTS}:
        return False
    return is_secret_name(match[1], patterns or DEFAULT_SENSITIVE_PATTERNS)


def secret_items(
    items: list[Any], patterns: list[str] | None = None, command: Any = None
) -> set[int]:
    """The places in a list whose value is secret because of the items before it, or of the
    program in ``command`` next to ``args``."""
    found = password_items(items, command)
    found.update(
        i for i in range(1, len(items)) if hides_next_item(items[i - 1], items[i], patterns)
    )
    return found


_COMMAND_KEYS = ("command", "cmd", "entrypoint")
_ARGUMENT_KEYS = ("args", "arguments", "extraArgs")


def command_before(entry: dict[Any, Any], key: Any) -> Any:
    """What ``command`` says, for the ``args`` in the same section."""
    if key not in _ARGUMENT_KEYS:
        return None
    return next((entry[name] for name in _COMMAND_KEYS if entry.get(name)), None)


def is_secret_entry(entry: Iterable[tuple[Any, Any]], patterns: list[str] | None = None) -> bool:
    """True for ``{name: DB_PASSWORD, value: x}`` (or ``key:``): its ``value`` is secret."""
    return any(
        field in ("name", "key")
        and isinstance(text, str)
        and is_secret_name(text, patterns or DEFAULT_SENSITIVE_PATTERNS)
        for field, text in entry
    )


def _path_hits_name_rule(path: PathKey, patterns: list[str]) -> bool:
    """A default name rule matches some segment (or ``key`` under a TLS section)."""
    previous = ""
    globs = tuple(patterns)
    own = next((at for at in range(len(path) - 1, -1, -1) if isinstance(path[at], str)), 0)
    for at, segment in enumerate(path):
        if isinstance(segment, str):
            if _default_name_hit(segment, globs, section=at < own):
                # ``authentication.type`` is a setting; ``authentication.other`` may be secret.
                section = at < len(path) - 1 and _is_auth_section(segment, globs)
                if not (section and (_words(str(path[own])) or [""])[-1] in _PROPERTY_WORDS):
                    return True
            if segment.lower() in ("key", "keys") and _is_key_of_secrets(previous, globs):
                return True
            previous = segment
    return False


def _is_key_of_secrets(section: str, patterns: tuple[str, ...]) -> bool:
    """``tls.key``, and ``jwt.key`` like ``jwtKey``."""
    if section.lower() in _CERTIFICATE_WORDS:
        return True
    if section.lower().replace("_", "").replace("-", "") in _SECRET_REFERENCE_NAMES:
        return False  # ``secretKeyRef.key``: which key of a Kubernetes Secret
    return bool(section) and _default_name_hit(section + "_key", patterns)


def _leaf_is_reference(path: PathKey) -> bool:
    leaf = next((s for s in reversed(path) if isinstance(s, str)), "")
    return leaf.lower().replace("_", "").replace("-", "") in _SECRET_REFERENCE_NAMES


def context_patterns(*trees: tuple[PathKey, Any], patterns: list[str] | None = None) -> list[str]:
    """Redaction entries for values that are secret because of their neighbours.

    An ``env``-style entry ``{name: DB_PASSWORD, value: x}`` hides ``value`` because of the
    text of ``name``, and the item after ``--password`` in a list of arguments is hidden
    too. Each tree is ``(path, value)``; pass the final values and every
    assignment, so a partial path such as ``env[0].value`` is hidden too. The entries are
    added to the redaction patterns (``ctx:`` + path).
    """
    from helm_valuetrace.models import canonical_path_text

    found: set[str] = set()

    def hide(path: PathKey) -> None:
        text = canonical_path_text(path)
        if text:
            found.add("ctx:" + text)

    def walk(path: PathKey, value: Any, command: Any = None) -> None:
        if isinstance(value, dict):
            if "value" in value and is_secret_entry(value.items(), patterns):
                hide((*path, "value"))
            for key, child in value.items():
                walk((*path, key), child, command_before(value, key))
        elif isinstance(value, list):
            for index in secret_items(value, patterns, command):
                hide((*path, index))
            for index, child in enumerate(value):
                walk((*path, index), child)
        elif command and isinstance(value, str) and has_command_password(value, command):
            hide(path)

    for path, value in trees:
        walk(tuple(path), value)
    return sorted(found)


def redaction_path(key: str | PathKey) -> PathKey:
    """Resolve escaped path syntax without confusing literal keys with containers."""
    if isinstance(key, tuple):
        return key
    from helm_valuetrace.exceptions import ValueTraceError
    from helm_valuetrace.parsers.set_parser import _parse_key_path

    try:
        return _parse_key_path(key)
    except ValueTraceError:
        return (key,)


def redact_value(
    value: Any,
    key: str | PathKey,
    patterns: list[str] = DEFAULT_SENSITIVE_PATTERNS,
) -> Any:
    """Return *value* with every secret part replaced by *REDACTED*.

    Explicit choices win: a ``--redact-path`` (``path:``) or one of the user's own
    ``--redact-pattern`` globs hides the value whatever it is. The built-in rules hide by
    key name, by an ``env`` entry's ``name`` (``ctx:`` entries and the mapping itself) and
    by the value (a URL with a password, a private key, a connection-string password).
    They never hide a boolean, nor a name that only refers to a secret (``existingSecret``).
    """
    path = redaction_path(key)
    if any(path[: len(p)] == p for p in _prefixed_paths(patterns, "path:")):
        return REDACTED
    if any(_matches_custom(s, patterns) for s in path if isinstance(s, str)):
        return REDACTED
    return _redact_default(value, path, patterns)


def _prefixed_paths(patterns: list[str], prefix: str) -> tuple[PathKey, ...]:
    return _prefixed_paths_cached(tuple(patterns), prefix)


@lru_cache(maxsize=64)
def _prefixed_paths_cached(patterns: tuple[str, ...], prefix: str) -> tuple[PathKey, ...]:
    return tuple(redaction_path(p[len(prefix) :]) for p in patterns if p.startswith(prefix))


def _redact_default(value: Any, path: PathKey, patterns: list[str]) -> Any:
    own = next((s for s in reversed(path) if isinstance(s, str)), "")
    named = (not isinstance(value, dict) and _is_own_word(own)) or any(
        path[: len(p)] == p for p in _prefixed_paths(patterns, "ctx:")
    )
    named = named or _path_hits_name_rule(path, patterns)
    if named and not isinstance(value, bool) and not _leaf_is_reference(path):
        # A whole mapping under a secret name is hidden: its keys can be data too. Only
        # ``authentication`` and the like stay open when they hold a plain setting.
        if isinstance(value, dict) and _has_plain_setting(value, path, patterns):
            return {k: redact_value(v, (*path, k), patterns) for k, v in value.items()}
        return REDACTED
    if looks_like_secret(value):
        return REDACTED
    if isinstance(value, dict):
        env_secret = "value" in value and is_secret_entry(value.items(), patterns)
        result = {}
        for child_key, child in value.items():
            child_path = (*path, child_key)
            if env_secret and child_key == "value" and not isinstance(child, bool):
                result[child_key] = REDACTED
            else:
                command = command_before(value, child_key)
                result[child_key] = _redact_arguments(child, child_path, patterns, command)
        return result
    if isinstance(value, list):
        return _redact_items(value, path, patterns, None)
    return value


def _redact_arguments(value: Any, path: PathKey, patterns: list[str], command: Any) -> Any:
    if command and isinstance(value, str) and has_command_password(value, command):
        return REDACTED
    shown = redact_value(value, path, patterns)
    if command and isinstance(value, list) and isinstance(shown, list):
        return _redact_items(value, path, patterns, command)
    return shown


def _redact_items(value: list[Any], path: PathKey, patterns: list[str], command: Any) -> list[Any]:
    hidden = secret_items(value, patterns, command)
    return [
        REDACTED if i in hidden else redact_value(v, (*path, i), patterns)
        for i, v in enumerate(value)
    ]


def _has_plain_setting(value: dict[Any, Any], path: PathKey, patterns: list[str]) -> bool:
    """True when the section is hidden, but one of the settings below it is not."""
    if any(path[: len(p)] == p for p in _prefixed_paths(patterns, "ctx:")):
        return False
    for key, child in value.items():
        child_path = (*path, key)
        if isinstance(child, dict):
            if _has_plain_setting(child, child_path, patterns):
                return True
        elif (
            not isinstance(child, (bool, list))
            and not _path_hits_name_rule(child_path, patterns)
            and redact_value(child, child_path, patterns) != REDACTED
        ):
            return True
    return False


def with_context(patterns: list[str], result: Any) -> list[str]:
    """*patterns* plus the ``ctx:`` entries found in a trace result's values and history."""
    trees: list[tuple[PathKey, Any]] = [((), result.values)]
    sources: dict[str, dict[Any, Any]] = {}
    for path, assignments in getattr(result, "history", {}).items():
        for assignment in assignments:
            trees.append((path, assignment.value))
            node = sources.setdefault(assignment.source, {})
            for part in path[:-1]:
                child = node.get(part)
                node = child if isinstance(child, dict) else node.setdefault(part, {})
                if not isinstance(node, dict):
                    break
            else:
                if path:
                    node.setdefault(path[-1], copy.deepcopy(assignment.value))
    # The history keeps single values. Each file is put together again, because a secret in
    # a list is known only by the arguments before it, also when --set changed one of them.
    trees.extend(((), _with_lists(tree)) for tree in sources.values())
    return [*patterns, *context_patterns(*trees, patterns=patterns)]


def _with_lists(node: Any) -> Any:
    """Mappings with only numbers as keys are the lists they came from."""
    if not isinstance(node, dict):
        return node
    if node and all(isinstance(key, int) and not isinstance(key, bool) for key in node):
        size = max(node) + 1
        if size <= 2 * len(node) + 16:
            return [_with_lists(node.get(index)) for index in range(size)]
    return {key: _with_lists(child) for key, child in node.items()}
