"""Real RSA verification and adversarial simulated trust. No sockets or live credentials."""

from __future__ import annotations

import copy
import hashlib
import json
import pickle
import sqlite3
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from helm_valuetrace.github_pr.producer_identity import (
    GITHUB_ISSUER,
    GitHubOIDCVerifier,
    IdentityVerificationError,
    JWTSignatureVerifier,
    KeyPin,
    PinnedKeyProvider,
    SQLiteReplayStore,
    TrustedKeyPolicy,
    VerifiedProducerIdentity,
)
from helm_valuetrace.github_pr.secrets import Secret
from tests.identity_fixtures import (
    JTI_CANARY,
    SyntheticTrust,
    generate_keys,
    key_configuration,
    signed_token,
    spki,
)


@pytest.fixture(scope="session")
def synthetic_keys():
    return generate_keys()


@pytest.fixture
def trust(tmp_path, synthetic_keys):
    return SyntheticTrust(tmp_path / "trust", synthetic_keys)


def rejection(operation, code=None):
    with pytest.raises(IdentityVerificationError) as caught:
        operation()
    if code:
        assert caught.value.code == code
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    return caught.value


def test_valid_signed_synthetic_github_oidc_is_job_identity_only(trust):
    identity = trust.identities.verify(trust.token)
    details = trust.identities.revalidate(identity)
    assert (
        details.token_sha256
        == hashlib.sha256(trust.token._authorization_value().encode()).hexdigest()
    )
    assert details.trigger_sha == trust.request.publication.context.head_sha
    assert not hasattr(identity, "artifact_id") and not hasattr(identity, "report_sha256")
    rejection(lambda: trust.approvals.verify(identity, None), "UNVERIFIED_PROVENANCE")


@pytest.mark.parametrize(
    "key,value",
    [
        ("iss", "https://attacker.invalid"),
        ("iss", GITHUB_ISSUER + "/"),
        ("aud", "different-service"),
        ("aud", ["valuetrace-producer-verifier"]),
        ("sub", "repo:fork-owner/app:pull_request"),
        ("repository", "fork-owner/app"),
        ("repository_id", "99"),
        ("repository_owner_id", "99"),
        ("run_id", "99"),
        ("run_attempt", "2"),
        ("workflow_ref", "approved-owner/app/.github/workflows/evil.yml@refs/heads/main"),
        ("workflow_sha", "f" * 40),
        ("event_name", "pull_request_target"),
        ("event_name", "push"),
        ("sha", "not-a-sha"),
        ("runner_environment", "attacker"),
        ("runner_environment", None),
        ("job_workflow_ref", "evil/repo/.github/workflows/evil.yml@" + "f" * 40),
        ("job_workflow_sha", "f" * 40),
    ],
)
def test_signed_identity_substitutions_fail_closed(trust, key, value):
    claims = dict(trust.claims, **{key: value})
    rejection(lambda: trust.identities.verify(signed_token(trust.keys[0], claims)))
    rejection(lambda: trust.approvals.producer_provider(None), "APPROVAL_REQUIRED")


@pytest.mark.parametrize(
    "key",
    [
        "iss",
        "aud",
        "sub",
        "exp",
        "nbf",
        "iat",
        "jti",
        "repository",
        "repository_id",
        "repository_owner_id",
        "run_id",
        "run_attempt",
        "workflow_ref",
        "workflow_sha",
        "event_name",
        "sha",
    ],
)
def test_missing_mandatory_claims(trust, key):
    claims = dict(trust.claims)
    del claims[key]
    rejection(lambda: trust.identities.verify(signed_token(trust.keys[0], claims)))


@pytest.mark.parametrize(
    "key,value",
    [
        ("repository_id", 1),
        ("repository_id", True),
        ("repository_id", "01"),
        ("repository_id", "1.0"),
        ("repository_id", "-1"),
        ("repository_id", "0"),
        ("repository_id", "9223372036854775808"),
        ("repository_owner_id", 101),
        ("run_id", 33),
        ("run_attempt", 1),
        ("iat", True),
        ("iat", 1800000000.0),
        ("nbf", "1800000000"),
        ("exp", None),
        ("jti", {}),
        ("jti", ""),
        ("sub", ["repo:approved-owner/app:pull_request"]),
        ("workflow_sha", 123),
    ],
)
def test_claim_types_are_strict(trust, key, value):
    rejection(
        lambda: trust.identities.verify(
            signed_token(trust.keys[0], dict(trust.claims, **{key: value}))
        )
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"iat": -1},
        {"iat": 1800000031, "nbf": 1800000031},
        {"iat": 1799999699, "nbf": 1799999699},
        {"iat": 1799999900, "nbf": 1799999900, "exp": 1799999970},
        {"nbf": 1800000031},
        {"nbf": 1799999999},
        {"exp": 1800000601},
        {"exp": 1800000000},
        {"nbf": 1800000300},
    ],
)
def test_expiry_nbf_iat_and_maximum_lifetime(trust, changes):
    rejection(
        lambda: trust.identities.verify(signed_token(trust.keys[0], dict(trust.claims, **changes)))
    )


