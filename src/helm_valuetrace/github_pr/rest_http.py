"""Bounded REST mechanics with injected transport, clock and retry sleeper only."""

from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urlsplit

from helm_valuetrace.pr_reporting.schema import _constant, _integer, _pairs, _preflight

from .client import GitHubAPIError
from .rest_models import HTTPRequest, HTTPResponse, RESTLimits, require

ORIGIN = "https://api.github.com"


@dataclass
class RequestBudget:
    deadline: float
    requests: int = 0


def parse_json(raw, maximum):
    result = None
    try:
        require(type(raw) is bytes and len(raw) <= maximum)
        text = raw.decode("utf-8")
        _preflight(text, maximum)
        result = json.loads(
            text, object_pairs_hook=_pairs, parse_int=_integer, parse_constant=_constant
        )
    except Exception:
        pass
    if type(result) not in (dict, list):
        raw = result = None
        raise GitHubAPIError("invalid_response")
    return result


def headers(response):
    require(type(response.headers) is tuple and len(response.headers) <= 100)
    found = {}
    size = 0
    for pair in response.headers:
        require(type(pair) is tuple and len(pair) == 2 and all(type(s) is str for s in pair))
        key, value = pair
        size += len(key) + len(value)
        require(
            size <= 16384
            and re.fullmatch(r"[A-Za-z0-9-]+", key) is not None
            and not any(ord(c) < 32 or ord(c) == 127 for c in value)
        )
        key = key.lower()
        require(key not in found)
        found[key] = value
    return found


def retry_hint(values, now):
    hint = None
    raw = values.get("retry-after")
    try:
        if raw is not None:
            if re.fullmatch(r"[0-9]{1,12}", raw):
                hint = int(raw)
            else:
                hint = math.ceil(parsedate_to_datetime(raw).timestamp() - now)
        elif values.get("x-ratelimit-remaining") == "0":
            hint = math.ceil(int(values["x-ratelimit-reset"]) - now)
    except Exception:
        pass
    return min(3600, max(0, hint)) if type(hint) is int else None


def next_page(values, route, page, per_page):
    link = values.get("link")
    if link is None:
        return None
    found = None
    for part in link.split(","):
        match = re.fullmatch(r'\s*<([^<>]+)>;\s*rel="(next|prev|first|last)"\s*', part)
        require(match is not None)
        url, relation = match.groups()
        parsed = urlsplit(url)
        # Every pagination URL, including ignored relations, must stay on the approved route.
        require(
            parsed.scheme == "https"
            and parsed.netloc == "api.github.com"
            and parsed.path == route
            and not parsed.fragment
        )
        query = parse_qs(parsed.query, strict_parsing=True)
        require(set(query) == {"page", "per_page"} and all(len(v) == 1 for v in query.values()))
        require(query["per_page"] == [str(per_page)] and query["page"][0].isdigit())
        if relation == "next":
            require(found is None and query["page"] == [str(page + 1)])
            found = page + 1
    return found


class RESTHTTP:
    def __init__(
        self,
        transport,
        credentials,
        limits=RESTLimits(),
        *,
        clock=time.time,
        monotonic=time.monotonic,
        sleep=time.sleep,
    ):
        require(type(limits) is RESTLimits)
        limits.validate()
        self.transport = transport
        self.credentials = credentials
        self.limits = limits
        self.clock, self.monotonic, self.sleep = clock, monotonic, sleep

    def new_budget(self):
        return RequestBudget(self.monotonic() + self.limits.operation_seconds)

    def request(self, method, route, budget, *, app=False, body=None, page=None, per_page=100):
        require(
            method in ("GET", "POST", "PATCH")
            and route.startswith("/")
            and not any(c in route for c in "?#\r\n\\")
        )
        url = ORIGIN + route
        if page is not None:
            require(
                type(page) is int
                and 0 < page <= self.limits.max_pages
                and type(per_page) is int
                and 0 < per_page <= 100
            )
            url += f"?per_page={per_page}&page={page}"
        data = (
            None
            if body is None
            else json.dumps(body, ensure_ascii=True, allow_nan=False).encode("ascii")
        )
        require(data is None or len(data) <= 512 * 1024)
        for attempt in range(self.limits.get_retries + 1):
            self.credentials.validate(self.clock())
            remaining = budget.deadline - self.monotonic()
            if remaining <= 0 or budget.requests >= self.limits.max_requests:
                raise GitHubAPIError("budget")
            budget.requests += 1
            token = self.credentials.authorization_token(app)
            request = HTTPRequest(
                method,
                url,
                (
                    ("Authorization", "Bearer " + token),
                    ("Accept", "application/vnd.github+json"),
                    ("X-GitHub-Api-Version", "2022-11-28"),
                    ("User-Agent", "Helm-ValueTrace"),
                    ("Content-Type", "application/json"),
                ),
                data,
                min(remaining, self.limits.request_seconds),
                self.limits.response_bytes,
            )
            failure = None
            response = None
            transport_hint = None
            try:
                response = self.transport.send(request)
            except GitHubAPIError as error:
                failure, transport_hint = error.kind, error.retry_after
            except TimeoutError:
                failure = "timeout"
            except Exception:
                failure = "temporary"
            if self.monotonic() >= budget.deadline:
                raise GitHubAPIError("budget")
            hint = transport_hint
            if failure is None:
                require(
                    type(response) is HTTPResponse
                    and type(response.status) is int
                    and 100 <= response.status <= 599
                    and type(response.body) is bytes
                    and len(response.body) <= self.limits.response_bytes
                )
                values = headers(response)
                if response.status == (201 if method == "POST" else 200):
                    return parse_json(response.body, self.limits.response_bytes), values
                hint = retry_hint(values, self.clock())
                secondary = b"secondary rate limit" in response.body[:4096].lower()
                if response.status == 429 or (
                    response.status == 403
                    and (
                        "retry-after" in values
                        or values.get("x-ratelimit-remaining") == "0"
                        or secondary
                    )
                ):
                    failure = "rate_limit"
                else:
                    failure = {
                        401: "unauthorized",
                        403: "permission",
                        404: "not_found",
                        409: "conflict",
                        422: "validation",
                    }.get(
                        response.status,
                        "temporary" if response.status >= 500 else "invalid_response",
                    )
            retry = method == "GET" and failure in ("temporary", "timeout", "rate_limit")
            delay = hint if hint is not None else 0.1 * 2**attempt
            if (
                not retry
                or attempt == self.limits.get_retries
                or delay > self.limits.max_retry_sleep
                or delay >= budget.deadline - self.monotonic()
            ):
                raise GitHubAPIError(failure, hint)
            # Sleeps are bounded and injectable. A failed sleeper is also a safe failure.
            slept = True
            try:
                self.sleep(delay)
            except Exception:
                slept = False
            if not slept:
                raise GitHubAPIError("temporary")
        raise GitHubAPIError("budget")
