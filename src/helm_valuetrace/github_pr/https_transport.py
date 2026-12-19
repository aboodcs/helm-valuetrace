"""Explicit, direct, verified HTTPS for the fixed GitHub REST JSON origin.

No proxies, cookies, redirects, decompression, connection pooling or fallback TLS.
Artifact download/storage streaming retains its separate, unchanged policy.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import math
import re
import socket
import ssl
import subprocess
import sys
import time
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from .client import GitHubAPIError
from .rest_http import ORIGIN
from .rest_models import HTTPRequest, HTTPResponse

_KINDS = {
    "HTTPS_DISABLED": "permission",
    "INVALID_HTTPS_POLICY": "invalid_response",
    "UNAUTHORIZED_ORIGIN": "invalid_response",
    "INVALID_HTTP_REQUEST": "invalid_response",
    "TLS_VERIFICATION_FAILED": "invalid_response",
    "TLS_FAILED": "invalid_response",
    "CONNECTION_FAILED": "temporary",
    "DEADLINE_EXCEEDED": "timeout",
    "REDIRECT_REJECTED": "invalid_response",
    "RESPONSE_LIMIT": "invalid_response",
    "INVALID_HTTP_RESPONSE": "invalid_response",
    "DNS_FAILED": "temporary",
    "HTTPS_FAILED": "temporary",
}


class HTTPSTransportError(GitHubAPIError):
    def __init__(self, code):
        self.code = code if type(code) is str and code in _KINDS else "HTTPS_FAILED"
        super().__init__(_KINDS[self.code])
        self.args = (self.code,)


def _check(condition, code):
    if not condition:
        raise HTTPSTransportError(code)


def _safe(method):
    @wraps(method)
    def call(*args, **kwargs):
        code = "HTTPS_FAILED"
        try:
            return method(*args, **kwargs)
        except HTTPSTransportError as error:
            code = error.code
        except ssl.SSLCertVerificationError:
            code = "TLS_VERIFICATION_FAILED"
        except ssl.SSLError:
            code = "TLS_FAILED"
        except (TimeoutError, subprocess.TimeoutExpired):
            code = "DEADLINE_EXCEEDED"
        except OSError:
            code = "CONNECTION_FAILED"
        except Exception:
            pass
        args = kwargs = None
        raise HTTPSTransportError(code)

    return call


@dataclass(frozen=True)
class HTTPSPolicy:
    origin: str = ORIGIN
    ca_bundle: Path | None = None
    connect_seconds: float = 3.0
    read_seconds: float = 5.0
    total_seconds: float = 30.0
    max_request_bytes: int = 512 * 1024
    max_response_bytes: int = 2 * 1024**2
    max_header_bytes: int = 16 * 1024
    max_headers: int = 100
    chunk_bytes: int = 16 * 1024

    def validate(self):
        _check(type(self.origin) is str and self.origin == ORIGIN, "INVALID_HTTPS_POLICY")
        _check(self.ca_bundle is None or isinstance(self.ca_bundle, Path), "INVALID_HTTPS_POLICY")
        for value, maximum in (
            (self.connect_seconds, 30),
            (self.read_seconds, 30),
            (self.total_seconds, 120),
        ):
            _check(
                type(value) in (int, float) and math.isfinite(value) and 0 < value <= maximum,
                "INVALID_HTTPS_POLICY",
            )
        for value, maximum in (
            (self.max_request_bytes, 512 * 1024),
            (self.max_response_bytes, 2 * 1024**2),
            (self.max_header_bytes, 16 * 1024),
            (self.max_headers, 100),
            (self.chunk_bytes, 64 * 1024),
        ):
            _check(type(value) is int and 0 < value <= maximum, "INVALID_HTTPS_POLICY")


class HTTPSDialer(Protocol):
    def connect(self, hostname: str, port: int, deadline: float, monotonic) -> socket.socket:
        """Trusted connector: enforce DNS/connect deadline. Never receives bearer headers.

        The transport performs TLS/hostname verification itself, including for
        injected local test connectors. A connector cannot disable verification.
        """
        ...


_DNS_CODE = """
import json, socket
rows = socket.getaddrinfo('api.github.com', 443, type=socket.SOCK_STREAM,
                         proto=socket.IPPROTO_TCP)
addresses = []
for family, kind, protocol, name, address in rows:
    if family in (socket.AF_INET, socket.AF_INET6) and address[0] not in addresses:
        addresses.append(address[0])
        if len(addresses) == 8:
            break
