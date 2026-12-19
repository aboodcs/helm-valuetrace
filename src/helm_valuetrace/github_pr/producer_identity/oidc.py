"""GitHub OIDC job identity, deliberately separate from artifact provenance."""

from __future__ import annotations

import contextlib
import hashlib
import re
from dataclasses import dataclass
from weakref import WeakKeyDictionary

from .crypto import GITHUB_ISSUER, JWTSignatureVerifier, integer, now_seconds, text_value
from .errors import ProtectedHandle, check, sanitized
from .models import FreshnessPolicy, ReplayStore, WorkflowIdentityPolicy, commit


def numeric_claim(value):
    # GitHub serializes custom numeric identities as decimal STRINGS.
    check(type(value) is str and re.fullmatch(r"[1-9][0-9]{0,18}", value), "INVALID_CLAIMS")
    number = int(value)
    check(integer(number), "INVALID_CLAIMS")
    return number


def lifetime(claims, *, issuer, audience, freshness: FreshnessPolicy, now):
    check(type(claims.get("iss")) is str and claims["iss"] == issuer, "IDENTITY_MISMATCH")
    # No wildcard, audience coercion or array acceptance in this narrow profile.
    check(type(claims.get("aud")) is str and claims["aud"] == audience, "IDENTITY_MISMATCH")
    check(all(integer(claims.get(k)) for k in ("exp", "nbf", "iat")), "INVALID_CLAIMS")
    iat, nbf, exp = (claims[k] for k in ("iat", "nbf", "exp"))
    skew = freshness.clock_skew_seconds
    check(
        iat <= nbf < exp
        and 0 < exp - iat <= freshness.token_seconds
        and now - freshness.max_age_seconds <= iat <= now + skew
        and nbf <= now + skew
        and now < exp + skew,
        "TOKEN_LIFETIME",
    )
    check(text_value(claims.get("jti"), 128), "INVALID_CLAIMS")


def reservation(namespace, identifier):
    return namespace, hashlib.sha256(identifier.encode("ascii")).hexdigest()


def replay_consume(store, namespace, identifier, expires, now):
    check(store is not None, "REPLAY_UNAVAILABLE")
    result = None
    with contextlib.suppress(Exception):
        result = store.consume(namespace, identifier, expires, now)
    check(type(result) is bool, "REPLAY_UNAVAILABLE")
    check(result is True, "REPLAY")


def replay_active(store, namespace, identifier, expires, now):
    valid = False
    with contextlib.suppress(Exception):
        valid = store.active(namespace, identifier, expires, now) is True
    check(valid, "REPLAY_UNAVAILABLE")


class VerifiedProducerIdentity(ProtectedHandle):
    """Only the verifier's private registry establishes authenticity, never this type alone."""


@dataclass(frozen=True, repr=False)
class _Identity:
    token_sha256: str
    replay_namespace: str
    jti_sha256: str
    key_id: str
    iat: int
    exp: int
    reservation_expires: int
    trigger_sha: str
    runner_environment: str | None


class GitHubOIDCVerifier:
    @sanitized
    def __init__(
        self,
        *,
        policy: WorkflowIdentityPolicy,
        signatures: JWTSignatureVerifier,
        replay: ReplayStore | None,
        clock,
    ):
        check(type(policy) is WorkflowIdentityPolicy)
        policy.validate()
        check(
            type(signatures) is JWTSignatureVerifier and signatures.policy.issuer == GITHUB_ISSUER
        )
        self.policy, self.signatures, self.replay, self.clock = policy, signatures, replay, clock
        self.__verified = WeakKeyDictionary()

    def __repr__(self):
        return "<trusted GitHub OIDC job-identity verifier>"

    @sanitized
    def verify(self, token) -> VerifiedProducerIdentity:
        claims, kid, token_digest = self.signatures.verify(token, typ="JWT")
        now, policy = now_seconds(self.clock), self.policy
        lifetime(
            claims,
            issuer=GITHUB_ISSUER,
            audience=policy.audience,
            freshness=policy.freshness,
            now=now,
        )
        expected = {
            "sub": policy.subject,
            "repository": f"{policy.context.owner}/{policy.context.repository}",
            "event_name": policy.context.event,
            "workflow_ref": policy.workflow_ref,
            "workflow_sha": policy.workflow_sha,
        }
        for name, value in expected.items():
            check(type(claims.get(name)) is str and claims[name] == value, "IDENTITY_MISMATCH")
        for name, value in (
            ("repository_id", policy.context.repository_id),
            ("repository_owner_id", policy.repository_owner_id),
            ("run_id", policy.context.run_id),
            ("run_attempt", policy.context.run_attempt),
        ):
            check(numeric_claim(claims.get(name)) == value, "IDENTITY_MISMATCH")
        if policy.job_workflow_ref is None:
            check(
                "job_workflow_ref" not in claims and "job_workflow_sha" not in claims,
                "IDENTITY_MISMATCH",
            )
        else:
            check(
                claims.get("job_workflow_ref") == policy.job_workflow_ref
                and type(claims.get("job_workflow_ref")) is str
                and claims.get("job_workflow_sha") == policy.job_workflow_sha
                and type(claims.get("job_workflow_sha")) is str,
                "IDENTITY_MISMATCH",
            )
        check(commit(claims.get("sha")), "INVALID_CLAIMS")
        runner = claims.get("runner_environment")
        if "runner_environment" in claims:
            check(
                type(runner) is str and runner in ("github-hosted", "self-hosted"), "INVALID_CLAIMS"
            )
        namespace, identifier = reservation("github-oidc:" + GITHUB_ISSUER, claims["jti"])
        expires = claims["exp"] + policy.freshness.clock_skew_seconds
        replay_consume(self.replay, namespace, identifier, expires, now)
        identity = VerifiedProducerIdentity()
        self.__verified[identity] = _Identity(
            token_digest,
            namespace,
            identifier,
            kid,
            claims["iat"],
            claims["exp"],
            expires,
            claims["sha"],
            runner,
        )
        return identity

    @sanitized
    def revalidate(self, identity):
        check(
            type(identity) is VerifiedProducerIdentity and identity in self.__verified,
            "UNVERIFIED_IDENTITY",
        )
        details = self.__verified[identity]
        now = now_seconds(self.clock)
        # Approval never extends a token's nominal expiry, even within verification skew.
        check(
            details.iat <= now < details.exp
            and now - details.iat <= self.policy.freshness.max_age_seconds,
            "TOKEN_LIFETIME",
        )
        self.signatures.trusted_key(details.key_id)
        replay_active(
            self.replay,
            details.replay_namespace,
            details.jti_sha256,
            details.reservation_expires,
            now,
        )
        return details