def test_clock_skew_does_not_extend_approval_lifetime(trust):
    trust.clock.elapsed = 1
    claims = dict(trust.claims, iat=1799999990, nbf=1799999990, exp=1800000000)
    identity = trust.identities.verify(signed_token(trust.keys[0], claims))
    rejection(lambda: trust.identities.revalidate(identity), "TOKEN_LIFETIME")


def test_configured_zero_skew_and_future_iat_boundary(trust):
    policy = replace(
        trust.identity_policy,
        freshness=replace(trust.identity_policy.freshness, clock_skew_seconds=0),
    )
    verifier = GitHubOIDCVerifier(
        policy=policy, signatures=trust.oidc_signatures, replay=trust.store, clock=trust.clock.wall
    )
    rejection(
        lambda: verifier.verify(
            signed_token(trust.keys[0], dict(trust.claims, iat=1800000001, nbf=1800000001))
        ),
        "TOKEN_LIFETIME",
    )


def test_invalid_signature(trust):
    rejection(
        lambda: trust.identities.verify(signed_token(trust.keys[2], trust.claims)),
        "INVALID_SIGNATURE",
    )


@pytest.mark.parametrize(
    "algorithm", ["none", "HS256", "RS512", "PS256", "ES256", "EdDSA", "rs256", None, ["RS256"]]
)
def test_algorithm_confusion_and_unsupported_algorithms(trust, algorithm):
    header = {"alg": algorithm, "kid": "github-synthetic", "typ": "JWT"}
    rejection(
        lambda: trust.identities.verify(signed_token(trust.keys[0], trust.claims, header=header)),
        "INVALID_TOKEN",
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("jku", "https://attacker.invalid/keys"),
        ("jwk", {"kty": "RSA", "n": "attacker"}),
        ("x5u", "https://attacker.invalid/cert"),
        ("x5c", ["attacker-cert"]),
        ("crit", ["b64"]),
        ("b64", False),
    ],
)
def test_attacker_controlled_key_headers(trust, field, value):
    header = {"alg": "RS256", "kid": "github-synthetic", "typ": "JWT", field: value}
    rejection(
        lambda: trust.identities.verify(signed_token(trust.keys[0], trust.claims, header=header)),
        "INVALID_TOKEN",
    )


def test_unknown_key_never_triggers_discovery(trust):
    with patch.object(
        trust.oidc_keys, "lookup", side_effect=AssertionError("must not look up")
    ) as lookup:
        rejection(
            lambda: trust.identities.verify(
                signed_token(trust.keys[0], trust.claims, kid="attacker")
            ),
            "UNAPPROVED_KEY",
        )
        lookup.assert_not_called()


def test_unverified_payload_is_not_parsed(trust):
    # Signed by an unapproved key; malformed payload must never reach JSON decoding.
    token = signed_token(trust.keys[2], b'{"secret":"DO_NOT_PARSE",')
    with patch(
        "helm_valuetrace.github_pr.producer_identity.crypto._json",
        wraps=__import__(
            "helm_valuetrace.github_pr.producer_identity.crypto", fromlist=["_json"]
        )._json,
    ) as decode:
        rejection(lambda: trust.identities.verify(token), "INVALID_SIGNATURE")
        assert decode.call_count == 1


@pytest.mark.parametrize(
    "payload",
    [
        b'{"iss":"a","iss":"b"}',
        b'{"value":NaN}',
        b"[]",
        b"null",
        b"{} garbage",
        b'{"nested":' + b"[" * 9 + b"0" + b"]" * 9 + b"}",
        b"\xff",
    ],
)
def test_malformed_signed_payload(trust, payload):
    rejection(lambda: trust.identities.verify(signed_token(trust.keys[0], payload)))


@pytest.mark.parametrize("raw", ["x", "x.y", "x.y.z.q", "e30.e30.", "e30=.e30.x", "a" * 25000])
def test_malformed_compact_jwt(trust, raw):
    rejection(lambda: trust.identities.verify(Secret(raw)))