print(json.dumps(addresses))
"""


class BoundedGitHubResolver:
    """Killable isolated DNS helper; no unbounded getaddrinfo thread or credential input."""

    @_safe
    def resolve(self, *, deadline, monotonic):
        remaining = deadline - monotonic()
        _check(remaining > 0, "DEADLINE_EXCEEDED")
        # Fixed trusted code, interpreter and hostname; no PR-controlled execution.
        # Isolated interpreter and minimal env exclude proxy/Python/loader injection.
        process = subprocess.Popen(
            [sys.executable, "-I", "-c", _DNS_CODE],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={"LANG": "C", "LC_ALL": "C"},
        )
        try:
            remaining = deadline - monotonic()
            _check(remaining > 0, "DEADLINE_EXCEEDED")
            output, _ = process.communicate(timeout=remaining)
            _check(process.returncode == 0 and len(output) <= 1024, "DNS_FAILED")
            addresses = json.loads(output)
            _check(type(addresses) is list and 1 <= len(addresses) <= 8, "DNS_FAILED")
            for address in addresses:
                _check(type(address) is str and len(address) <= 45, "DNS_FAILED")
                parsed = ipaddress.ip_address(address)
                _check(parsed.is_global and not parsed.is_multicast, "DNS_FAILED")
            _check(monotonic() < deadline, "DEADLINE_EXCEEDED")
            return tuple(addresses)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()


class DirectGitHubDialer:
    def __init__(self, *, resolver=None):
        self.__resolver = resolver if resolver is not None else BoundedGitHubResolver()

    @_safe
    def connect(self, hostname, port, deadline, monotonic):
        _check(hostname == "api.github.com" and port == 443, "UNAUTHORIZED_ORIGIN")
        addresses = self.__resolver.resolve(deadline=deadline, monotonic=monotonic)
        for address in addresses:
            parsed = ipaddress.ip_address(address)
            _check(parsed.is_global and not parsed.is_multicast, "DNS_FAILED")
            connection = socket.socket(
                socket.AF_INET6 if parsed.version == 6 else socket.AF_INET, socket.SOCK_STREAM
            )
            connected = False
            try:
                remaining = deadline - monotonic()
                _check(remaining > 0, "DEADLINE_EXCEEDED")
                connection.settimeout(remaining)
                connection.connect((address, 443))
                _check(monotonic() < deadline, "DEADLINE_EXCEEDED")
                connected = True
                return connection
            except OSError:
                if monotonic() >= deadline:
                    raise HTTPSTransportError("DEADLINE_EXCEEDED") from None
            finally:
                if not connected:
                    connection.close()
        raise HTTPSTransportError("CONNECTION_FAILED")


def _tls_context(policy):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.verify_flags |= ssl.VERIFY_X509_STRICT
    context.options |= ssl.OP_NO_COMPRESSION
    if policy.ca_bundle is not None:
        context.load_verify_locations(cafile=str(policy.ca_bundle))
    else:
        paths = ssl.get_default_verify_paths()
        # Use compiled OS trust paths, without SSL_CERT_FILE/SSL_CERT_DIR overrides.
        cafile = paths.openssl_cafile
        capath = paths.openssl_capath
        cafile = cafile if cafile is not None and Path(cafile).is_file() else None
        capath = capath if capath is not None and Path(capath).is_dir() else None
        _check(cafile is not None or capath is not None, "INVALID_HTTPS_POLICY")
        context.load_verify_locations(cafile=cafile, capath=capath)
    context.set_alpn_protocols(["http/1.1"])
    return context


class GitHubHTTPSTransport:
    """Opt-in REST transport. A request timeout bounds the entire operation.

    Independent absolute deadlines are checked for DNS/TCP/TLS, write and every
    response read, including one-byte slow headers and chunk framing. No retries
    are performed here; the existing REST layer owns bounded GET-only retries.
    """

    @_safe
    def __init__(
        self, *, enabled=False, policy=HTTPSPolicy(), dialer=None, monotonic=time.monotonic
    ):
        _check(type(enabled) is bool and type(policy) is HTTPSPolicy, "INVALID_HTTPS_POLICY")
        policy.validate()
        self.__enabled, self.__policy = enabled, policy
        self.__dialer = dialer if dialer is not None else DirectGitHubDialer()
        self.__monotonic, self.__context = monotonic, _tls_context(policy)

    def __repr__(self):
        return "<explicit verified GitHub HTTPS transport>"

    def _now(self):
        value = self.__monotonic()
        _check(type(value) in (int, float) and math.isfinite(value), "DEADLINE_EXCEEDED")
        return value

    def _remaining(self, deadline, maximum):
        remaining = deadline - self._now()
        _check(remaining > 0, "DEADLINE_EXCEEDED")
        return min(remaining, maximum)

    def _wire(self, request):
        policy = self.__policy
        _check(type(request) is HTTPRequest, "INVALID_HTTP_REQUEST")
        _check(
            type(request.url) is str
            and 0 < len(request.url) <= 4096
            and all(33 <= ord(c) <= 126 for c in request.url)
            and "\\" not in request.url
            and not re.search(r"%(?:0[0-9a-f]|1[0-9a-f]|7f|5c)", request.url, re.I),
            "UNAUTHORIZED_ORIGIN",
        )
        parsed = urlsplit(request.url)
        _check(
            parsed.scheme == "https"
            and parsed.netloc == "api.github.com"
            and not parsed.fragment
            and not parsed.username
            and not parsed.password,
            "UNAUTHORIZED_ORIGIN",
        )
        _check(
            parsed.path.startswith("/")
            and re.fullmatch(r"[A-Za-z0-9_./%+-]+", parsed.path)
            and ".." not in parsed.path,
            "INVALID_HTTP_REQUEST",
        )
        _check(
            not parsed.query
            or re.fullmatch(r"per_page=[1-9][0-9]{0,2}&page=[1-9][0-9]{0,3}", parsed.query),
            "INVALID_HTTP_REQUEST",
        )
        _check(
            type(request.method) is str
            and request.method in ("GET", "POST", "PATCH")
            and request.follow_redirects is False,
            "INVALID_HTTP_REQUEST",
        )
        _check(
            type(request.timeout) in (int, float)
            and math.isfinite(request.timeout)
            and 0 < request.timeout <= 120,
            "INVALID_HTTP_REQUEST",
        )
        _check(
            type(request.max_response_bytes) is int and request.max_response_bytes > 0,
            "INVALID_HTTP_REQUEST",
        )
        _check(request.body is None or type(request.body) is bytes, "INVALID_HTTP_REQUEST")
        _check(
            type(request.headers) is tuple and 1 <= len(request.headers) <= policy.max_headers,
            "INVALID_HTTP_REQUEST",
        )
        allowed = {"authorization", "accept", "x-github-api-version", "user-agent", "content-type"}
        seen, wire_headers = set(), []
        for pair in request.headers:
            _check(
                type(pair) is tuple and len(pair) == 2 and all(type(s) is str for s in pair),
                "INVALID_HTTP_REQUEST",
            )
            name, value = pair
            _check(
                name.lower() in allowed
                and name.lower() not in seen
                and re.fullmatch(r"[A-Za-z0-9-]+", name)
                and all(32 <= ord(c) <= 126 for c in value),
                "INVALID_HTTP_REQUEST",
            )
            _check(len(name) + len(value) <= policy.max_header_bytes, "INVALID_HTTP_REQUEST")
            if name.lower() == "authorization":
                _check(re.fullmatch(r"Bearer [!-~]+", value), "INVALID_HTTP_REQUEST")
            seen.add(name.lower())
            wire_headers.append(name + ": " + value)
        _check("authorization" in seen, "INVALID_HTTP_REQUEST")
        body = request.body or b""
        _check(request.method != "GET" or not body, "INVALID_HTTP_REQUEST")
        target = parsed.path + ("?" + parsed.query if parsed.query else "")
        head = (
            f"{request.method} {target} HTTP/1.1\r\nHost: api.github.com\r\n"
            + "\r\n".join(wire_headers)
            + "\r\nConnection: close\r\nAccept-Encoding: identity\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n"
        ).encode("ascii")
        _check(
            len(head) <= policy.max_header_bytes
            and len(head) + len(body) <= policy.max_request_bytes,
            "INVALID_HTTP_REQUEST",
        )
        return head, body, min(request.max_response_bytes, policy.max_response_bytes)

    def _recv(self, connection, maximum, deadline):
        connection.settimeout(self._remaining(deadline, self.__policy.read_seconds))
        chunk = connection.recv(maximum)
        self._remaining(deadline, self.__policy.read_seconds)
        _check(type(chunk) is bytes and len(chunk) <= maximum, "INVALID_HTTP_RESPONSE")
        return chunk

    def _line(self, connection, maximum, deadline):
        line = bytearray()
        while len(line) < maximum:
            chunk = self._recv(connection, 1, deadline)
            _check(bool(chunk), "INVALID_HTTP_RESPONSE")
            line.extend(chunk)
            if line.endswith(b"\r\n"):
                return bytes(line)
        raise HTTPSTransportError("RESPONSE_LIMIT")

    def _exact(self, connection, size, deadline):
        body = bytearray()
        while len(body) < size:
            block = self._recv(
                connection, min(self.__policy.chunk_bytes, size - len(body)), deadline
            )
            _check(bool(block), "INVALID_HTTP_RESPONSE")
            body.extend(block)
        return bytes(body)

    def _response(self, connection, maximum, deadline):
        status_line = self._line(connection, min(512, self.__policy.max_header_bytes), deadline)
        match = re.fullmatch(rb"HTTP/1\.[01] ([1-5][0-9]{2}) [\x20-\x7e]*\r\n", status_line)
        _check(match is not None, "INVALID_HTTP_RESPONSE")
        status = int(match[1])
        _check(status >= 200, "INVALID_HTTP_RESPONSE")
        pairs, values, used = [], {}, len(status_line)
        while True:
            available = self.__policy.max_header_bytes - used
            _check(available >= 2, "RESPONSE_LIMIT")
            line = self._line(connection, available, deadline)
            used += len(line)
            if line == b"\r\n":
                break
            _check(len(pairs) < self.__policy.max_headers, "RESPONSE_LIMIT")
            match = re.fullmatch(rb"([A-Za-z0-9-]+): *([^\r\n]*)\r\n", line)
            _check(match is not None, "INVALID_HTTP_RESPONSE")
            name, value = match[1].decode("ascii"), match[2].decode("latin-1").strip(" ")
            _check(
                all(ord(c) >= 32 and ord(c) != 127 for c in value) and name.lower() not in values,
                "INVALID_HTTP_RESPONSE",
            )
            pairs.append((name, value))
            values[name.lower()] = value
        _check(not 300 <= status < 400, "REDIRECT_REJECTED")
        _check(
            values.get("content-encoding", "identity").lower() == "identity",
            "INVALID_HTTP_RESPONSE",
        )
        length, transfer = values.get("content-length"), values.get("transfer-encoding")
        _check(length is None or transfer is None, "INVALID_HTTP_RESPONSE")
        if length is not None:
            _check(re.fullmatch(r"[0-9]{1,20}", length), "INVALID_HTTP_RESPONSE")
            size = int(length)
            _check(size <= maximum, "RESPONSE_LIMIT")
            body = self._exact(connection, size, deadline)
        elif transfer is not None:
            _check(transfer.lower() == "chunked", "INVALID_HTTP_RESPONSE")
            body = bytearray()
            for _ in range(4096):
                line = self._line(connection, 128, deadline)
                _check(re.fullmatch(rb"[0-9A-Fa-f]{1,16}\r\n", line), "INVALID_HTTP_RESPONSE")
                size = int(line.strip(), 16)
                _check(size <= maximum - len(body), "RESPONSE_LIMIT")
                if size == 0:
                    _check(self._line(connection, 2, deadline) == b"\r\n", "INVALID_HTTP_RESPONSE")
                    break
                body.extend(self._exact(connection, size, deadline))
                _check(self._exact(connection, 2, deadline) == b"\r\n", "INVALID_HTTP_RESPONSE")
            else:
                raise HTTPSTransportError("RESPONSE_LIMIT")
            body = bytes(body)
        else:
            body = bytearray()
            while True:
                chunk = self._recv(
                    connection, min(self.__policy.chunk_bytes, maximum - len(body) + 1), deadline
                )
                if not chunk:
                    break
                _check(len(body) + len(chunk) <= maximum, "RESPONSE_LIMIT")
                body.extend(chunk)
            body = bytes(body)
        return HTTPResponse(status, tuple(pairs), body)

    @_safe
    def send(self, request: HTTPRequest) -> HTTPResponse:
        _check(self.__enabled, "HTTPS_DISABLED")
        head, body, maximum = self._wire(request)
        deadline = self._now() + min(request.timeout, self.__policy.total_seconds)
        connect_deadline = min(deadline, self._now() + self.__policy.connect_seconds)
        raw = connection = None
        try:
            raw = self.__dialer.connect("api.github.com", 443, connect_deadline, self.__monotonic)
            raw.settimeout(self._remaining(connect_deadline, self.__policy.connect_seconds))
            connection = self.__context.wrap_socket(
                raw,
                server_hostname="api.github.com",
                do_handshake_on_connect=False,
                suppress_ragged_eofs=False,
            )
            connection.do_handshake()
            self._remaining(connect_deadline, self.__policy.connect_seconds)
            _check(connection.selected_alpn_protocol() in (None, "http/1.1"), "TLS_FAILED")
            for payload in (head, body):
                offset = 0
                while offset < len(payload):
                    connection.settimeout(self._remaining(deadline, self.__policy.read_seconds))
                    sent = connection.send(payload[offset : offset + self.__policy.chunk_bytes])
                    _check(
                        type(sent) is int
                        and 0 < sent <= min(self.__policy.chunk_bytes, len(payload) - offset),
                        "CONNECTION_FAILED",
                    )
                    offset += sent
                    self._remaining(deadline, self.__policy.read_seconds)
            return self._response(connection, maximum, deadline)
        finally:
            with contextlib.suppress(Exception):
                if connection is not None:
                    connection.close()
                elif raw is not None:
                    raw.close()
