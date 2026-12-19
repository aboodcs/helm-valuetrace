"""Independent final-code review reproductions; synthetic trust and local TLS only."""

from __future__ import annotations

import base64
import json
import pickle
import re
import sqlite3
import ssl
import subprocess
import traceback
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding

from helm_valuetrace.github_pr.app_signing import (
    AppSigningError,
    AppSigningKey,
    RS256SignerProvider,
)
from helm_valuetrace.github_pr.https_transport import (
    GitHubHTTPSTransport,
    HTTPSPolicy,
    HTTPSTransportError,
    _tls_context,
)
from helm_valuetrace.github_pr.issuer import CredentialIssuanceError, create_app_authentication
from helm_valuetrace.github_pr.issuer_models import IssuerLimits
from helm_valuetrace.github_pr.producer_identity.crypto import _decode
from helm_valuetrace.github_pr.producer_identity.errors import IdentityVerificationError
from helm_valuetrace.github_pr.producer_identity.replay import SQLiteReplayStore
from helm_valuetrace.github_pr.rest_models import HTTPResponse
from tests.rest_fixtures import timestamp
from tests.signing_transport_fixtures import LocalTLSDialer, certificate_fixture, local_transport
from tests.test_app_rsa_signing import app_keys as app_keys
from tests.test_app_rsa_signing import message
from tests.test_app_rsa_signing import signing as signing
from tests.test_github_https_transport import FakeTLSConnection, fake_transport, request
from tests.test_github_https_transport import local_certificate as local_certificate
from tests.test_github_pr import fixture as fixture
from tests.test_producer_identity import synthetic_keys as synthetic_keys
from tests.test_producer_identity import trust as trust
from tests.test_rsa_issuer_integration import real_issuance as real_issuance
from tests.test_trusted_producer_approval import end_to_end as end_to_end

ROOT = Path(__file__).resolve().parents[1]


def test_raw_backend_is_a_trusted_custody_capability_not_a_policy_signer(signing, app_keys):
    provider, key, _policy, source, identity, _clock = signing
    scoped = provider.obtain(identity)
    backend = source.obtain(identity).backend
    provider.retire(identity)
    # An actor already entrusted with the raw backend can sign arbitrary bytes.
    # Python encapsulation cannot revoke another holder of the native key.
    arbitrary = b"synthetic raw-backend custody reproduction"
    signature = backend.sign_pkcs1v15_sha256(arbitrary)
    app_keys[0].public_key().verify(signature, arbitrary, padding.PKCS1v15(), hashes.SHA256())
    with pytest.raises(AppSigningError, match="RETIRED_KEY"):
        scoped.sign(message())
    with pytest.raises(AppSigningError, match="RETIRED_KEY"):
        scoped.verify(message(), signature)
    key.close()
    with pytest.raises(AppSigningError, match="KEY_UNAVAILABLE"):
        backend.sign_pkcs1v15_sha256(arbitrary)


def test_provider_without_a_trusted_key_source_cannot_enable_signing(signing):
    _provider, _key, policy, _source, identity, clock = signing
    disabled = RS256SignerProvider(policies=(policy,), clock=clock.wall)
    with pytest.raises(AppSigningError, match="KEY_UNAVAILABLE"):
        disabled.obtain(identity)


def test_ci_provisions_security_dependencies_and_advertised_runtimes():
    workflow = yaml.safe_load((ROOT / ".github/workflows/test.yaml").read_text())
    job = workflow["jobs"]["test"]
    assert workflow["permissions"] == {"contents": "read"}
    assert {"3.10", "3.11", "3.12", "3.13", "3.14"} <= set(job["strategy"]["matrix"]["python"])
    assert job["strategy"]["matrix"]["helm"] == ["v3.21.4", "v4.3.0"]
    steps = [step.get("run", "") for step in job["steps"]]
    extra = next(i for i, command in enumerate(steps) if ".[github-security]" in command)
    collection = next(i for i, command in enumerate(steps) if "python -m pytest" in command)
    assert extra < collection
    # Property and Markdown-parser tests would otherwise be skipped in CI.
    assert "hypothesis" in steps[extra] and "markdown-it-py" in steps[extra]
    assert "cryptography" not in (ROOT / "requirements.txt").read_text()
    assert 'github-security = ["cryptography>=50.0.0"]' in (ROOT / "pyproject.toml").read_text()


