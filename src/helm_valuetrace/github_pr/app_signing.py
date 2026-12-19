"""Explicit App RS256 signing with independently pinned public-key verification.

No key files, environment secrets, KMS clients or signing capability defaults.
Only a trusted issuer host may configure the provider or possess backend handles.
"""

from __future__ import annotations

import contextlib
import hashlib
import re
import time
from dataclasses import dataclass
from functools import wraps
from typing import Protocol

from .issuer import _json_segment
from .issuer_models import AppJWTClaims, IssuerIdentity
from .producer_identity.crypto import _backend, _decode, _json, digest, integer, now_seconds
from .producer_identity.errors import IdentityVerificationError, ProtectedHandle

_CODES = frozenset(
    (
        "INVALID_KEY",
        "KEY_UNAVAILABLE",
        "UNAPPROVED_KEY",
        "RETIRED_KEY",
        "INVALID_SIGNING_INPUT",
        "INVALID_SIGNATURE",
        "CRYPTO_UNAVAILABLE",
        "SIGNING_FAILED",
    )
)


class AppSigningError(Exception):
    def __init__(self, code):
        self.code = code if type(code) is str and code in _CODES else "SIGNING_FAILED"
        super().__init__(self.code)


def _check(condition, code="INVALID_KEY"):
    if not condition:
        raise AppSigningError(code)


def _safe(method):
    @wraps(method)
    def call(*args, **kwargs):
        code = "SIGNING_FAILED"
        try:
            return method(*args, **kwargs)
        except AppSigningError as error:
            code = error.code
        except IdentityVerificationError as error:
            if error.code == "CRYPTO_UNAVAILABLE":
                code = error.code
        except Exception:
            pass
        args = kwargs = None
        raise AppSigningError(code)

    return call


@dataclass(frozen=True)
class AppSigningPolicy:
    identity: IssuerIdentity
    spki_sha256: str
    not_before: int
    not_after: int

    def validate(self):
        _check(type(self.identity) is IssuerIdentity)
        self.identity.validate()
        _check(digest(self.spki_sha256))
        _check(
            integer(self.not_before)
            and integer(self.not_after)
            and self.not_before < self.not_after
        )


class RSASigningBackend(Protocol):
    def sign_pkcs1v15_sha256(self, message: bytes) -> bytes:
        """Protected local/KMS/HSM capability; enforce caller ACLs and deadlines externally.

        Returns only signature bytes. The provider independently checks against
        its configured public key; backend self-verification is not authoritative.
        Never return private key material, claims or a complete JWT.
        """
        ...


class AppSigningKey(ProtectedHandle):
    """Opaque record: generic dataclass serializers cannot traverse any backend."""

    def __init__(self, identity: IssuerIdentity, spki_der: bytes, backend: RSASigningBackend):
        self.__identity, self.__spki_der, self.__backend = identity, spki_der, backend

    @property
    def identity(self):
        return self.__identity

    @property
    def spki_der(self):
        return self.__spki_der

    @property
    def backend(self):
        return self.__backend


class AppSigningKeySource(Protocol):
    def obtain(self, identity: IssuerIdentity) -> AppSigningKey:
        """Authenticate host callers; no PR/environment-selected paths or secrets.

        KMS/HSM/secret-manager retrieval, access control, audit and cancellation
        require a separately verified implementation. No remote implementation
        is implicitly enabled here.
        """
        ...


class LocalRSAKey(ProtectedHandle):
    """Protected reference implementation. No private-key export or serialization API."""

    @_safe
    def __init__(self, pem: bytes):
        _check(type(pem) is bytes and 1024 <= len(pem) <= 16 * 1024)
        # One unencrypted PKCS#1/PKCS#8 PEM, without appended keys/certificates.
        _check(
            re.fullmatch(
                rb"-----BEGIN (RSA PRIVATE KEY|PRIVATE KEY)-----\r?\n"
                rb"[A-Za-z0-9+/=\r\n]+-----END \1-----\r?\n?",
                pem,
            )
            is not None
        )
        _hashes, serialization, _padding, rsa = _backend()
        key = None
        with contextlib.suppress(Exception):
            key = serialization.load_pem_private_key(pem, password=None)
        pem = None
        _check(isinstance(key, rsa.RSAPrivateKey))
        _check(2048 <= key.key_size <= 4096 and key.public_key().public_numbers().e == 65537)
        self.__key = key
        self.__spki = key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )

    @property
    def spki_der(self):
        return self.__spki

    @_safe
    def sign_pkcs1v15_sha256(self, message):
        _check(self.__key is not None, "KEY_UNAVAILABLE")
        _check(type(message) is bytes and 0 < len(message) <= 2048, "INVALID_SIGNING_INPUT")
        hashes, _serialization, padding, _rsa = _backend()
        return self.__key.sign(message, padding.PKCS1v15(), hashes.SHA256())

    def close(self):
        self.__key = None


class PinnedAppKeySource(ProtectedHandle):
    """Explicit native capability map; never loads keys from disk or environment."""

    @_safe
    def __init__(self, keys: tuple[AppSigningKey, ...]):
        _check(type(keys) is tuple and 1 <= len(keys) <= 8)
        _check(all(type(k) is AppSigningKey and type(k.identity) is IssuerIdentity for k in keys))
        _check(len({k.identity for k in keys}) == len(keys))
        self.__keys = {k.identity: k for k in keys}

    @_safe
    def obtain(self, identity):
        key = self.__keys.get(identity)
        _check(key is not None, "KEY_UNAVAILABLE")
        return key


