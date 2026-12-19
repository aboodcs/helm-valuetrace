"""Actual RSA signing and independent public verification with synthetic keys only."""

from __future__ import annotations

import copy
import hashlib
import json
import pickle
import subprocess
import traceback
from dataclasses import asdict, replace
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

from helm_valuetrace.github_pr.app_signing import (
    AppSigningError,
    AppSigningKey,
    LocalRSAKey,
    PinnedAppKeySource,
    RS256SignerProvider,
)
from helm_valuetrace.github_pr.issuer import _json_segment, create_app_authentication
from helm_valuetrace.github_pr.issuer_models import IssuerIdentity, IssuerLimits
from helm_valuetrace.github_pr.producer_identity.errors import IdentityVerificationError
from tests.identity_fixtures import generate_keys
from tests.rest_fixtures import Clock
from tests.signing_transport_fixtures import decode, pem, signer_fixture


@pytest.fixture(scope="session")
def app_keys():
    return generate_keys()


@pytest.fixture
def signing(app_keys):
    clock = Clock()
    identity = IssuerIdentity("trusted-issuer", 456, "rsa-current")
    provider, key, policy, source = signer_fixture(app_keys[0], identity, clock)
    return provider, key, policy, source, identity, clock


def reject(operation, code=None):
    with pytest.raises(AppSigningError) as caught:
        operation()
    if code:
        assert caught.value.code == code
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    return caught.value


def message(*, issuer="456", iat=1799999940, exp=1800000300, header=None):
    return (
        _json_segment(header or {"alg": "RS256", "typ": "JWT"})
        + "."
        + _json_segment({"iss": issuer, "iat": iat, "exp": exp})
    ).encode()