def test_replayed_jti_across_verifier_instances_and_restart(trust):
    trust.identities.verify(trust.token)
    rejection(lambda: trust.identities.verify(trust.token), "REPLAY")
    other = GitHubOIDCVerifier(
        policy=trust.identity_policy,
        signatures=trust.oidc_signatures,
        replay=trust.store,
        clock=trust.clock.wall,
    )
    rejection(lambda: other.verify(trust.token), "REPLAY")
    # A different signed token with the same jti is also a replay.
    rejection(
        lambda: other.verify(signed_token(trust.keys[0], dict(trust.claims, exp=1800000250))),
        "REPLAY",
    )


def test_unavailable_replay_store_fails_closed(trust):
    trust.identities.replay = None
    rejection(lambda: trust.identities.verify(trust.token), "REPLAY_UNAVAILABLE")


@pytest.mark.parametrize("result", [None, 1, "true", False])
def test_replay_store_requires_atomic_boolean_result(trust, result):
    with patch.object(trust.store, "consume", return_value=result):
        rejection(lambda: trust.identities.verify(trust.token))


@pytest.mark.parametrize(
    "changes",
    [
        {"issuer": "https://attacker.invalid"},
        {"kid": "other"},
        {"algorithm": "HS256"},
        {"key_type": "EC"},
        {"fetched_at": 1800000001},
        {"cache_expires_at": 1800000000},
        {"cache_expires_at": 1800000301},
        {"spki_der": b"invalid"},
    ],
)
def test_compromised_or_stale_key_provider(trust, changes):
    key = replace(trust.oidc_key, **changes)
    with patch.object(trust.oidc_keys, "lookup", return_value=key):
        rejection(lambda: trust.identities.verify(trust.token), "UNAPPROVED_KEY")


def test_provider_cannot_substitute_rsa_key_under_approved_kid(trust):
    compromised = replace(trust.oidc_key, spki_der=spki(trust.keys[2]))
    with patch.object(trust.oidc_keys, "lookup", return_value=compromised):
        rejection(
            lambda: trust.identities.verify(signed_token(trust.keys[2], trust.claims)),
            "UNAPPROVED_KEY",
        )


def test_provider_outage_has_fixed_diagnostic_without_exception_chain(trust):
    with patch.object(
        trust.oidc_keys, "lookup", side_effect=RuntimeError(trust.token._authorization_value())
    ):
        error = rejection(lambda: trust.identities.verify(trust.token), "KEY_UNAVAILABLE")
        assert trust.token._authorization_value() not in str(error)


def test_missing_crypto_fails_closed_without_mock_fallback(trust):
    from helm_valuetrace.github_pr.producer_identity.crypto import _backend

    with patch("builtins.__import__", side_effect=ImportError("secret")):
        rejection(_backend, "CRYPTO_UNAVAILABLE")


def test_rotation_requires_explicit_approved_pin_and_bounded_overlap(trust):
    now = int(trust.clock.wall())
    new_policy, _provider, new_key = key_configuration(trust.keys[2], GITHUB_ISSUER, "rotated", now)
    policy = replace(trust.oidc_key_policy, pins=trust.oidc_key_policy.pins + new_policy.pins)
    signatures = JWTSignatureVerifier(
        policy=policy, keys=PinnedKeyProvider((trust.oidc_key, new_key)), clock=trust.clock.wall
    )
    verifier = GitHubOIDCVerifier(
        policy=trust.identity_policy,
        signatures=signatures,
        replay=trust.store,
        clock=trust.clock.wall,
    )
    identity = verifier.verify(signed_token(trust.keys[2], trust.claims, kid="rotated"))
    assert verifier.revalidate(identity)
    # Removing the pin revokes already verified handles at the next approval check.
    signatures.policy = trust.oidc_key_policy
    rejection(lambda: verifier.revalidate(identity), "UNAPPROVED_KEY")


@pytest.mark.parametrize("kind", ["weak-rsa", "ec"])
def test_rsa_strength_and_key_type_restrictions(trust, kind):
    private = (
        rsa.generate_private_key(public_exponent=65537, key_size=1024)
        if kind == "weak-rsa"
        else ec.generate_private_key(ec.SECP256R1())
    )
    policy, provider, _key = key_configuration(
        private, GITHUB_ISSUER, "special", int(trust.clock.wall())
    )
    verifier = JWTSignatureVerifier(policy=policy, keys=provider, clock=trust.clock.wall)
    rejection(lambda: verifier.trusted_key("special"), "UNAPPROVED_KEY")


def test_direct_or_foreign_verified_handle_is_not_authority(trust, tmp_path, synthetic_keys):
    rejection(
        lambda: trust.identities.revalidate(VerifiedProducerIdentity()), "UNVERIFIED_IDENTITY"
    )
    other = SyntheticTrust(tmp_path / "other", synthetic_keys)
    foreign = other.identities.verify(other.token)
    rejection(lambda: trust.identities.revalidate(foreign), "UNVERIFIED_IDENTITY")