@pytest.mark.parametrize("protocol", [None, "http/1.1", "h2"])
def test_alpn_selection_uses_only_http1_and_rejects_h2_before_credentials(
    local_certificate, protocol
):
    connection = FakeTLSConnection()
    transport = fake_transport(connection, local_certificate)
    with (
        patch.object(connection, "selected_alpn_protocol", return_value=protocol),
        patch.object(connection, "send", wraps=connection.send) as sent,
    ):
        if protocol == "h2":
            with pytest.raises(HTTPSTransportError, match="TLS_FAILED"):
                transport.send(request())
            sent.assert_not_called()
        else:
            assert transport.send(request()).body == b"{}"
            assert sent.call_count > 0
    assert connection.closed


@pytest.mark.parametrize("protocols", [[], ["http/1.1"]])
def test_native_tls_without_alpn_still_verifies_hostname_and_http1(tmp_path, protocols):
    ca, server = certificate_fixture(tmp_path / "alpn")
    server.set_alpn_protocols(protocols)
    transport, dialer = local_transport(ca, server, lambda _r: HTTPResponse(200, body=b"{}"))
    try:
        assert transport.send(request()).body == b"{}"
        assert len(dialer.requests) == 1
    finally:
        dialer.join()


@pytest.mark.parametrize(
    "cafile,capath",
    [(None, None), (None, "/does-not-exist/certs"), ("/does-not-exist/ca.pem", None)],
)
def test_absent_compiled_trust_paths_have_a_fixed_configuration_error(monkeypatch, cafile, capath):
    paths = ssl.get_default_verify_paths()._replace(openssl_cafile=cafile, openssl_capath=capath)
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: paths)
    with pytest.raises(HTTPSTransportError, match="INVALID_HTTPS_POLICY") as caught:
        GitHubHTTPSTransport(enabled=True)
    assert caught.value.__context__ is None and caught.value.__cause__ is None


@pytest.mark.parametrize("trust_kind", ["file", "directory", "explicit"])
def test_supported_ca_stores_with_missing_other_paths_verify_local_tls(
    tmp_path, monkeypatch, trust_kind
):
    ca, server = certificate_fixture(tmp_path / "ca")
    directory = tmp_path / "hashed-ca"
    directory.mkdir()
    # OpenSSL CA directories load their hashed certificates lazily at handshake.
    hashed = subprocess.run(
        ["openssl", "x509", "-hash", "-noout", "-in", str(ca)],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    ).stdout.strip()
    (directory / (hashed + ".0")).write_bytes(ca.read_bytes())
    paths = ssl.get_default_verify_paths()._replace(
        cafile=None,
        capath=None,
        openssl_cafile=str(ca) if trust_kind == "file" else None,
        openssl_capath=str(directory) if trust_kind == "directory" else None,
    )
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: paths)
    monkeypatch.setenv("SSL_CERT_FILE", "/untrusted-environment.pem")
    monkeypatch.setenv("SSL_CERT_DIR", "/untrusted-environment")
    policy = HTTPSPolicy(ca_bundle=ca if trust_kind == "explicit" else None)
    context = _tls_context(policy)
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    dialer = LocalTLSDialer(server, lambda _r: HTTPResponse(200, body=b"{}"))
    transport = GitHubHTTPSTransport(enabled=True, policy=policy, dialer=dialer)
    try:
        assert transport.send(request()).body == b"{}"
        assert len(dialer.requests) == 1
    finally:
        dialer.join()


def test_empty_ca_directory_does_not_authorize_tls_or_send_credentials(tmp_path, monkeypatch):
    _ca, server = certificate_fixture(tmp_path / "server")
    empty = tmp_path / "empty-trust"
    empty.mkdir()
    paths = ssl.get_default_verify_paths()._replace(openssl_cafile=None, openssl_capath=str(empty))
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: paths)
    dialer = LocalTLSDialer(server, lambda _r: pytest.fail("no trusted certificate"))
    transport = GitHubHTTPSTransport(enabled=True, dialer=dialer)
    try:
        with pytest.raises(HTTPSTransportError, match="TLS_VERIFICATION_FAILED"):
            transport.send(request())
        assert not dialer.requests
    finally:
        dialer.join()