class RS256SignerProvider(ProtectedHandle):
    """Host-configured rotation, with independent public verification on every operation."""

    @_safe
    def __init__(self, *, policies: tuple[AppSigningPolicy, ...], source=None, clock=time.time):
        _check(type(policies) is tuple and 1 <= len(policies) <= 8)
        for policy in policies:
            _check(type(policy) is AppSigningPolicy)
            policy.validate()
        _check(len({p.identity for p in policies}) == len(policies))
        self.__policies = {p.identity: p for p in policies}
        self.__retired = set()
        self.__source, self.__clock = source, clock

    def _now(self):
        return now_seconds(self.__clock)

    def _policy(self, identity):
        _check(type(identity) is IssuerIdentity, "UNAPPROVED_KEY")
        identity.validate()
        _check(identity not in self.__retired, "RETIRED_KEY")
        policy = self.__policies.get(identity)
        _check(policy is not None, "UNAPPROVED_KEY")
        _check(policy.not_before <= self._now() < policy.not_after, "RETIRED_KEY")
        return policy

    def _public(self, identity):
        policy = self._policy(identity)
        key = None
        with contextlib.suppress(Exception):
            key = self.__source.obtain(identity)
        _check(type(key) is AppSigningKey, "KEY_UNAVAILABLE")
        _check(type(key.identity) is IssuerIdentity and key.identity == identity, "UNAPPROVED_KEY")
        _check(
            type(key.spki_der) is bytes
            and 256 <= len(key.spki_der) <= 2048
            and hashlib.sha256(key.spki_der).hexdigest() == policy.spki_sha256,
            "UNAPPROVED_KEY",
        )
        hashes, serialization, padding, rsa = _backend()
        public = serialization.load_der_public_key(key.spki_der)
        _check(isinstance(public, rsa.RSAPublicKey), "INVALID_KEY")
        _check(2048 <= public.key_size <= 4096 and public.public_numbers().e == 65537)
        _check(
            public.public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            == key.spki_der
        )
        return key, public, hashes, padding

    def _input(self, message, identity, *, validated_at=None):
        _check(type(message) is bytes and 0 < len(message) <= 2048, "INVALID_SIGNING_INPUT")
        segments = message.decode("ascii").split(".")
        _check(len(segments) == 2, "INVALID_SIGNING_INPUT")
        header, payload = (_json(_decode(s, 2048)) for s in segments)
        _check(
            header == {"alg": "RS256", "typ": "JWT"} and set(payload) == {"iss", "iat", "exp"},
            "INVALID_SIGNING_INPUT",
        )
        valid = False
        now = self._now()
        reference = now if validated_at is None else validated_at
        with contextlib.suppress(Exception):
            AppJWTClaims(**payload).validate(identity.app_id, reference, 0)
            _check(
                reference <= now and payload["iat"] <= now < payload["exp"], "INVALID_SIGNING_INPUT"
            )
            valid = True
        _check(valid, "INVALID_SIGNING_INPUT")
        _check(
            message == (_json_segment(header) + "." + _json_segment(payload)).encode("ascii"),
            "INVALID_SIGNING_INPUT",
        )

    @_safe
    def obtain(self, identity):
        self._public(identity)
        return _RS256Signer(self, identity)

    @_safe
    def retire(self, identity):
        """Trusted host administration only; retirement also invalidates existing handles."""
        self._policy(identity)
        self.__retired.add(identity)

    @_safe
    def _sign(self, identity, message):
        validated_at = self._now()
        self._input(message, identity, validated_at=validated_at)
        key, public, hashes, padding = self._public(identity)
        signature = key.backend.sign_pkcs1v15_sha256(message)
        _check(
            type(signature) is bytes and len(signature) == public.key_size // 8, "INVALID_SIGNATURE"
        )
        verified = False
        with contextlib.suppress(Exception):
            public.verify(signature, message, padding.PKCS1v15(), hashes.SHA256())
            verified = True
        _check(verified, "INVALID_SIGNATURE")
        self._policy(identity)
        self._input(message, identity, validated_at=validated_at)
        return signature, validated_at

    @_safe
    def _verify(self, identity, message, signature, *, validated_at=None):
        self._input(message, identity, validated_at=validated_at)
        _key, public, hashes, padding = self._public(identity)
        _check(
            type(signature) is bytes and len(signature) == public.key_size // 8, "INVALID_SIGNATURE"
        )
        valid = False
        with contextlib.suppress(Exception):
            public.verify(signature, message, padding.PKCS1v15(), hashes.SHA256())
            valid = True
        self._policy(identity)
        self._input(message, identity, validated_at=validated_at)
        return valid


class _RS256Signer(ProtectedHandle):
    algorithm = "RS256"

    def __init__(self, provider, identity):
        self.__provider, self.__identity = provider, identity
        self.__last_signature = None

    @property
    def identity(self):
        return self.__identity

    def sign(self, message):
        signature, validated_at = self.__provider._sign(self.identity, message)
        # Only this exact successfully signed message/signature may reuse its
        # construction timestamp. Hashes retain no complete JWT or payload.
        self.__last_signature = (
            hashlib.sha256(message).digest(),
            hashlib.sha256(signature).digest(),
            validated_at,
        )
        return signature

    def verify(self, message, signature):
        validated_at = None
        if (
            type(message) is bytes
            and 0 < len(message) <= 2048
            and type(signature) is bytes
            and 0 < len(signature) <= 512
            and self.__last_signature is not None
        ):
            message_hash, signature_hash, previous = self.__last_signature
            if (
                hashlib.sha256(message).digest() == message_hash
                and hashlib.sha256(signature).digest() == signature_hash
            ):
                validated_at = previous
        return self.__provider._verify(self.identity, message, signature, validated_at=validated_at)
