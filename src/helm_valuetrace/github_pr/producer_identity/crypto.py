"""RS256 only. Key configuration and provider are independent from JWT input.

No discovery, HTTP, environment lookup, algorithm negotiation or key URLs.
cryptography is an externally provisioned requirement of the trusted verifier;
imports remain optional for ordinary CLI/analysis use. No insecure fallback exists.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from typing import Protocol

from .errors import check, sanitized

GITHUB_ISSUER = "https://token.actions.githubusercontent.com"


def digest(value):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def integer(value, minimum=1, maximum=2**63 - 1):
    return type(value) is int and minimum <= value <= maximum


def text_value(value, maximum=1024):
    return (
        type(value) is str and 0 < len(value) <= maximum and all(33 <= ord(c) <= 126 for c in value)
    )


def now_seconds(clock):
    value = clock()
    check(type(value) in (int, float) and math.isfinite(value) and 0 < value < 2**53)
    return int(value)


@dataclass(frozen=True)
class KeyPin:
    kid: str
    spki_sha256: str
    not_before: int
    not_after: int
    algorithm: str = "RS256"
    key_type: str = "RSA"

    def validate(self):
        check(text_value(self.kid, 128) and digest(self.spki_sha256))
        check(integer(self.not_before) and integer(self.not_after))
        check(self.not_before < self.not_after and self.algorithm == "RS256")
        check(self.key_type == "RSA")


@dataclass(frozen=True)
class TrustedKeyPolicy:
    issuer: str
    pins: tuple[KeyPin, ...]
    max_cache_seconds: int = 300

    def validate(self):
        check(text_value(self.issuer) and type(self.pins) is tuple and 1 <= len(self.pins) <= 8)
        for pin in self.pins:
            check(type(pin) is KeyPin)
            pin.validate()
        check(len({p.kid for p in self.pins}) == len(self.pins))
        check(len({p.spki_sha256 for p in self.pins}) == len(self.pins))
        check(integer(self.max_cache_seconds, 1, 3600))


@dataclass(frozen=True)
class TrustedSigningKey:
    issuer: str
    kid: str
    spki_der: bytes = field(repr=False)
    fetched_at: int
    cache_expires_at: int
    algorithm: str = "RS256"
    key_type: str = "RSA"


class TrustedKeyProvider(Protocol):
    def lookup(self, issuer: str, kid: str) -> TrustedSigningKey:
        """Return approved issuer-bound material. Enforce I/O deadlines externally.

        Retrieval/caching/TLS/rotation are trusted host duties, never driven by
        jku/jwk/x5u. Lookup misses and outages must fail closed.
        """
        ...


class PinnedKeyProvider:
    """Offline provider with no refresh/network behavior; host replaces expired snapshots."""

    @sanitized
    def __init__(self, keys: tuple[TrustedSigningKey, ...]):
        check(type(keys) is tuple and 1 <= len(keys) <= 8)
        check(all(type(key) is TrustedSigningKey for key in keys))
        check(len({(key.issuer, key.kid) for key in keys}) == len(keys))
        self.__keys = {(key.issuer, key.kid): key for key in keys}

    def __repr__(self):
        return "<pinned trusted signing-key provider>"

    @sanitized
    def lookup(self, issuer, kid):
        key = self.__keys.get((issuer, kid))
        check(key is not None, "KEY_UNAVAILABLE")
        return key


def _backend():
    available = False
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa

        available = True
    except (ImportError, OSError):
        pass
    check(available, "CRYPTO_UNAVAILABLE")
    return hashes, serialization, padding, rsa


def _pairs(items):
    result = {}
    for key, value in items:
        check(key not in result, "INVALID_TOKEN")
        result[key] = value
    return result


def _json(raw):
    def constant(_value):
        check(False, "INVALID_TOKEN")

    # Small input, bounded nesting, duplicate keys and NaN are rejected.
    depth = 0
    quoted = escaped = False
    for c in raw.decode("utf-8"):
        if quoted:
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                quoted = False
        elif c == '"':
            quoted = True
        elif c in "[{":
            depth += 1
            check(depth <= 8, "INVALID_TOKEN")
        elif c in "]}":
            depth -= 1
    value = json.loads(raw, object_pairs_hook=_pairs, parse_constant=constant)
    check(type(value) is dict, "INVALID_TOKEN")
    return value


def _decode(segment, maximum):
    check(type(segment) is str and 0 < len(segment) <= maximum, "INVALID_TOKEN")
    check(re.fullmatch(r"[A-Za-z0-9_-]+", segment), "INVALID_TOKEN")
    raw = base64.b64decode(segment + "=" * (-len(segment) % 4), altchars=b"-_", validate=True)
    check(base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") == segment, "INVALID_TOKEN")
    return raw


class JWTSignatureVerifier:
    @sanitized
    def __init__(self, *, policy: TrustedKeyPolicy, keys: TrustedKeyProvider | None, clock):
        check(type(policy) is TrustedKeyPolicy)
        policy.validate()
        self.policy, self.keys, self.clock = policy, keys, clock

    def __repr__(self):
        return "<trusted RS256 signature verifier>"

    @sanitized
    def trusted_key(self, kid):
        now = now_seconds(self.clock)
        pin = next((p for p in self.policy.pins if p.kid == kid), None)
        check(pin is not None and pin.not_before <= now < pin.not_after, "UNAPPROVED_KEY")
        check(self.keys is not None, "KEY_UNAVAILABLE")
        key = None
        with contextlib.suppress(Exception):
            key = self.keys.lookup(self.policy.issuer, kid)
        check(type(key) is TrustedSigningKey, "KEY_UNAVAILABLE")
        check(
            key.issuer == self.policy.issuer
            and key.kid == pin.kid
            and key.algorithm == pin.algorithm
            and key.key_type == pin.key_type
            and type(key.spki_der) is bytes
            and 256 <= len(key.spki_der) <= 2048
            and hashlib.sha256(key.spki_der).hexdigest() == pin.spki_sha256
            and integer(key.fetched_at)
            and integer(key.cache_expires_at)
            and key.fetched_at <= now < key.cache_expires_at
            and 0 < key.cache_expires_at - key.fetched_at <= self.policy.max_cache_seconds,
            "UNAPPROVED_KEY",
        )
        hashes, serialization, padding, rsa = _backend()
        public = serialization.load_der_public_key(key.spki_der)
        check(isinstance(public, rsa.RSAPublicKey), "UNAPPROVED_KEY")
        check(
            2048 <= public.key_size <= 4096 and public.public_numbers().e == 65537, "UNAPPROVED_KEY"
        )
        check(
            public.public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            == key.spki_der,
            "UNAPPROVED_KEY",
        )
        return public, hashes, padding

    @sanitized
    def verify(self, token, *, typ):
        # Accept only opaque Secret capabilities; repr/JSON cannot expose bearer input.
        from helm_valuetrace.github_pr.secrets import Secret

        check(type(token) is Secret, "INVALID_TOKEN")
        raw = token._authorization_value()
        check(len(raw) <= 24 * 1024, "INVALID_TOKEN")
        parts = raw.split(".")
        check(len(parts) == 3, "INVALID_TOKEN")
        header = _json(_decode(parts[0], 2048))
        check(set(header) <= {"alg", "kid", "typ", "x5t"}, "INVALID_TOKEN")
        check(header.get("alg") == "RS256" and header.get("typ") == typ, "INVALID_TOKEN")
        check(text_value(header.get("kid"), 128), "INVALID_TOKEN")
        if "x5t" in header:
            check(
                type(header["x5t"]) is str and re.fullmatch(r"[A-Za-z0-9_-]{27}", header["x5t"]),
                "INVALID_TOKEN",
            )
        public, hashes, padding = self.trusted_key(header["kid"])
        signature = _decode(parts[2], 1024)
        check(len(signature) == public.key_size // 8, "INVALID_SIGNATURE")
        valid = False
        try:
            public.verify(
                signature,
                (parts[0] + "." + parts[1]).encode("ascii"),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
            valid = True
        except Exception:
            pass
        check(valid, "INVALID_SIGNATURE")
        # Payload JSON is decoded only AFTER real signature verification.
        claims = _json(_decode(parts[1], 20 * 1024))
        return claims, header["kid"], hashlib.sha256(raw.encode("ascii")).hexdigest()