def test_active_revalidation_advances_floor_and_rollback_cannot_reactivate(trust):
    identity = trust.identities.verify(trust.token)
    trust.clock.sleep(10)
    assert trust.identities.revalidate(identity)
    trust.clock.sleep(-5)
    with pytest.raises(IdentityVerificationError, match="REPLAY_UNAVAILABLE"):
        trust.identities.revalidate(identity)
    trust.clock.sleep(5)
    assert trust.identities.revalidate(identity)
    with pytest.raises(IdentityVerificationError, match="REPLAY"):
        trust.identities.verify(trust.token)
    trust.clock.sleep(301)
    with pytest.raises(IdentityVerificationError, match="TOKEN_LIFETIME"):
        trust.identities.revalidate(identity)


def test_replay_floor_is_durable_and_checks_never_create_or_remove_reservations(tmp_path):
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    path = private / "replay.sqlite3"
    store = SQLiteReplayStore(path)
    identifier = "a" * 64
    assert store.consume("review", identifier, 120, 100)
    assert store.active("review", identifier, 120, 110)
    assert store.active("review", "b" * 64, 120, 111) is False
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT value FROM clock_floor").fetchone() == (111,)
        assert db.execute("SELECT COUNT(*) FROM replay").fetchone() == (1,)
    reopened = SQLiteReplayStore(path)
    with pytest.raises(IdentityVerificationError, match="REPLAY_UNAVAILABLE"):
        reopened.active("review", identifier, 120, 109)
    assert reopened.active("review", identifier, 120, 111)
    assert reopened.consume("review", identifier, 120, 111) is False
    assert reopened.consume("review", identifier, 130, 121) is False


def test_backend_exception_canary_and_frames_are_not_retained_in_public_error(signing, caplog):
    provider, key, _policy, _source, identity, _clock = signing
    canary = "SYNTHETIC_PRIVATE_SIGNING_STATE_912fe"

    def failing_backend(_data):
        sensitive_local = canary
        failure = RuntimeError(sensitive_local)
        failure.private_state = sensitive_local
        raise failure

    signer = provider.obtain(identity)
    with (
        patch.object(key, "sign_pkcs1v15_sha256", side_effect=failing_backend),
        pytest.raises(AppSigningError, match="SIGNING_FAILED") as caught,
    ):
        signer.sign(message())
    error = caught.value
    assert error.__cause__ is None and error.__context__ is None
    assert error.args == ("SIGNING_FAILED",) and vars(error) == {"code": "SIGNING_FAILED"}
    frames = list(traceback.walk_tb(error.__traceback__))
    assert not any(frame.f_code.co_name == "failing_backend" for frame, _line in frames)
    for frame, _line in frames:
        if frame.f_code.co_filename.endswith("app_signing.py") and frame.f_code.co_name == "call":
            assert frame.f_locals["args"] is None and frame.f_locals["kwargs"] is None
            assert "error" not in frame.f_locals
    # Caller locals can hold their own objects; hostile same-process inspection
    # is outside the stated capability boundary, not a public-error guarantee.
    rendered = "".join(traceback.format_exception(error)) + repr(error) + caplog.text
    rendered += json.dumps(vars(error)) + repr(pickle.loads(pickle.dumps(error)))
    assert canary not in rendered


@pytest.mark.parametrize("encoding", ["Zh", "Zg=", "@@", "Z"])
def test_noncanonical_public_base64_is_rejected(encoding):
    assert _decode("Zg", 10) == b"f"
    with pytest.raises((IdentityVerificationError, ValueError)):
        _decode(encoding, 10)


def test_issuer_and_real_signer_use_exact_canonical_jwt_bytes(signing):
    provider, key, _policy, _source, identity, clock = signing
    expected = (
        b"eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9."
        b"eyJleHAiOjE4MDAwMDAzMDAsImlhdCI6MTc5OTk5OTk0MCwiaXNzIjoiNDU2In0"
    )
    with patch.object(key, "sign_pkcs1v15_sha256", wraps=key.sign_pkcs1v15_sha256) as native:
        authentication = create_app_authentication(
            provider.obtain(identity), identity, int(clock.wall()), IssuerLimits()
        )
    native.assert_called_once_with(expected)
    token = authentication.jwt._authorization_value()
    assert token.rsplit(".", 1)[0].encode("ascii") == expected
    assert token == expected.decode("ascii") + "." + base64.urlsafe_b64encode(
        key.sign_pkcs1v15_sha256(expected)
    ).rstrip(b"=").decode("ascii")


