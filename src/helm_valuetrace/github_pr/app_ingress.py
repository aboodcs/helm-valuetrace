"""App HMAC/context verification with legacy handoff or atomic durable admission.

The host configures enrollment, secret and independently authenticated providers.
Webhook data cannot select them. A typed request is not publication authority.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from .producer_identity.crypto import digest, integer, now_seconds, text_value
from .producer_identity.errors import ProtectedHandle, check, sanitized
from .producer_identity.provider_contracts import ProviderPrincipal
from .producer_identity.providers import bounded_call, provider_deadline
from .secrets import Secret

READ_PERMISSIONS = (("contents", "read"), ("pull_requests", "read"))
_DELIVERY = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def _sha(value):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{40}", value) is not None


def _mapping(value):
    check(type(value) is dict, "INVALID_CLAIMS")
    return value


def _unique(pairs):
    result = {}
    for key, value in pairs:
        check(key not in result, "INVALID_CLAIMS")
        result[key] = value
    return result


def _constant(_value):
    check(False, "INVALID_CLAIMS")


def _timestamp(value):
    check(
        type(value) is str and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", value),
        "INVALID_CLAIMS",
    )
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


@dataclass(frozen=True)
class AppIngressPolicy:
    """One explicitly enrolled App/installation/repository; never payload-selected."""

    app_id: int
    installation_id: int
    repository_id: int
    owner_id: int
    analysis_policy_version: str
    allow_private: bool = False
    allow_forks: bool = False
    max_body_bytes: int = 256 * 1024
    max_event_seconds: int = 900
    max_observation_seconds: int = 30
    request_seconds: int = 60
    provider_seconds: int = 3

    def validate(self):
        check(
            all(
                integer(n)
                for n in (self.app_id, self.installation_id, self.repository_id, self.owner_id)
            )
        )
        check(text_value(self.analysis_policy_version, 64))
        check(type(self.allow_private) is bool and type(self.allow_forks) is bool)
        for value, maximum in (
            (self.max_body_bytes, 1024 * 1024),
            (self.max_event_seconds, 3600),
            (self.max_observation_seconds, 60),
            (self.request_seconds, 120),
            (self.provider_seconds, 5),
        ):
            check(integer(value, 1, maximum))


@dataclass(frozen=True)
class RequestedPR:
    pull_request: int
    pull_request_id: int
    base_sha: str
    head_sha: str
    head_repository_id: int
    head_owner_id: int
    repository_private: bool
    head_private: bool
    updated_at: int

    def validate(self):
        check(
            all(
                integer(n)
                for n in (
                    self.pull_request,
                    self.pull_request_id,
                    self.head_repository_id,
                    self.head_owner_id,
                    self.updated_at,
                )
            ),
            "INVALID_CLAIMS",
        )
        check(_sha(self.base_sha) and _sha(self.head_sha), "INVALID_CLAIMS")
        check(
            type(self.repository_private) is bool and type(self.head_private) is bool,
            "INVALID_CLAIMS",
        )


@dataclass(frozen=True)
class AppPRObservation:
    """Trusted provider projection, not self-authenticating data or worker evidence."""

    app_id: int
    installation_id: int
    repository_id: int
    owner_id: int
    context: RequestedPR
    observed_at: int
    repository_selected: bool
    installation_suspended: bool
    pull_request_open: bool
    permissions: tuple[tuple[str, str], ...]


@dataclass(frozen=True, repr=False)
class AppAnalysisRequest:
    app_id: int
    installation_id: int
    repository_id: int
    owner_id: int
    context: RequestedPR = field(repr=False)
    delivery_id: str = field(repr=False)
    body_sha256: str
    analysis_policy_version: str
    received_at: int
    api_observed_at: int
    expires_at: int
    requires_api_revalidation: bool = True
    producer_profile: str = "app-managed-request-v1"

    def __repr__(self):
        return "<credential-free App analysis request; not publication approval>"

    def validate(self):
        check(
            all(
                integer(n)
                for n in (
                    self.app_id,
                    self.installation_id,
                    self.repository_id,
                    self.owner_id,
                    self.received_at,
                    self.api_observed_at,
                    self.expires_at,
                )
            )
        )
        check(type(self.context) is RequestedPR)
        self.context.validate()
        check(type(self.delivery_id) is str and re.fullmatch(_DELIVERY, self.delivery_id))
        check(digest(self.body_sha256) and text_value(self.analysis_policy_version, 64))
        check(
            self.requires_api_revalidation is True
            and self.producer_profile == "app-managed-request-v1"
        )
        check(
            self.api_observed_at <= self.received_at < self.expires_at
            and 0 < self.expires_at - self.received_at <= 120
        )


class AppContextProvider(Protocol):
    def current(
        self,
        *,
        policy: AppIngressPolicy,
        context: RequestedPR,
        principal: ProviderPrincipal,
        deadline: float,
    ) -> AppPRObservation:
        """Authenticate App/installation/selection and current PR using read-only access.

        Use an independently configured GitHub origin and single-repository token.
        Recheck numeric identities, private/fork access and observation freshness;
        do not infer ownership from webhook URLs, names, flags or this principal.
        Real adapters must enforce I/O deadlines/cancellation. No live default.
        """
        ...


class DeliveryReplay(Protocol):
    def consume(self, namespace: str, identifier_sha256: str, expires_at: int, now: int) -> bool:
        """Atomic durable reservation. Existing SQLiteReplayStore implements this.

        Deny duplicate/capacity/outage/rollback; do not reset reservations on expiry.
        Two reservations are fail-closed, not an atomic job dispatch transaction.
        """
        ...


def validate_app_observation(observation, policy, context, now):
    """Shared independent scope/context/freshness checks; not an approval capability."""
    check(type(observation) is AppPRObservation, "INVALID_PROVIDER_EVIDENCE")
    check(
        all(
            integer(n)
            for n in (
                observation.app_id,
                observation.installation_id,
                observation.repository_id,
                observation.owner_id,
            )
        ),
        "INVALID_PROVIDER_EVIDENCE",
    )
    check(
        (
            observation.app_id,
            observation.installation_id,
            observation.repository_id,
            observation.owner_id,
        )
        == (policy.app_id, policy.installation_id, policy.repository_id, policy.owner_id),
        "INVALID_SCOPE",
    )
    check(type(observation.context) is RequestedPR, "INVALID_PROVIDER_EVIDENCE")
    observation.context.validate()
    check(observation.context == context, "STALE_CONTEXT")
    check(
        observation.repository_selected is True
        and observation.installation_suspended is False
        and observation.pull_request_open is True,
        "INVALID_SCOPE",
    )
    check(
        type(observation.permissions) is tuple
        and observation.permissions == READ_PERMISSIONS
        and all(type(pair) is tuple for pair in observation.permissions),
        "INVALID_SCOPE",
    )
    check(
        integer(observation.observed_at)
        and now - policy.max_observation_seconds <= observation.observed_at <= now,
        "STALE_CONTEXT",
    )
    check(
        policy.allow_private or not (context.repository_private or context.head_private),
        "INVALID_SCOPE",
    )
    check(policy.allow_forks or context.head_repository_id == policy.repository_id, "INVALID_SCOPE")
    if context.head_repository_id == policy.repository_id:
        check(
            context.head_owner_id == policy.owner_id
            and context.head_private == context.repository_private,
            "INVALID_SCOPE",
        )


class GitHubAppIngress(ProtectedHandle):
    @sanitized
    def __init__(
        self,
        *,
        policy: AppIngressPolicy,
        secret=None,
        contexts=None,
        replay=None,
        inbox=None,
        principal=None,
        clock=time.time,
        monotonic=time.monotonic,
    ):
        check(type(policy) is AppIngressPolicy)
        policy.validate()
        check(type(secret) is Secret and 32 <= len(secret._authorization_value()) <= 256)
        check(type(principal) is ProviderPrincipal, "INVALID_SCOPE")
        principal.validate()
        check(replay is None or inbox is None)
        if inbox is not None:
            from .app_inbox import SQLiteAppInbox

            check(type(inbox) is SQLiteAppInbox and inbox.policy == policy)
        self.__inbox = inbox
        self.__policy, self.__secret = policy, secret
        self.__contexts, self.__replay, self.__principal = contexts, replay, principal
        self.__clock, self.__monotonic = clock, monotonic

    def __repr__(self):
        return "<configured GitHub App webhook ingress>"

    def _project(self, body, event):
        check(type(event) is str and event == "pull_request", "INVALID_CLAIMS")
        try:
            data = json.loads(
                body.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_constant
            )
        except (UnicodeError, ValueError, RecursionError):
            check(False, "INVALID_CLAIMS")
        _mapping(data)
        check(data.get("action") in ("opened", "synchronize", "reopened"), "INVALID_CLAIMS")
        policy = self.__policy
        repo = _mapping(data["repository"])
        owner = _mapping(repo["owner"])
        installation = _mapping(data["installation"])
        check(
            integer(installation["id"])
            and installation["id"] == policy.installation_id
            and integer(repo["id"])
            and repo["id"] == policy.repository_id
            and integer(owner["id"])
            and owner["id"] == policy.owner_id,
            "INVALID_SCOPE",
        )
        pr = _mapping(data["pull_request"])
        check(
            integer(data["number"])
            and integer(pr["number"])
            and data["number"] == pr["number"]
            and pr["state"] == "open",
            "INVALID_CLAIMS",
        )
        base, head = _mapping(pr["base"]), _mapping(pr["head"])
        base_repo, head_repo = _mapping(base["repo"]), _mapping(head["repo"])
        check(
            integer(base_repo["id"])
            and base_repo["id"] == policy.repository_id
            and integer(_mapping(base_repo["owner"])["id"])
            and base_repo["owner"]["id"] == policy.owner_id
            and type(base_repo["private"]) is bool
            and base_repo["private"] == repo["private"],
            "INVALID_SCOPE",
        )
        context = RequestedPR(
            pr["number"],
            pr["id"],
            base["sha"],
            head["sha"],
            head_repo["id"],
            _mapping(head_repo["owner"])["id"],
            repo["private"],
            head_repo["private"],
            _timestamp(pr["updated_at"]),
        )
        context.validate()
        check(
            policy.allow_private or not (context.repository_private or context.head_private),
            "INVALID_SCOPE",
        )
        check(
            policy.allow_forks or context.head_repository_id == policy.repository_id,
            "INVALID_SCOPE",
        )
        if context.head_repository_id == policy.repository_id:
            check(
                context.head_owner_id == policy.owner_id
                and context.head_private == context.repository_private,
                "INVALID_SCOPE",
            )
        return context

    @sanitized
    def _verified_request(self, body, *, signature, event, delivery_id) -> AppAnalysisRequest:
        policy = self.__policy
        check(type(body) is bytes and 0 < len(body) <= policy.max_body_bytes, "INVALID_CLAIMS")
        check(
            type(signature) is str and re.fullmatch(r"sha256=[0-9a-f]{64}", signature),
            "INVALID_SIGNATURE",
        )
        expected = (
            "sha256="
            + hmac.new(
                self.__secret._authorization_value().encode("ascii"), body, hashlib.sha256
            ).hexdigest()
        )
        check(hmac.compare_digest(expected, signature), "INVALID_SIGNATURE")
        check(type(delivery_id) is str and re.fullmatch(_DELIVERY, delivery_id), "INVALID_CLAIMS")
        context = self._project(body, event)
        now = now_seconds(self.__clock)
        check(now - policy.max_event_seconds <= context.updated_at <= now, "STALE_CONTEXT")
        check(self.__contexts is not None, "PROVIDER_UNAVAILABLE")
        observation = bounded_call(
            self.__contexts.current,
            policy=policy,
            context=context,
            principal=self.__principal,
            monotonic=self.__monotonic,
            deadline=provider_deadline(self.__monotonic, policy.provider_seconds),
        )
        now = now_seconds(self.__clock)
        validate_app_observation(observation, policy, context, now)
        check(now - policy.max_event_seconds <= context.updated_at <= now, "STALE_CONTEXT")
        body_hash = hashlib.sha256(body).hexdigest()
        expires = now + policy.request_seconds
        result = AppAnalysisRequest(
            policy.app_id,
            policy.installation_id,
            policy.repository_id,
            policy.owner_id,
            context,
            delivery_id,
            body_hash,
            policy.analysis_policy_version,
            now,
            observation.observed_at,
            expires,
        )
        result.validate()
        return result

    @sanitized
    def receive(self, body, *, signature, event, delivery_id) -> AppAnalysisRequest:
        """Legacy checkout handoff, preserving its original fail-closed replay behavior."""
        result = self._verified_request(
            body, signature=signature, event=event, delivery_id=delivery_id
        )
        check(self.__replay is not None, "REPLAY_UNAVAILABLE")
        policy, now, expires, body_hash = (
            self.__policy,
            result.received_at,
            result.expires_at,
            result.body_sha256,
        )
        namespace = "github-app-webhook:" + str(policy.app_id)
        for suffix, identifier in (
            (":body", body_hash),
            (":delivery", hashlib.sha256(delivery_id.encode("ascii")).hexdigest()),
        ):
            reserved = self.__replay.consume(namespace + suffix, identifier, expires, now)
            check(type(reserved) is bool, "REPLAY_UNAVAILABLE")
            check(reserved, "REPLAY")
        return result

    def receive_durable(self, body, *, signature, event, delivery_id):
        """No HTTP wiring. Return accepted/duplicate only after the inbox commits.

        HMAC authenticates body bytes, not the GUID header; both guards share one
        durable transaction. No legacy replay reservation is made on this path.
        """
        from .app_inbox import AdmissionResult, InboxError
        from .producer_identity.errors import IdentityVerificationError

        try:
            request = self._verified_request(
                body, signature=signature, event=event, delivery_id=delivery_id
            )
            if self.__inbox is None:
                return AdmissionResult("unavailable", diagnostic="INBOX_UNAVAILABLE")
            return self.__inbox._admit_verified(request)
        except IdentityVerificationError as error:
            status = (
                "unavailable"
                if error.code in ("PROVIDER_UNAVAILABLE", "PROVIDER_TIMEOUT")
                else "rejected"
            )
            return AdmissionResult(status, diagnostic=error.code)
        except InboxError as error:
            status = (
                "rejected"
                if error.code
                in (
                    "DELIVERY_CONFLICT",
                    "CONTEXT_CONFLICT",
                    "INVALID_INBOX_REQUEST",
                    "INBOX_POLICY_MISMATCH",
                )
                else "unavailable"
            )
            return AdmissionResult(status, diagnostic=error.code)
        except Exception:
            return AdmissionResult("unavailable", diagnostic="INBOX_UNAVAILABLE")