def test_secret_handles_and_errors_never_serialize_or_log(trust, caplog):
    identity = trust.identities.verify(trust.token)
    for handle in (trust.token, identity):
        for operation in (
            lambda h=handle: json.dumps(h),
            lambda h=handle: pickle.dumps(h),
            lambda h=handle: copy.copy(h),
            lambda h=handle: copy.deepcopy(h),
        ):
            with pytest.raises(TypeError) as caught:
                operation()
            assert JTI_CANARY not in str(caught.value)
    error = rejection(lambda: trust.identities.verify(trust.token), "REPLAY")
    rendered = "".join(traceback.format_exception(error))
    observed = (
        repr(identity)
        + repr(trust.token)
        + repr(trust.identities)
        + repr(trust.store)
        + rendered
        + caplog.text
    )
    assert JTI_CANARY not in observed and trust.token._authorization_value() not in observed


def test_replay_reference_is_atomic_durable_and_bounded(tmp_path):
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    path = private / "store.sqlite3"
    store = SQLiteReplayStore(path, capacity=2)
    identifier = "a" * 64
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: store.consume("test", identifier, 110, 100), range(8)))
    assert results.count(True) == 1 and results.count(False) == 7
    restarted = SQLiteReplayStore(path, capacity=2)
    assert restarted.consume("test", identifier, 110, 100) is False
    assert restarted.active("test", identifier, 110, 100) is True
    assert restarted.active("test", identifier, 111, 100) is False
    assert restarted.consume("test", "b" * 64, 110, 100) is True
    rejection(lambda: restarted.consume("test", "c" * 64, 110, 100))
    rejection(lambda: restarted.active("test", identifier, 110, 99))
    rejection(lambda: restarted.active("test", identifier, 110, 110))
    with sqlite3.connect(path) as database:
        assert database.execute("SELECT COUNT(*) FROM replay").fetchone()[0] == 2


def test_replay_permissions_symlinks_and_missing_store_fail_closed(tmp_path):
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    path = private / "store.sqlite3"
    store = SQLiteReplayStore(path)
    path.chmod(0o644)
    rejection(lambda: store.consume("test", "a" * 64, 110, 100))
    path.chmod(0o600)
    path.rename(private / "old.sqlite3")
    rejection(lambda: store.consume("test", "a" * 64, 110, 100))
    path.symlink_to(private / "old.sqlite3")
    rejection(lambda: SQLiteReplayStore(path))


def test_workflow_identity_policy_requires_immutable_revision(trust):
    with pytest.raises(IdentityVerificationError):
        replace(trust.identity_policy, workflow_sha="main").validate()
    with pytest.raises(IdentityVerificationError):
        replace(
            trust.identity_policy,
            workflow_ref=trust.identity_policy.workflow_ref.split("@")[0] + "@" + "d" * 40,
        ).validate()


def test_key_policy_rejects_duplicate_kids_and_bad_types(trust):
    with pytest.raises(IdentityVerificationError):
        TrustedKeyPolicy(GITHUB_ISSUER, (trust.oidc_key_policy.pins[0],) * 2).validate()
    with pytest.raises(IdentityVerificationError):
        KeyPin("kid", "a" * 64, True, 100).validate()


def test_key_rotation_activation_retirement_and_cache_expiry(trust):
    pin = trust.oidc_key_policy.pins[0]
    for changes in ({"not_before": 1800000001}, {"not_after": 1800000000}):
        trust.oidc_signatures.policy = replace(
            trust.oidc_key_policy, pins=(replace(pin, **changes),)
        )
        rejection(lambda: trust.identities.verify(trust.token), "UNAPPROVED_KEY")
    trust.oidc_signatures.policy = trust.oidc_key_policy
    identity = trust.identities.verify(trust.token)
    trust.clock.elapsed = 300
    rejection(lambda: trust.oidc_signatures.trusted_key("github-synthetic"), "UNAPPROVED_KEY")
    rejection(lambda: trust.identities.revalidate(identity), "TOKEN_LIFETIME")


def test_github_thumbprint_header_is_ignored_for_key_selection(trust):
    header = {"alg": "RS256", "kid": "github-synthetic", "typ": "JWT", "x5t": "a" * 27}
    assert trust.identities.revalidate(
        trust.identities.verify(signed_token(trust.keys[0], trust.claims, header=header))
    )


def test_backend_unavailability_blocks_production_verification(trust):
    with patch(
        "helm_valuetrace.github_pr.producer_identity.crypto._backend",
        side_effect=IdentityVerificationError("CRYPTO_UNAVAILABLE"),
    ):
        rejection(lambda: trust.identities.verify(trust.token), "CRYPTO_UNAVAILABLE")