def test_actual_rs256_claim_construction_and_independent_rsa_verification(signing, app_keys):
    provider, _key, _policy, _source, identity, clock = signing
    authentication = create_app_authentication(
        provider.obtain(identity), identity, int(clock.wall()), IssuerLimits()
    )
    header, claims, signature = authentication.jwt._authorization_value().split(".")
    public = serialization.load_der_public_key(
        app_keys[0]
        .public_key()
        .public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    public.verify(
        decode(signature), (header + "." + claims).encode(), padding.PKCS1v15(), hashes.SHA256()
    )
    assert json.loads(decode(header)) == {"alg": "RS256", "typ": "JWT"}
    assert json.loads(decode(claims)) == {"iss": "456", "iat": 1799999940, "exp": 1800000300}
    authentication.validate(clock.wall())


def test_openssl_cli_independently_verifies_signature(signing, app_keys, tmp_path):
    provider, _key, _policy, _source, identity, _clock = signing
    data = message()
    signature = provider.obtain(identity).sign(data)
    public = tmp_path / "public.pem"
    public.write_bytes(
        app_keys[0]
        .public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    signed = tmp_path / "input.bin"
    signed.write_bytes(data)
    sig = tmp_path / "signature.bin"
    sig.write_bytes(signature)
    result = subprocess.run(
        ["openssl", "dgst", "-sha256", "-verify", str(public), "-signature", str(sig), str(signed)],
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0 and b"Verified OK" in result.stdout


@pytest.mark.parametrize(
    "changes",
    [
        {"issuer": "457"},
        {"issuer": 456},
        {"iat": True},
        {"iat": 1800000001},
        {"iat": 1799999939},
        {"exp": 1800000000},
        {"exp": 1800000541},
        {"exp": 1800000600},
        {"exp": True},
    ],
)
def test_wrong_issuer_and_jwt_lifetime_inputs_fail(signing, changes):
    provider, _key, _policy, _source, identity, _clock = signing
    reject(lambda: provider.obtain(identity).sign(message(**changes)), "INVALID_SIGNING_INPUT")


@pytest.mark.parametrize("algorithm", ["none", "HS256", "RS512", "PS256", "ES256", "EdDSA"])
def test_algorithm_confusion_never_reaches_signing_backend(signing, algorithm):
    provider, key, _policy, _source, identity, _clock = signing
    signer = provider.obtain(identity)
    with patch.object(key, "sign_pkcs1v15_sha256") as sign:
        reject(
            lambda: signer.sign(message(header={"alg": algorithm, "typ": "JWT"})),
            "INVALID_SIGNING_INPUT",
        )
        sign.assert_not_called()


@pytest.mark.parametrize("data", [b"", b"arbitrary bytes", b"a" * 2049, b"a.b.c", b"e30.e30"])
def test_signing_capability_only_signs_the_approved_app_jwt_profile(signing, data):
    provider, _key, _policy, _source, identity, _clock = signing
    reject(lambda: provider.obtain(identity).sign(data))


@pytest.mark.parametrize(
    "kind", ["weak", "exponent", "ec", "public", "invalid", "multiple", "encrypted"]
)
def test_strict_private_key_validation(app_keys, kind):
    if kind == "weak":
        data = pem(rsa.generate_private_key(public_exponent=65537, key_size=1024))
    elif kind == "exponent":
        data = pem(rsa.generate_private_key(public_exponent=3, key_size=2048))
    elif kind == "ec":
        data = pem(ec.generate_private_key(ec.SECP256R1()))
    elif kind == "public":
        data = (
            app_keys[0]
            .public_key()
            .public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        )
    elif kind == "invalid":
        data = b"PRIVATE_KEY_CANARY_INVALID" * 60
    elif kind == "multiple":
        data = pem(app_keys[0]) + pem(app_keys[1])
    else:
        data = app_keys[0].private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(b"synthetic-test-password"),
        )
    error = reject(lambda: LocalRSAKey(data), "INVALID_KEY")
    assert data.decode() not in str(error)


def test_pkcs1_and_pkcs8_are_supported_without_key_export(app_keys):
    for traditional in [True, False]:
        key = LocalRSAKey(pem(app_keys[0], traditional=traditional))
        assert hashlib.sha256(key.spki_der).hexdigest()
        assert not hasattr(key, "private_bytes")


@pytest.mark.parametrize(
    "field,value", [("app_id", 457), ("service", "other"), ("signing_key_id", "other")]
)
def test_unapproved_signing_identity(signing, field, value):
    provider, _key, _policy, _source, identity, _clock = signing
    reject(lambda: provider.obtain(replace(identity, **{field: value})), "UNAPPROVED_KEY")


def test_real_key_rotation_revokes_retired_handles(signing, app_keys):
    provider, key, policy, _source, identity, clock = signing
    newer = replace(identity, signing_key_id="rsa-next")
    new_key = LocalRSAKey(pem(app_keys[1]))
    new_policy = replace(
        policy, identity=newer, spki_sha256=hashlib.sha256(new_key.spki_der).hexdigest()
    )
    provider = RS256SignerProvider(
        policies=(policy, new_policy),
        source=PinnedAppKeySource(
            (
                AppSigningKey(identity, key.spki_der, key),
                AppSigningKey(newer, new_key.spki_der, new_key),
            )
        ),
        clock=clock.wall,
    )
    old_signer, new_signer = provider.obtain(identity), provider.obtain(newer)
    assert new_signer.verify(message(), new_signer.sign(message())) is True
    provider.retire(identity)
    reject(lambda: old_signer.sign(message()), "RETIRED_KEY")
    reject(lambda: provider.obtain(identity), "RETIRED_KEY")
    assert new_signer.sign(message())


@pytest.mark.parametrize("changes", [{"not_before": 1800000001}, {"not_after": 1800000000}])
def test_key_activation_and_expiration(signing, changes):
    _provider, _key, policy, source, identity, clock = signing
    provider = RS256SignerProvider(
        policies=(replace(policy, **changes),), source=source, clock=clock.wall
    )
    reject(lambda: provider.obtain(identity), "RETIRED_KEY")


def test_provider_key_substitution_cannot_sign(signing, app_keys):
    provider, _key, _policy, source, identity, _clock = signing
    wrong = LocalRSAKey(pem(app_keys[1]))
    with patch.object(
        source, "obtain", return_value=AppSigningKey(identity, wrong.spki_der, wrong)
    ):
        reject(lambda: provider.obtain(identity), "UNAPPROVED_KEY")


def test_backend_self_verification_cannot_override_pinned_public_verification(signing, app_keys):
    provider, _key, _policy, source, identity, _clock = signing
    signer = provider.obtain(identity)
    record = source.obtain(identity)
    wrong = LocalRSAKey(pem(app_keys[1]))
    with patch.object(
        source, "obtain", return_value=AppSigningKey(record.identity, record.spki_der, wrong)
    ):
        reject(lambda: signer.sign(message()), "INVALID_SIGNATURE")


@pytest.mark.parametrize("result", [b"invalid", "signature", None, True])
def test_invalid_backend_signature(signing, result):
    provider, key, _policy, _source, identity, _clock = signing
    with patch.object(key, "sign_pkcs1v15_sha256", return_value=result):
        reject(lambda: provider.obtain(identity).sign(message()), "INVALID_SIGNATURE")


def test_closed_key_unavailable_source_and_signing_failure_are_sanitized(signing):
    provider, key, _policy, source, identity, _clock = signing
    signer = provider.obtain(identity)
    with patch.object(source, "obtain", side_effect=RuntimeError("PRIVATE_KEY_CANARY_secret")):
        error = reject(lambda: signer.sign(message()), "KEY_UNAVAILABLE")
        assert "PRIVATE_KEY_CANARY" not in str(error)
    with patch.object(
        key, "sign_pkcs1v15_sha256", side_effect=RuntimeError("PRIVATE_KEY_CANARY_secret")
    ):
        error = reject(lambda: signer.sign(message()), "SIGNING_FAILED")
        assert "PRIVATE_KEY_CANARY" not in "".join(traceback.format_exception(error))
    key.close()
    reject(lambda: signer.sign(message()), "KEY_UNAVAILABLE")


def test_missing_crypto_blocks_real_signer(signing):
    provider, _key, _policy, _source, identity, _clock = signing
    with patch(
        "helm_valuetrace.github_pr.app_signing._backend",
        side_effect=IdentityVerificationError("CRYPTO_UNAVAILABLE"),
    ):
        reject(lambda: provider.obtain(identity), "CRYPTO_UNAVAILABLE")


def test_key_signer_jwt_and_wire_serialization_do_not_expose_secrets(signing, app_keys, caplog):
    provider, key, _policy, source, identity, clock = signing
    signer = provider.obtain(identity)
    authentication = create_app_authentication(signer, identity, int(clock.wall()), IssuerLimits())
    for handle in [key, provider, source, signer, authentication, authentication.jwt]:
        assert "PRIVATE KEY" not in repr(handle)
        for operation in [
            lambda h=handle: json.dumps(h),
            lambda h=handle: pickle.dumps(h),
            lambda h=handle: copy.deepcopy(h),
            lambda h=handle: asdict(h),
        ]:
            with pytest.raises(TypeError):
                operation()
    record = source.obtain(identity)
    with pytest.raises(TypeError):
        asdict(record)
    assert pem(app_keys[0]).decode() not in repr(key) + caplog.text
    assert authentication.jwt._authorization_value() not in repr(authentication) + caplog.text


def test_key_record_cannot_serialize_an_arbitrary_future_backend(signing):
    _provider, key, _policy, _source, identity, _clock = signing
    backend = type("FutureBackend", (), {"secret": "SYNTHETIC_BACKEND_SECRET"})()
    record = AppSigningKey(identity, key.spki_der, backend)
    for operation in (asdict, json.dumps, pickle.dumps, copy.copy, copy.deepcopy):
        with pytest.raises(TypeError):
            operation(record)
    assert "SYNTHETIC_BACKEND_SECRET" not in repr(record)


def test_real_signature_crossing_a_clock_second_preserves_construction_validation(signing):
    provider, key, _policy, _source, identity, clock = signing
    original = key.sign_pkcs1v15_sha256

    def delayed_sign(data):
        signature = original(data)
        clock.sleep(2)
        return signature

    signer = provider.obtain(identity)
    with patch.object(key, "sign_pkcs1v15_sha256", side_effect=delayed_sign):
        authentication = create_app_authentication(
            signer, identity, int(clock.wall()), IssuerLimits()
        )
    authentication.validate(clock.wall())
    header, payload, encoded = authentication.jwt._authorization_value().split(".")
    data, signature = (header + "." + payload).encode(), decode(encoded)
    assert signer.verify(data, signature) is True
    # A different valid claim set cannot reuse the prior message's validation time
    # or its signature; it must pass the independent cryptographic check afresh.
    assert (
        signer.verify(message(iat=int(clock.wall()) - 60, exp=int(clock.wall()) + 300), signature)
        is False
    )
    clock.sleep(301)
    reject(lambda: signer.verify(data, signature), "INVALID_SIGNING_INPUT")


def test_signing_delay_cannot_return_an_expired_jwt(signing):
    provider, key, _policy, _source, identity, clock = signing
    original = key.sign_pkcs1v15_sha256

    def expired_sign(data):
        signature = original(data)
        clock.sleep(301)
        return signature

    with patch.object(key, "sign_pkcs1v15_sha256", side_effect=expired_sign):
        reject(lambda: provider.obtain(identity).sign(message()), "INVALID_SIGNING_INPUT")