@pytest.mark.parametrize("variant", ["spaces", "order", "padding"])
def test_noncanonical_jwt_json_or_base64_cannot_reach_signing_backend(signing, variant):
    provider, key, _policy, _source, identity, _clock = signing
    header, payload = message().split(b".")
    if variant == "padding":
        payload += b"="
    else:
        raw = (
            b'{"exp": 1800000300, "iat": 1799999940, "iss": "456"}'
            if variant == "spaces"
            else b'{"iss":"456","iat":1799999940,"exp":1800000300}'
        )
        payload = base64.urlsafe_b64encode(raw).rstrip(b"=")
    with patch.object(key, "sign_pkcs1v15_sha256") as native:
        with pytest.raises(AppSigningError):
            provider.obtain(identity).sign(header + b"." + payload)
        native.assert_not_called()


def test_maximum_supported_app_identity_and_ten_minute_jwt_fit_signer_bound(signing):
    _provider, key, policy, source, identity, clock = signing
    identity = replace(identity, app_id=2**63 - 1)
    policy = replace(policy, identity=identity)
    with patch.object(source, "obtain", return_value=AppSigningKey(identity, key.spki_der, key)):
        provider = RS256SignerProvider(policies=(policy,), source=source, clock=clock.wall)
        signer = provider.obtain(identity)
        authentication = create_app_authentication(
            signer, identity, int(clock.wall()), IssuerLimits(jwt_seconds=540)
        )
    assert authentication.claims.exp - authentication.claims.iat == 600
    assert len(authentication.jwt._authorization_value().rsplit(".", 1)[0].encode()) < 2048
    with pytest.raises(AppSigningError, match="INVALID_SIGNING_INPUT"):
        signer.sign(b"x" * 2049)


@pytest.mark.parametrize("seconds", [600, 3600, 3660, 3661])
def test_installation_token_hour_limit_is_independent_of_app_jwt_limit(real_issuance, seconds):
    trust, _producer, _artifact, issuer, request_, api, *_ = real_issuance
    api.issuance_response["expires_at"] = timestamp(trust.clock.wall() + seconds)
    if seconds == 3661:
        with pytest.raises(CredentialIssuanceError, match="TOKEN_EXPIRATION_INVALID"):
            issuer.issue(request_)
    else:
        lease = issuer.issue(request_)
        assert lease.for_publisher(request_, trust.clock.wall())
        assert lease.expires_at <= trust.clock.wall() + 120
        lease.close()
    assert api.verified_jwts >= 3
    assert issuer.limits.jwt_seconds + issuer.limits.jwt_backdate_seconds == 360
    assert not request_.publication.writes_enabled and not api.comments


def test_ci_runs_only_by_hand_and_tests_the_terminal_app_too():
    # The pilot repository (where this branch is pushed) allows no automatic workflows.
    workflow = yaml.safe_load((ROOT / ".github/workflows/test.yaml").read_text())
    triggers = workflow.get("on", workflow.get(True))  # YAML 1.1 reads a bare `on` as true
    assert triggers == {"workflow_dispatch": None}
    tui = workflow["jobs"]["tui"]
    assert tui["strategy"]["matrix"]["helm"] == ["v3.21.4", "v4.3.0"]
    assert {"3.10", "3.11", "3.12", "3.13", "3.14"} <= set(tui["strategy"]["matrix"]["python"])
    assert any("pytest" in step.get("run", "") for step in tui["steps"])
    for job in workflow["jobs"].values():
        for step in job["steps"]:
            uses = step.get("uses")
            if uses:
                assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", uses), uses
                if "/checkout@" in uses:
                    assert step["with"]["persist-credentials"] is False


def test_the_action_describes_the_helm_version_it_really_uses():
    action = yaml.safe_load((ROOT / "action.yml").read_text())
    text = action["inputs"]["helm-major-version"]["description"]
    assert "helm on PATH" in text and "pr-analysis defaults to 3" in text
