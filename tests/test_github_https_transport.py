"""Native local TLS and mocked I/O adversaries. No GitHub or external network calls."""

from __future__ import annotations

import copy
import json
import pickle
import ssl
import subprocess
import threading
import time
import traceback
from dataclasses import asdict, replace
from unittest.mock import patch

import pytest

from helm_valuetrace.github_pr.https_transport import (
    BoundedGitHubResolver,
    DirectGitHubDialer,
    GitHubHTTPSTransport,
    HTTPSPolicy,
    HTTPSTransportError,
)
from helm_valuetrace.github_pr.rest_models import HTTPRequest, HTTPResponse
from tests.signing_transport_fixtures import certificate_fixture, local_transport

CANARY = "TLS_BEARER_CANARY_dc14f0"


def request(
    *,
    url="https://api.github.com/app",
    timeout=3,
    maximum=1024,
    headers=None,
    body=None,
    follow=False,
    method="GET",
):
    return HTTPRequest(
        method,
        url,
        headers or (("Authorization", "Bearer " + CANARY),),
        body,
        timeout,
        maximum,
        follow,
    )


def reject(operation, code=None):
    with pytest.raises(HTTPSTransportError) as caught:
        operation()
    if code:
        assert caught.value.code == code
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    assert CANARY not in "".join(traceback.format_exception(caught.value))
    return caught.value


@pytest.fixture(scope="module")
def local_certificate(tmp_path_factory):
    return certificate_fixture(tmp_path_factory.mktemp("tls") / "certificates")


def test_real_local_tls_certificate_hostname_and_response_verification(local_certificate):
    ca, context = local_certificate
    transport, dialer = local_transport(
        ca, context, lambda _r: HTTPResponse(200, body=b'{"id":456}')
    )
    response = transport.send(request())
    dialer.join()
    assert response.status == 200 and response.body == b'{"id":456}'
    assert dialer.calls == [("api.github.com", 443)] and len(dialer.requests) == 1
    assert not dialer.errors


def test_transport_disabled_by_default_before_any_connect(local_certificate):
    ca, _context = local_certificate
    dialer = type("NoConnect", (), {"connect": lambda *args: pytest.fail("disabled connection")})()
    transport = GitHubHTTPSTransport(policy=HTTPSPolicy(ca_bundle=ca), dialer=dialer)
    reject(lambda: transport.send(request()), "HTTPS_DISABLED")


@pytest.mark.parametrize(
    "url",
    [
        "http://api.github.com/app",
        "https://evil.invalid/app",
        "https://api.github.com.evil.invalid/app",
        "https://api.github.com@evil.invalid/app",
        "https://token@api.github.com/app",
        "https://api.github.com:443/app",
        "https://127.0.0.1/app",
        "https://api.github.com/app#fragment",
        "https://api.github.com/app\r\nX-Evil: secret",
        "https://api.github.com/app%0d%0aX-Evil",
        "https://api.github.com\\evil.invalid/app",
        "https://API.GITHUB.COM/app",
    ],
)
def test_unauthorized_origin_rejected_before_connect(local_certificate, url):
    ca, context = local_certificate
    transport, dialer = local_transport(ca, context, lambda _r: HTTPResponse(200, body=b"{}"))
    reject(lambda: transport.send(request(url=url)), "UNAUTHORIZED_ORIGIN")
    assert not dialer.calls


@pytest.mark.parametrize(
    "headers",
    [
        (("Authorization", "Bearer " + CANARY), ("Proxy-Authorization", CANARY)),
        (("Authorization", "Bearer " + CANARY), ("Cookie", CANARY)),
        (("Authorization", "Bearer " + CANARY), ("Host", "evil.invalid")),
        (("Authorization", "Bearer " + CANARY), ("Content-Length", "999")),
        (("Authorization", "Bearer " + CANARY), ("Transfer-Encoding", "chunked")),
        (("Authorization", "Bearer " + CANARY), ("authorization", "Bearer other")),
        (("Authorization", "Bearer " + CANARY + "\r\nX-Evil: secret"),),
        (("Authorization", "Bearer x x"),),
        (("Accept", "application/json"),),
    ],
)
def test_header_injection_and_credential_forwarding_rejected(local_certificate, headers):
    ca, context = local_certificate
    transport, dialer = local_transport(ca, context, lambda _r: HTTPResponse(200, body=b"{}"))
    reject(lambda: transport.send(request(headers=headers)), "INVALID_HTTP_REQUEST")
    assert not dialer.calls


