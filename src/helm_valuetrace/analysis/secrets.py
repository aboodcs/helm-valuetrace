"""
Pattern-based sensitive key detection and value redaction.

Redaction is ON by default.  Callers must explicitly pass ``redact=False``
or supply ``--no-redact`` on the CLI to disable it.
"""

from __future__ import annotations

import re
from fnmatch import translate
from functools import lru_cache
from typing import Any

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

# A plain ``key`` is secret only in a TLS or certificate section (``tls.key``).
_CERTIFICATE_WORDS: frozenset[str] = frozenset(
    {"tls", "ssl", "mtls", "cert", "certs", "certificate", "certificates", "x509"}
)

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

# Secrets recognised by the value itself, whatever the key is called.
_SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # scheme://user:password@ (bounded, so a megabyte value is still read in linear time)
    re.compile(r"[A-Za-z][A-Za-z0-9+.\-]{0,31}://[^\s/@:]{0,256}:[^\s/@]{1,256}@"),
    re.compile(r"-----BEGIN (?:[A-Z0-9]{1,16} ){0,3}PRIVATE KEY-----"),  # PEM private key
    re.compile(r"(?i)(?:^|[;\s])(?:password|pwd)\s*=\s*[^;\s]"),  # Password=... in a DSN
)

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
def _default_name_hit(name: str, patterns: tuple[str, ...]) -> bool:
    lower = name.lower()
    if lower.replace("_", "").replace("-", "") in _SECRET_REFERENCE_NAMES:
        return False
    if lower in _SAFE_LEAF_WORDS or ("." not in lower and lower.endswith(_SAFE_LEAF_SUFFIXES)):
        return False
    expression = _default_expression(patterns)
    if expression and expression.match(lower):
        return True
    words = _words(name)
    if any(word in _SENSITIVE_WORDS for word in words):
        return True
    if words and words[-1] in _SENSITIVE_LAST_WORDS:
        return True
    return any(
        word == "key" and index and words[index - 1] in _CERTIFICATE_WORDS
        for index, word in enumerate(words)
    )


def _matches_name(leaf: str, patterns: list[str]) -> bool:
    """Match one complete mapping-key name, without interpreting its punctuation."""
    return _matches_custom(leaf, patterns) or _matches_default(leaf, patterns)


def is_secret_name(name: str, patterns: list[str] = DEFAULT_SENSITIVE_PATTERNS) -> bool:
    """True when a key name, or the text of an ``env`` entry's ``name``, is secret."""
    return _matches_name(name, patterns)


def looks_like_secret(value: Any) -> bool:
    """True for a value that is a secret whatever its key: a URL with ``user:password@``,
    a PEM private key, or ``Password=`` in a connection string."""
    return isinstance(value, str) and any(p.search(value) for p in _SECRET_VALUE_PATTERNS)


def _path_hits_name_rule(path: PathKey, patterns: list[str]) -> bool:
    """A default name rule matches some segment (or ``key`` under a TLS section)."""
    previous = ""
    for segment in path:
        if isinstance(segment, str):
            if _matches_default(segment, patterns):
                return True
            if segment.lower() == "key" and previous.lower() in _CERTIFICATE_WORDS:
                return True
            previous = segment
    return False


def _leaf_is_reference(path: PathKey) -> bool:
    leaf = next((s for s in reversed(path) if isinstance(s, str)), "")
    return leaf.lower().replace("_", "").replace("-", "") in _SECRET_REFERENCE_NAMES


def context_patterns(*trees: tuple[PathKey, Any]) -> list[str]:
    """Redaction entries for values that are secret because of their neighbours.

    An ``env``-style entry ``{name: DB_PASSWORD, value: x}`` hides ``value`` because of the
    text of ``name``. Each tree is ``(path, value)``; pass the final values and every
    assignment, so a partial path such as ``env[0].value`` is hidden too. The entries are
    added to the redaction patterns (``ctx:`` + path).
    """
    from helm_valuetrace.models import canonical_path_text

    found: set[str] = set()

    def walk(path: PathKey, value: Any) -> None:
        if isinstance(value, dict):
            name = value.get("name")
            if "value" in value and isinstance(name, str) and is_secret_name(name):
                text = canonical_path_text((*path, "value"))
                if text:
                    found.add("ctx:" + text)
            for key, child in value.items():
                walk((*path, key), child)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                walk((*path, index), child)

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
    named = _path_hits_name_rule(path, patterns) or any(
        path[: len(p)] == p for p in _prefixed_paths(patterns, "ctx:")
    )
    if named and not isinstance(value, bool) and not _leaf_is_reference(path):
        # A whole mapping under a secret name is hidden: its keys can be data too.
        return REDACTED
    if looks_like_secret(value):
        return REDACTED
    if isinstance(value, dict):
        name = value.get("name")
        env_secret = "value" in value and isinstance(name, str) and is_secret_name(name, patterns)
        result = {}
        for child_key, child in value.items():
            child_path = (*path, child_key)
            if env_secret and child_key == "value" and not isinstance(child, (bool, dict, list)):
                result[child_key] = REDACTED
            else:
                result[child_key] = redact_value(child, child_path, patterns)
        return result
    if isinstance(value, list):
        return [redact_value(v, (*path, i), patterns) for i, v in enumerate(value)]
    return value


def with_context(patterns: list[str], result: Any) -> list[str]:
    """*patterns* plus the ``ctx:`` entries found in a trace result's values and history."""
    trees: list[tuple[PathKey, Any]] = [((), result.values)]
    for path, assignments in getattr(result, "history", {}).items():
        trees.extend((path, assignment.value) for assignment in assignments)
    return [*patterns, *context_patterns(*trees)]
