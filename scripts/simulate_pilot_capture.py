"""SYNTHETIC offline HTTP/RSA/SQLite pilot demonstration; no sockets or test imports."""

from __future__ import annotations

import asyncio
import base64
import json
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from scripts.simulate_app_fixture import DELIVERY, OTHER_DELIVERY, SECRET, payload, raw, signature

from helm_valuetrace.github_pr.app_signing import (
    AppSigningKey,
    AppSigningPolicy,
    LocalRSAKey,
    PinnedAppKeySource,
    RS256SignerProvider,
)
from helm_valuetrace.github_pr.issuer_models import IssuerIdentity
from helm_valuetrace.github_pr.pilot_auth import PilotError, PilotReadIssuer, PilotScope
from helm_valuetrace.github_pr.pilot_capture import PilotCaptureASGI, SQLiteCaptureLedger
from helm_valuetrace.github_pr.pilot_reconciliation import correlate_deliveries
from helm_valuetrace.github_pr.publisher import publish_report
from helm_valuetrace.github_pr.rest_models import HTTPResponse
from helm_valuetrace.github_pr.secrets import Secret


class Clock:
    def __init__(self):
        self.now, self.elapsed = int(time.time()), 0

    def wall(self):
        return self.now + self.elapsed

    def monotonic(self):
        return self.elapsed


def timestamp(value):
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Cancellation:
    def cancelled(self):
        return False