@pytest.mark.parametrize("kind", ["wrong-host", "expired", "untrusted-ca"])
def test_native_tls_certificate_failures_and_hostname_validation(tmp_path, local_certificate, kind):
    ca, context = local_certificate
    if kind == "wrong-host":
        ca, context = certificate_fixture(tmp_path / "wrong-host", hostname="evil.invalid")
    elif kind == "expired":
        ca, context = certificate_fixture(tmp_path / "expired", expired=True)
    else:
        ca, _unused_context = certificate_fixture(tmp_path / "other-ca")
    transport, dialer = local_transport(ca, context, lambda _r: HTTPResponse(200, body=b"{}"))
    reject(lambda: transport.send(request()), "TLS_VERIFICATION_FAILED")
    dialer.join()
    assert not dialer.requests


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_malicious_redirects_never_forward_credentials(local_certificate, status):
    ca, context = local_certificate
    response = (
        f"HTTP/1.1 {status} Found\r\nLocation: https://evil.invalid/{CANARY}\r\n"
        "Content-Length: 0\r\n\r\n"
    ).encode()
    transport, dialer = local_transport(ca, context, lambda _r: response)
    reject(lambda: transport.send(request()), "REDIRECT_REJECTED")
    dialer.join()
    assert len(dialer.calls) == 1
    reject(lambda: transport.send(request(follow=True)), "INVALID_HTTP_REQUEST")
    assert len(dialer.calls) == 1


def test_proxy_and_ca_environment_injection_is_ignored(local_certificate, monkeypatch):
    ca, context = local_certificate
    for name in [
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ]:
        monkeypatch.setenv(name, "http://" + CANARY + "@evil.invalid:8123")
    monkeypatch.setenv("SSL_CERT_FILE", "/does-not-exist/attacker.pem")
    monkeypatch.setenv("SSL_CERT_DIR", "/does-not-exist/attacker")
    transport, dialer = local_transport(ca, context, lambda _r: HTTPResponse(200, body=b"{}"))
    assert transport.send(request()).body == b"{}"
    dialer.join()
    assert dialer.calls == [("api.github.com", 443)]
    # Default trust uses the compiled OS paths, not environment overrides either.
    assert GitHubHTTPSTransport()


def test_missing_all_compiled_trust_paths_fails_closed(monkeypatch):
    paths = ssl.get_default_verify_paths()._replace(
        openssl_cafile="/does-not-exist/compiled-ca.pem",
        openssl_capath="/does-not-exist/compiled-ca-directory",
    )
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: paths)
    reject(lambda: GitHubHTTPSTransport(), "INVALID_HTTPS_POLICY")


