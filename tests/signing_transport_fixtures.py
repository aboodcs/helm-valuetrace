"""Real synthetic RSA/TLS; fictional GitHub API over AF_UNIX socket pairs only."""

from __future__ import annotations

import base64
import contextlib
import datetime
import hashlib
import json
import socket
import ssl
import threading
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from helm_valuetrace.github_pr.app_signing import (
    AppSigningKey,
    AppSigningPolicy,
    LocalRSAKey,
    PinnedAppKeySource,
    RS256SignerProvider,
)
from helm_valuetrace.github_pr.https_transport import GitHubHTTPSTransport, HTTPSPolicy
from helm_valuetrace.github_pr.issuer import GitHubAppCredentialIssuer
from helm_valuetrace.github_pr.issuer_models import (
    AppIdentity,
    AppJWTClaims,
    CredentialRequest,
    IssuerIdentity,
)
from helm_valuetrace.github_pr.producer_identity import CredentialScopePolicy
from helm_valuetrace.github_pr.rest_models import HTTPRequest, HTTPResponse, RESTPolicy
from tests.credential_fixtures import IssuanceHTTP
from tests.test_github_pr import BOT


def pem(private, *, traditional=False):
    return private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL
        if traditional
        else serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def signer_fixture(private, identity, clock):
    key = LocalRSAKey(pem(private))
    record = AppSigningKey(identity, key.spki_der, key)
    policy = AppSigningPolicy(
        identity,
        hashlib.sha256(key.spki_der).hexdigest(),
        int(clock.wall()) - 60,
        int(clock.wall()) + 3600,
    )
    source = PinnedAppKeySource((record,))
    return (
        RS256SignerProvider(policies=(policy,), source=source, clock=clock.wall),
        key,
        policy,
        source,
    )


def decode(segment):
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


