"""Bounded temporary archive streaming; authentication stays on the fixed API origin."""

import hashlib
import re
from urllib.parse import parse_qs, urlsplit

from helm_valuetrace.github_pr.client import GitHubAPIError
from helm_valuetrace.github_pr.rest_http import ORIGIN, headers, retry_hint
from helm_valuetrace.github_pr.rest_models import HTTPResponse

from .errors import check
from .models import StreamRequest


def destination(url, policy):
    check(
        type(url) is str
        and len(url) <= 8192
        and all(33 <= ord(c) <= 126 for c in url)
        and "\\" not in url
        and not re.search(r"%(?:0[0-9a-f]|1[0-9a-f]|7f|5c)", url, re.I),
        "REDIRECT_REJECTED",
    )
    parts = urlsplit(url)
    check(
        parts.scheme == "https"
        and not parts.fragment
        and not parts.username
        and not parts.password
        and "https://" + parts.netloc in policy.storage_origins,
        "REDIRECT_REJECTED",
    )
    return url


def bounded_headers(stream, limits):
    values = headers(HTTPResponse(stream.status, stream.headers))
    check(
        sum(len(k.encode("ascii")) + len(v.encode("utf-8")) for k, v in values.items())
        <= limits.max_header_bytes,
        "RESOURCE_LIMIT",
    )
    check(values.get("content-encoding", "identity").lower() == "identity", "DOWNLOAD_FAILED")
    return values


def download_archive(
    *, request, credentials, transport, policy, limits, budget, clock, monotonic, output
):
    ctx = request.publication.context
    url = (
        ORIGIN
        + f"/repos/{ctx.owner}/{ctx.repository}/actions/artifacts/"
        + f"{request.publication.artifact_id}/zip"
    )
    count, digest, redirects = 0, hashlib.sha256(), 0
    private_markers = []
    authenticated = True

    def remaining():
        credentials.validate(clock())
        value = budget.deadline - monotonic()
        check(value > 0, "DEADLINE_EXCEEDED")
        return min(value, limits.request_seconds)

    while True:
        check(budget.requests < 100, "RESOURCE_LIMIT")
        budget.requests += 1
        auth = (
            (("Authorization", "Bearer " + credentials.authorization_token()),)
            if authenticated
            else ()
        )
        wire = StreamRequest(
            url,
            auth + (("Accept", "application/vnd.github+json"), ("User-Agent", "Helm-ValueTrace")),
            remaining(),
            budget.deadline,
            limits.max_header_bytes,
            limits.chunk_bytes,
        )
        stream = transport.open(wire)
        try:
            remaining()
            check(type(stream.status) is int, "DOWNLOAD_FAILED")
            values = bounded_headers(stream, limits)
            if stream.status == 302:
                check(redirects < limits.max_redirects, "REDIRECT_REJECTED")
                url = destination(values.get("location"), policy)
                private_markers.append(url)
                for key, secrets in parse_qs(urlsplit(url).query).items():
                    if key.lower() in (
                        "sig",
                        "signature",
                        "token",
                        "x-amz-signature",
                        "x-amz-security-token",
                        "x-goog-signature",
                    ):
                        private_markers.extend(secret for secret in secrets if secret)
                redirects += 1
                authenticated = False  # Never copy auth/cookies to a storage origin.
                continue
            if stream.status != 200:
                hint = retry_hint(values, clock())
                rate = stream.status == 429 or (
                    stream.status == 403
                    and ("retry-after" in values or values.get("x-ratelimit-remaining") == "0")
                )
                kind = (
                    "rate_limit"
                    if rate
                    else {
                        401: "unauthorized",
                        403: "permission",
                        404: "not_found",
                        410: "not_found",
                    }.get(
                        stream.status, "temporary" if stream.status >= 500 else "invalid_response"
                    )
                )
                raise GitHubAPIError(kind, hint)
            declared = values.get("content-length")
            if declared is not None:
                check(re.fullmatch(r"[0-9]{1,20}", declared), "DOWNLOAD_FAILED")
                declared = int(declared)
                check(declared <= limits.max_archive_bytes, "RESOURCE_LIMIT")
            while True:
                chunk = stream.read(limits.chunk_bytes, remaining())
                remaining()
                check(
                    type(chunk) is bytes and len(chunk) <= limits.chunk_bytes,
                    "INTERRUPTED_DOWNLOAD",
                )
                if not chunk:
                    break
                count += len(chunk)
                check(count <= limits.max_archive_bytes, "RESOURCE_LIMIT")
                output.write(chunk)
                digest.update(chunk)
            check(count > 0 and (declared is None or count == declared), "INTERRUPTED_DOWNLOAD")
            return count, digest.hexdigest(), tuple(private_markers)
        finally:
            stream.close()