@pytest.mark.parametrize(
    "response,code",
    [
        (b"HTTP/1.1 200 OK\r\nContent-Length: 99999\r\n\r\n", "RESPONSE_LIMIT"),
        (b"HTTP/1.1 200 OK\r\n\r\n" + b"x" * 1025, "RESPONSE_LIMIT"),
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nFFFF\r\n", "RESPONSE_LIMIT"),
        (b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\n{}", "INVALID_HTTP_RESPONSE"),
        (
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\ncontent-length: 2\r\n\r\n{}",
            "INVALID_HTTP_RESPONSE",
        ),
        (
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nTransfer-Encoding: chunked\r\n\r\n{}",
            "INVALID_HTTP_RESPONSE",
        ),
        (
            b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: 2\r\n\r\n{}",
            "INVALID_HTTP_RESPONSE",
        ),
        (b"HTTP/1.1 200 OK\r\n Folded: evil\r\n\r\n{}", "INVALID_HTTP_RESPONSE"),
        (b"HTTP/1.1 100 Continue\r\n\r\n", "INVALID_HTTP_RESPONSE"),
        (b"HTTP/2 200 OK\r\n\r\n{}", "INVALID_HTTP_RESPONSE"),
    ],
)
def test_http_framing_and_response_size_limits(local_certificate, response, code):
    ca, context = local_certificate
    transport, dialer = local_transport(ca, context, lambda _r: response)
    reject(lambda: transport.send(request()), code)
    dialer.join()


@pytest.mark.parametrize(
    "response",
    [
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n",
        b"HTTP/1.0 200 OK\r\n\r\n{}",
    ],
)
def test_bounded_chunked_and_close_delimited_responses(local_certificate, response):
    ca, context = local_certificate
    transport, dialer = local_transport(ca, context, lambda _r: response)
    assert transport.send(request()).body == b"{}"
    dialer.join()


def test_header_and_outgoing_request_limits(local_certificate):
    ca, context = local_certificate
    policy = HTTPSPolicy(ca_bundle=ca, max_header_bytes=512, max_request_bytes=512)
    transport, dialer = local_transport(
        ca,
        context,
        lambda _r: b"HTTP/1.1 200 OK\r\nX-Large: " + b"x" * 1024 + b"\r\n\r\n{}",
        policy=policy,
    )
    reject(lambda: transport.send(request()), "RESPONSE_LIMIT")
    dialer.join()
    before = len(dialer.calls)
    reject(lambda: transport.send(request(method="POST", body=b"x" * 513)), "INVALID_HTTP_REQUEST")
    assert len(dialer.calls) == before


def test_native_response_timeout_is_bounded_and_sanitized(local_certificate):
    ca, context = local_certificate
    release = threading.Event()

    def handler(_request):
        release.wait(timeout=1)
        return HTTPResponse(200, body=b"{}")

    transport, dialer = local_transport(ca, context, handler)
    start = time.monotonic()
    try:
        reject(lambda: transport.send(request(timeout=0.05)), "DEADLINE_EXCEEDED")
        assert time.monotonic() - start < 1
    finally:
        release.set()
        dialer.join()


class FakeTLSConnection:
    def __init__(self, *, delay=0, data=b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}"):
        self.now, self.delay, self.data, self.closed, self.timeouts = 0.0, delay, data, False, []

    def clock(self):
        return self.now

    def settimeout(self, value):
        self.timeouts.append(value)

    def do_handshake(self):
        pass

    def selected_alpn_protocol(self):
        return "http/1.1"

    def send(self, data):
        return len(data)

    def recv(self, maximum):
        self.now += self.delay
        data, self.data = self.data[:maximum], self.data[maximum:]
        return data

    def close(self):
        self.closed = True


def fake_transport(connection, local_certificate):
    ca, _context = local_certificate
    context = type("MockTLS", (), {"wrap_socket": lambda _s, _raw, **kwargs: connection})()
    dialer = type("MockDialer", (), {"connect": lambda *args: connection})()
    with patch("helm_valuetrace.github_pr.https_transport._tls_context", return_value=context):
        return GitHubHTTPSTransport(
            enabled=True,
            policy=HTTPSPolicy(ca_bundle=ca),
            dialer=dialer,
            monotonic=connection.clock,
        )


def test_total_deadline_rejects_slow_headers_even_when_each_read_is_quick(local_certificate):
    connection = FakeTLSConnection(delay=0.02)
    transport = fake_transport(connection, local_certificate)
    reject(lambda: transport.send(request(timeout=0.1)), "DEADLINE_EXCEEDED")
    assert connection.closed and max(connection.timeouts) <= 0.1


@pytest.mark.parametrize("phase", ["handshake", "write", "body"])
def test_absolute_deadline_in_every_io_phase(local_certificate, phase):
    connection = FakeTLSConnection()
    if phase == "handshake":
        connection.do_handshake = lambda: setattr(connection, "now", 4)
    elif phase == "write":

        def slow_send(data):
            connection.now += 4
            return len(data)

        connection.send = slow_send
    else:
        original = connection.recv

        def slow_body(maximum):
            if connection.data == b"{}":
                connection.now += 4
            return original(maximum)

        connection.recv = slow_body
    transport = fake_transport(connection, local_certificate)
    reject(lambda: transport.send(request(timeout=3)), "DEADLINE_EXCEEDED")
    assert connection.closed


def test_tls_protocol_failure_does_not_fall_back_or_send_credentials(local_certificate):
    connection = FakeTLSConnection()
    connection.do_handshake = lambda: (_ for _ in ()).throw(ssl.SSLError(CANARY))
    connection.send = lambda _data: pytest.fail("TLS failure must precede credential transmission")
    transport = fake_transport(connection, local_certificate)
    reject(lambda: transport.send(request()), "TLS_FAILED")
    assert connection.closed


def test_unclean_tls_eof_cannot_terminate_a_close_delimited_body(local_certificate):
    connection = FakeTLSConnection(data=b"HTTP/1.0 200 OK\r\n\r\n{}")
    original = connection.recv

    def truncated_recv(maximum):
        if not connection.data:
            raise ssl.SSLEOFError(CANARY)
        return original(maximum)

    connection.recv = truncated_recv
    transport = fake_transport(connection, local_certificate)
    reject(lambda: transport.send(request()), "TLS_FAILED")
    assert connection.closed


def test_native_unclean_tls_eof_is_rejected_despite_a_valid_json_prefix(local_certificate):
    ca, context = local_certificate
    transport, dialer = local_transport(
        ca,
        context,
        lambda _r: b"HTTP/1.0 200 OK\r\n\r\n{}",
        graceful_close=False,
    )
    error = reject(lambda: transport.send(request()))
    assert error.code in ("TLS_FAILED", "CONNECTION_FAILED")
    dialer.join()


def test_connection_timeout_and_failures_are_sanitized(local_certificate):
    ca, _context = local_certificate
    for error, code in [
        (TimeoutError(CANARY), "DEADLINE_EXCEEDED"),
        (OSError(CANARY), "CONNECTION_FAILED"),
    ]:
        dialer = type("Failure", (), {"connect": lambda *args, e=error: (_ for _ in ()).throw(e)})()
        transport = GitHubHTTPSTransport(
            enabled=True, policy=HTTPSPolicy(ca_bundle=ca), dialer=dialer
        )
        reject(lambda t=transport: t.send(request()), code)


class FakeDNSProcess:
    def __init__(self, output=b'["140.82.114.6"]', error=None):
        self.output, self.error, self.returncode, self.killed, self.waited = (
            output,
            error,
            0,
            False,
            False,
        )

    def communicate(self, timeout):
        if self.error:
            self.returncode = None
            raise self.error
        return self.output, None

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed, self.returncode = True, -9

    def wait(self):
        self.waited = True
        return self.returncode


@pytest.mark.parametrize(
    "output",
    [
        b"[]",
        b'["127.0.0.1"]',
        b'["169.254.169.254"]',
        b'["::1"]',
        b'["224.0.0.1"]',
        b"[true]",
        b"{}",
        b"x" * 1025,
    ],
)
def test_dns_results_cannot_target_private_or_malformed_addresses(output):
    process = FakeDNSProcess(output)
    with patch("helm_valuetrace.github_pr.https_transport.subprocess.Popen", return_value=process):
        reject(lambda: BoundedGitHubResolver().resolve(deadline=10, monotonic=lambda: 0))
    assert process.waited


def test_dns_resolution_timeout_kills_and_reaps_helper_without_credentials():
    process = FakeDNSProcess(error=subprocess.TimeoutExpired("private", 1))
    with patch(
        "helm_valuetrace.github_pr.https_transport.subprocess.Popen", return_value=process
    ) as launch:
        reject(
            lambda: BoundedGitHubResolver().resolve(deadline=1, monotonic=lambda: 0),
            "DEADLINE_EXCEEDED",
        )
    assert process.killed and process.waited
    assert launch.call_args.kwargs["env"] == {"LANG": "C", "LC_ALL": "C"}
    assert CANARY not in repr(launch.call_args)


def test_direct_connector_uses_only_public_ip_with_deadline(local_certificate):
    connection = FakeTLSConnection()
    resolver = type("Resolver", (), {"resolve": lambda *args, **kwargs: ("140.82.114.6",)})()
    connection.connect = lambda target: setattr(connection, "target", target)
    with patch("helm_valuetrace.github_pr.https_transport.socket.socket", return_value=connection):
        assert (
            DirectGitHubDialer(resolver=resolver).connect(
                "api.github.com", 443, 5, connection.clock
            )
            is connection
        )
    assert connection.target == ("140.82.114.6", 443) and connection.timeouts == [5]


def test_wire_objects_reject_generic_serialization_and_do_not_log_credentials(caplog):
    objects = [request(), HTTPResponse(200, (("Secret", CANARY),), CANARY.encode())]
    for wire in objects:
        for operation in [
            lambda w=wire: json.dumps(w),
            lambda w=wire: pickle.dumps(w),
            lambda w=wire: asdict(w),
            lambda w=wire: copy.copy(w),
            lambda w=wire: copy.deepcopy(w),
        ]:
            with pytest.raises(TypeError):
                operation()
        assert CANARY not in repr(wire)
    assert not caplog.text


@pytest.mark.parametrize(
    "changes",
    [
        {"origin": "https://evil.invalid"},
        {"connect_seconds": 0},
        {"read_seconds": True},
        {"total_seconds": float("nan")},
        {"max_header_bytes": 16385},
        {"max_request_bytes": True},
    ],
)
def test_invalid_transport_policy(changes):
    reject(
        lambda: GitHubHTTPSTransport(policy=replace(HTTPSPolicy(), **changes)),
        "INVALID_HTTPS_POLICY",
    )