class IndependentlyVerifiedAppHTTP(IssuanceHTTP):
    """Fictional API independently checks JWT RSA signatures before its canned exchange."""

    def __init__(self, context, clock, private, app_id):
        super().__init__(context, clock)
        self.__public = serialization.load_der_public_key(
            private.public_key().public_bytes(
                serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
            )
        )
        self.__app_id, self.verified_jwts = app_id, 0

    def send(self, request):
        if request.url in (
            "https://api.github.com/app",
            "https://api.github.com/app/installations/41",
        ) or request.url.endswith("/access_tokens"):
            token = dict(request.headers)["Authorization"].removeprefix("Bearer ")
            header, payload, signature = token.split(".")
            self.__public.verify(
                decode(signature),
                (header + "." + payload).encode(),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
            assert json.loads(decode(header)) == {"alg": "RS256", "typ": "JWT"}
            claims = json.loads(decode(payload))
            assert set(claims) == {"iss", "iat", "exp"}
            AppJWTClaims(**claims).validate(self.__app_id, int(self.clock.wall()), 0)
            self.verified_jwts += 1
            self.expected_app_jwt = token
        return super().send(request)


def certificate_fixture(directory: Path, *, hostname="api.github.com", expired=False):
    directory.mkdir(mode=0o700)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.datetime.now(datetime.timezone.utc)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ValueTrace synthetic local CA")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(hours=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(False, False, False, False, False, True, True, False, False),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    server_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
    server = (
        x509.CertificateBuilder()
        .subject_name(server_subject)
        .issuer_name(subject)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=2))
        .not_valid_after(
            now - datetime.timedelta(days=1) if expired else now + datetime.timedelta(hours=1)
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False)
        .add_extension(
            x509.KeyUsage(True, False, True, False, False, False, False, False, False),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(server_key.public_key()), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    for name, data in (
        ("ca.pem", ca.public_bytes(serialization.Encoding.PEM)),
        ("server.pem", server.public_bytes(serialization.Encoding.PEM)),
        ("server-key.pem", pem(server_key)),
    ):
        path = directory / name
        path.write_bytes(data)
        path.chmod(0o600)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(directory / "server.pem", directory / "server-key.pem")
    context.set_alpn_protocols(["http/1.1"])
    return directory / "ca.pem", context


class LocalTLSDialer:
    """TLS socket-pair connector: no DNS, TCP connect, IP bind or external network."""

    def __init__(self, server_context, handler, *, graceful_close=True):
        self.context, self.handler = server_context, handler
        self.graceful_close = graceful_close
        self.calls, self.requests, self.errors, self.threads = [], [], [], []

    def connect(self, hostname, port, deadline, monotonic):
        assert hostname == "api.github.com" and port == 443
        self.calls.append((hostname, port))
        client, server = socket.socketpair()
        server.settimeout(5)
        thread = threading.Thread(target=self._serve, args=(server,), daemon=True)
        self.threads.append(thread)
        thread.start()
        return client

    def _serve(self, raw):
        connection = None
        try:
            connection = self.context.wrap_socket(raw, server_side=True)
            data = bytearray()
            while b"\r\n\r\n" not in data:
                block = connection.recv(4096)
                if not block:
                    return
                data.extend(block)
                assert len(data) <= 65536
            head, body = bytes(data).split(b"\r\n\r\n", 1)
            lines = head.decode("ascii").split("\r\n")
            method, target, version = lines[0].split(" ")
            assert version == "HTTP/1.1"
            headers = tuple(tuple(line.split(": ", 1)) for line in lines[1:])
            size = int(dict(headers)["Content-Length"])
            assert size <= 512 * 1024
            while len(body) < size:
                body += connection.recv(min(4096, size - len(body)))
            request = HTTPRequest(
                method, "https://api.github.com" + target, headers, body or None, 5, 512 * 1024
            )
            self.requests.append(request)
            response = self.handler(request)
            if type(response) is HTTPResponse:
                response = (
                    f"HTTP/1.1 {response.status} OK\r\n".encode()
                    + b"".join((k + ": " + v + "\r\n").encode() for k, v in response.headers)
                    + f"Content-Length: {len(response.body)}\r\nConnection: close\r\n\r\n".encode()
                    + response.body
                )
            connection.sendall(response)
        except Exception as error:
            self.errors.append(type(error).__name__)
        finally:
            if connection is not None and self.graceful_close:
                # Send authenticated TLS close_notify. An abrupt socket close is
                # a truncated TLS stream, not a valid HTTP/1.0 body terminator.
                with contextlib.suppress(Exception):
                    connection.unwrap().close()
            with contextlib.suppress(Exception):
                (connection if connection is not None else raw).close()

    def join(self):
        for thread in self.threads:
            thread.join(timeout=6)
            assert not thread.is_alive()


def local_transport(ca, context, handler, *, policy=None, graceful_close=True):
    dialer = LocalTLSDialer(context, handler, graceful_close=graceful_close)
    transport = GitHubHTTPSTransport(
        enabled=True, policy=policy or HTTPSPolicy(ca_bundle=ca), dialer=dialer
    )
    return transport, dialer


def real_issuer_fixture(trust, grant, artifact, private, certificate):
    """Real production signer/transport; only the independent trust/API are synthetic."""
    clock, context = trust.clock, artifact.request.publication.context
    identity = IssuerIdentity("approved-issuer", BOT.app_id, "synthetic-rsa-current")
    request = CredentialRequest(
        "1" * 32,
        AppIdentity(BOT.app_id, "valuetrace", BOT),
        41,
        RESTPolicy(context, BOT, 51, ".github/workflows/analysis.yml", "c" * 40),
        (context.repository_id,),
    )
    signers, key, _policy, _source = signer_fixture(private, identity, clock)
    approvals = trust.approvals.credential_provider(
        grant, artifact=artifact, scope=CredentialScopePolicy(request, identity)
    )
    api = IndependentlyVerifiedAppHTTP(context, clock, private, BOT.app_id)
    api.documents[api.root + "/actions/artifacts/51"].update(
        digest="sha256:" + artifact.archive_sha256,
        size_in_bytes=artifact.archive_bytes,
    )
    transport, dialer = local_transport(*certificate, api.send)
    issuer = GitHubAppCredentialIssuer(
        identity=identity,
        signers=signers,
        approvals=approvals,
        transport=transport,
        clock=clock.wall,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    return issuer, request, api, signers, key, dialer