class SyntheticGitHubHTTP:
    """Fictional API, independently verifies synthetic JWT signatures. No HTTPS I/O."""

    def __init__(self, clock, public):
        self.clock, self.public, self.calls = clock, public, []
        self.token = "SYNTHETIC_OPAQUE_INSTALLATION_CAPABILITY"
        self.permissions = {"contents": "read", "metadata": "read", "pull_requests": "read"}
        self.token_permissions = dict(self.permissions)
        self.repository = {"id": 1, "owner": {"id": 2}, "private": False}
        self.app = {"id": 4, "slug": "valuetrace-pilot"}
        self.installation = {
            "id": 3,
            "app_id": 4,
            "account": {"id": 2},
            "suspended_at": None,
            "repository_selection": "selected",
            "permissions": self.permissions,
        }
        self.deliveries = [
            self.attempt(10, DELIVERY, 202),
            self.attempt(11, DELIVERY, 200, redelivery=True),
            self.attempt(12, OTHER_DELIVERY, 503),
        ]
        self.token_posts = 0

    def attempt(self, identifier, guid, status, *, redelivery=False):
        return {
            "id": identifier,
            "guid": guid,
            "installation_id": 3,
            "repository_id": 1,
            "delivered_at": timestamp(self.clock.now),
            "status_code": status,
            "redelivery": redelivery,
            "event": "pull_request",
            "action": "synchronize",
        }

    def send(self, request):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        self.calls.append(request)
        parsed = urlsplit(request.url)
        assert parsed.scheme == "https" and parsed.netloc == "api.github.com"
        token = dict(request.headers)["Authorization"].removeprefix("Bearer ")
        if parsed.path != "/installation/repositories":
            header, claims, signed = token.split(".")

            def decode(value):
                return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))

            self.public.verify(
                decode(signed),
                (header + "." + claims).encode(),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
            assert json.loads(decode(header)) == {"alg": "RS256", "typ": "JWT"}
            claim_data = json.loads(decode(claims))
            assert set(claim_data) == {"iss", "iat", "exp"} and claim_data["iss"] == "4"
            assert claim_data["iat"] <= self.clock.wall() < claim_data["exp"]
        else:
            assert token == self.token
        status = 200
        if parsed.path == "/app":
            data = self.app
        elif parsed.path == "/app/installations/3":
            data = self.installation
        elif parsed.path == "/app/installations/3/access_tokens":
            assert request.method == "POST"
            assert json.loads(request.body) == {
                "repository_ids": [1],
                "permissions": {"contents": "read", "pull_requests": "read"},
            }
            self.token_posts += 1
            status, data = (
                201,
                {
                    "token": self.token,
                    "permissions": self.token_permissions,
                    "repositories": [self.repository],
                    "expires_at": timestamp(self.clock.wall() + 3600),
                },
            )
        elif parsed.path == "/installation/repositories":
            data = {"total_count": 1, "repositories": [self.repository]}
        elif parsed.path == "/app/hook/deliveries":
            assert request.method == "GET"
            data = self.deliveries
        else:
            raise AssertionError("UNEXPECTED_SYNTHETIC_ROUTE")
        return HTTPResponse(status, body=json.dumps(data).encode())


def authentication_fixture():
    import hashlib

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    clock, scope = Clock(), PilotScope(4, "valuetrace-pilot", 3, 1, 2)
    identity = IssuerIdentity("pilot-read-controller", 4, "synthetic-rsa")
    native = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key = LocalRSAKey(
        native.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    source = PinnedAppKeySource((AppSigningKey(identity, key.spki_der, key),))
    policy = AppSigningPolicy(
        identity, hashlib.sha256(key.spki_der).hexdigest(), clock.now - 60, clock.now + 3600
    )
    signers = RS256SignerProvider(policies=(policy,), source=source, clock=clock.wall)
    http = SyntheticGitHubHTTP(clock, native.public_key())
    issuer = PilotReadIssuer(
        scope=scope,
        identity=identity,
        signers=signers,
        transport=http,
        enabled=True,
        clock=clock.wall,
        monotonic=clock.monotonic,
    )
    return scope, issuer, http, key


async def request(
    app,
    body,
    *,
    signed=None,
    guid=DELIVERY,
    event="pull_request",
    headers=None,
    chunks=None,
    on_ack=None,
):
    pairs = (
        headers
        if headers is not None
        else [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"x-hub-signature-256", (signature(body) if signed is None else signed).encode()),
            (b"x-github-delivery", guid.encode()),
            (b"x-github-event", event.encode()),
        ]
    )
    messages = iter(chunks if chunks is not None else [{"type": "http.request", "body": body}])
    sent = []

    async def receive():
        return next(messages)

    async def send(message):
        if message["type"] == "http.response.start" and on_ack is not None:
            on_ack(message)
        sent.append(message)

    await app(
        {"type": "http", "method": "POST", "path": "/pilot-capture", "headers": pairs},
        receive,
        send,
    )
    return sent[0]["status"], json.loads(sent[1]["body"])


def simulate():
    scope, issuer, http, key = authentication_fixture()
    token = issuer.issue()
    assert token.scope == scope
    body = raw(
        dict(payload(now=int(time.time())), unnecessary_personal_field="PRIVATE_PAYLOAD_CANARY")
    )
    with tempfile.TemporaryDirectory(prefix="valuetrace-pilot-capture-") as private:
        path = Path(private) / "capture.sqlite3"
        ledger = SQLiteCaptureLedger.provision(path, scope=scope)
        app = PilotCaptureASGI(ledger=ledger, secret=Secret(SECRET), enabled=True)
        ack_verified = []

        def ack(message):
            if message["status"] in (200, 202):
                assert ledger.records()[0].guid == DELIVERY
                ack_verified.append(True)

        with patch(
            "helm_valuetrace.github_pr.app_dispatch.dispatch_once",
            side_effect=AssertionError("DISPATCH_CALLED"),
        ) as dispatch:
            accepted = asyncio.run(request(app, body, on_ack=ack))
            invalid = asyncio.run(request(app, body, signed="sha256=" + "0" * 64))
            duplicate = asyncio.run(request(app, body, on_ack=ack))
            restarted = SQLiteCaptureLedger(path, scope=scope, database_id=ledger.database_id)
            correlations = correlate_deliveries(
                reader=issuer.delivery_reader(),
                ledger=restarted,
                deadline=http.clock.monotonic() + 8,
                cancellation=Cancellation(),
            )
            assert any(
                c.guid == OTHER_DELIVERY and c.disposition == "missing_event" for c in correlations
            )
            saved = path.with_suffix(".saved")
            path.rename(saved)
            unavailable = asyncio.run(request(app, body))
            saved.rename(path)
            assert not dispatch.called
        assert (
            accepted[0] == 202
            and invalid[0] == 401
            and duplicate[0] == 200
            and unavailable[0] == 503
        )
        assert b"PRIVATE_PAYLOAD_CANARY" not in path.read_bytes() and body not in path.read_bytes()
        http.token_permissions["actions"] = "read"
        excessive = None
        try:
            issuer.issue()
        except PilotError as error:
            excessive = error.code
        assert excessive == "INVALID_PERMISSION"
        disabled = publish_report(
            "{}", expected_context=None, bot=None, artifact_id=0, client=None, enabled=False
        )
        assert disabled.status == "disabled"
        publication = publish_report(
            "{}", expected_context=None, bot=None, artifact_id=0, client=None, enabled=True
        )
        assert publication.status == "rejected"
        assert publication.diagnostic == "LIVE_PUBLICATION_DISABLED"
        result = {
            "classification": "SYNTHETIC_OFFLINE",
            "accepted_http": accepted[0],
            "persisted_before_ack": bool(ack_verified),
            "invalid_signature_http": invalid[0],
            "duplicate_http": duplicate[0],
            "receipts_after_restart": restarted.records()[0].receipts,
            "missed_deliveries_detected": sum(
                c.disposition == "missing_event" for c in correlations
            ),
            "storage_failure_http": unavailable[0],
            "excessive_permission": excessive,
            "analysis_dispatch_calls": 0,
            "publication": publication.diagnostic,
            "raw_payload_persisted": False,
            "real_tokens_issued": 0,
            "network_calls": 0,
            "authentic_github_verified": False,
            "live_capture": "AUTHORIZATION_REQUIRED",
            "production": "NO-GO",
        }
    token.close()
    key.close()
    return result


if __name__ == "__main__":
    print(json.dumps(simulate(), indent=2))
