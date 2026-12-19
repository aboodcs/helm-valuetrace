"""Private App preparation contract; synthetic objects only, no fetching or credentials.

The controller calls this after verified ingress. Requests and provider projections
are not self-authenticating capabilities. Providers, policy and this process are
trusted. The store owns immutable bytes; worker references never resolve paths.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from dataclasses import dataclass, field, replace

from helm_valuetrace.git_analysis.models import oid_valid
from helm_valuetrace.snapshot_analysis import AnalysisLimits

from .app_ingress import (
    AppAnalysisRequest,
    AppIngressPolicy,
    RequestedPR,
    validate_app_observation,
)
from .producer_identity.crypto import digest, integer, now_seconds
from .producer_identity.errors import ProtectedHandle, check, sanitized
from .producer_identity.provider_contracts import ProviderPrincipal
from .producer_identity.providers import bounded_call, monotonic_seconds

PROFILE = "app-synthetic-bubblewrap-v1"


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "ascii"
    )


@dataclass(frozen=True, repr=False)
class SyntheticGitSource:
    """Host-pinned, immutable raw Git objects (OID, kind, bytes); not a repository path."""

    app_id: int
    installation_id: int
    repository_id: int
    owner_id: int
    context: RequestedPR
    objects: tuple[tuple[str, str, bytes], ...] = field(repr=False)
    object_format: str = "sha1"


@dataclass(frozen=True)
class AppWorkerRequest:
    app_id: int
    installation_id: int
    repository_id: int
    owner_id: int
    pull_request: int
    pull_request_id: int
    head_repository_id: int
    head_owner_id: int
    base_sha: str
    head_sha: str
    analysis_policy_version: str
    prepared_id: str
    content_sha256: str
    expires_at: int

    def validate(self):
        check(
            all(
                integer(getattr(self, n))
                for n in (
                    "app_id",
                    "installation_id",
                    "repository_id",
                    "owner_id",
                    "pull_request",
                    "pull_request_id",
                    "head_repository_id",
                    "head_owner_id",
                    "expires_at",
                )
            )
        )
        check(oid_valid(self.base_sha, "sha1") and oid_valid(self.head_sha, "sha1"))
        check(digest(self.prepared_id) and digest(self.content_sha256))
        from .producer_identity.crypto import text_value

        check(text_value(self.analysis_policy_version, 64))


def binding(request):
    context = request.context
    return {
        "app_id": request.app_id,
        "installation_id": request.installation_id,
        "repository_id": request.repository_id,
        "owner_id": request.owner_id,
        "pull_request": context.pull_request,
        "pull_request_id": context.pull_request_id,
        "head_repository_id": context.head_repository_id,
        "head_owner_id": context.head_owner_id,
        "base_sha": context.base_sha,
        "head_sha": context.head_sha,
        "analysis_policy_version": request.analysis_policy_version,
        "expires_at": request.expires_at,
    }


def validate_source(source, request, limits, git_limits, deadline, monotonic):
    check(type(source) is SyntheticGitSource, "INVALID_PROVIDER_EVIDENCE")
    check(
        type(source.object_format) is str and source.object_format == "sha1",
        "INVALID_PROVIDER_EVIDENCE",
    )
    check(
        all(
            integer(n)
            for n in (source.app_id, source.installation_id, source.repository_id, source.owner_id)
        ),
        "INVALID_PROVIDER_EVIDENCE",
    )
    check(
        (source.app_id, source.installation_id, source.repository_id, source.owner_id)
        == (
            request.app_id,
            request.installation_id,
            request.repository_id,
            request.owner_id,
        ),
        "INVALID_SCOPE",
    )
    check(
        type(source.context) is RequestedPR and source.context == request.context, "STALE_CONTEXT"
    )
    source.context.validate()
    check(
        type(source.objects) is tuple and 0 < len(source.objects) <= git_limits.max_objects,
        "INVALID_PROVIDER_EVIDENCE",
    )
    total, seen, encoded = 0, set(), []
    for item in source.objects:
        check(monotonic_seconds(monotonic) < deadline, "PROVIDER_TIMEOUT")
        check(type(item) is tuple and len(item) == 3, "INVALID_PROVIDER_EVIDENCE")
        oid, kind, data = item
        check(oid_valid(oid, "sha1") and oid not in seen, "INVALID_PROVIDER_EVIDENCE")
        check(
            type(kind) is str and kind in ("blob", "tree", "commit") and type(data) is bytes,
            "INVALID_PROVIDER_EVIDENCE",
        )
        maximum = {
            "blob": limits.max_file_bytes,
            "tree": git_limits.max_tree_bytes,
            "commit": git_limits.max_commit_bytes,
        }[kind]
        total += len(data)
        check(
            len(data) <= maximum and total <= limits.max_total_input_bytes,
            "INVALID_PROVIDER_EVIDENCE",
        )
        check(
            hashlib.sha1(
                f"{kind} {len(data)}\0".encode("ascii") + data, usedforsecurity=False
            ).hexdigest()
            == oid,
            "INVALID_PROVIDER_EVIDENCE",
        )
        seen.add(oid)
        encoded.append([oid, kind, data.hex()])
    commits = {oid for oid, kind, _data in source.objects if kind == "commit"}
    check(
        request.context.base_sha in commits and request.context.head_sha in commits,
        "INVALID_PROVIDER_EVIDENCE",
    )
    return {
        "profile": PROFILE,
        "object_format": "sha1",
        "binding": binding(request),
        "objects": sorted(encoded),
    }


class PreparedInputStore(ProtectedHandle):
    """Bounded controller-owned memory. No durable queue, paths or expiry-based replay reset."""

    def __init__(self, *, capacity=8):
        check(integer(capacity, 1, 32))
        self.__capacity, self.__records = capacity, {}

    @sanitized
    def _put(self, manifest):
        check(len(self.__records) < self.__capacity, "PROVIDER_UNAVAILABLE")
        content = canonical(manifest)
        request = AppWorkerRequest(
            **manifest["binding"],
            prepared_id=secrets.token_hex(32),
            content_sha256=hashlib.sha256(content).hexdigest(),
        )
        request.validate()
        self.__records[request.prepared_id] = (request, content)
        return request

    @sanitized
    def resolve(self, request, now):
        check(type(request) is AppWorkerRequest)
        request.validate()
        check(integer(now) and now < request.expires_at, "STALE_CONTEXT")
        record = self.__records.get(request.prepared_id)
        check(record is not None and record[0] == request, "INVALID_SCOPE")
        content = record[1]
        check(
            type(content) is bytes
            and hashlib.sha256(content).hexdigest() == request.content_sha256,
            "INVALID_PROVIDER_EVIDENCE",
        )
        return content

    def close(self):
        self.__records.clear()


class AppSourcePreparer(ProtectedHandle):
    @sanitized
    def __init__(
        self,
        *,
        policy,
        contexts,
        source,
        store,
        principal,
        limits=AnalysisLimits(),
        git_limits=None,
        clock=time.time,
        monotonic=time.monotonic,
    ):
        from helm_valuetrace.git_analysis import GitPreparationLimits

        check(type(policy) is AppIngressPolicy)
        policy.validate()
        check(type(principal) is ProviderPrincipal and type(store) is PreparedInputStore)
        principal.validate()
        check(type(limits) is AnalysisLimits)
        limits.validate()
        git_limits = GitPreparationLimits() if git_limits is None else git_limits
        check(type(git_limits) is GitPreparationLimits)
        git_limits.validate()
        self.policy, self.limits, self.git_limits = policy, limits, git_limits
        self.__contexts, self.__source, self.__store = contexts, source, store
        self.__principal, self.__clock, self.__monotonic = principal, clock, monotonic

    @sanitized
    def prepare(self, request):
        check(type(request) is AppAnalysisRequest)
        request.validate()
        policy = self.policy
        check(
            (
                request.app_id,
                request.installation_id,
                request.repository_id,
                request.owner_id,
                request.analysis_policy_version,
            )
            == (
                policy.app_id,
                policy.installation_id,
                policy.repository_id,
                policy.owner_id,
                policy.analysis_policy_version,
            ),
            "INVALID_SCOPE",
        )
        now = now_seconds(self.__clock)
        check(request.received_at <= now < request.expires_at, "STALE_CONTEXT")
        deadline = monotonic_seconds(self.__monotonic) + min(
            self.git_limits.preparation_seconds, request.expires_at - now
        )
        check(self.__contexts is not None and self.__source is not None, "PROVIDER_UNAVAILABLE")
        observation = bounded_call(
            self.__contexts.current,
            policy=policy,
            context=request.context,
            principal=self.__principal,
            monotonic=self.__monotonic,
            deadline=min(deadline, monotonic_seconds(self.__monotonic) + policy.provider_seconds),
        )
        now = now_seconds(self.__clock)
        validate_app_observation(observation, policy, request.context, now)
        check(request.received_at <= now < request.expires_at, "STALE_CONTEXT")
        source = bounded_call(
            self.__source.read,
            request=request,
            principal=self.__principal,
            monotonic=self.__monotonic,
            deadline=deadline,
        )
        manifest = validate_source(
            source, request, self.limits, self.git_limits, deadline, self.__monotonic
        )
        check(monotonic_seconds(self.__monotonic) < deadline, "PROVIDER_TIMEOUT")
        check(
            request.received_at <= now_seconds(self.__clock) < request.expires_at, "STALE_CONTEXT"
        )
        return self.__store._put(manifest)

    @sanitized
    def _renew_admitted(self, request, *, lease_expires_at):
        """Trusted dispatcher only, after a durable claim. Reauthorize, never extend blindly.

        Original ingress TTL stays unchanged in storage. A fresh observation of
        the exact admitted identity/context authorizes this attempt's short TTL.
        prepare() still rejects expired requests, including this renewed request.
        """
        check(type(request) is AppAnalysisRequest)
        request.validate()
        policy = self.policy
        check(
            (
                request.app_id,
                request.installation_id,
                request.repository_id,
                request.owner_id,
                request.analysis_policy_version,
            )
            == (
                policy.app_id,
                policy.installation_id,
                policy.repository_id,
                policy.owner_id,
                policy.analysis_policy_version,
            ),
            "INVALID_SCOPE",
        )
        now = now_seconds(self.__clock)
        check(
            integer(lease_expires_at) and request.received_at <= now < lease_expires_at,
            "STALE_CONTEXT",
        )
        observation = bounded_call(
            self.__contexts.current,
            policy=policy,
            context=request.context,
            principal=self.__principal,
            monotonic=self.__monotonic,
            deadline=monotonic_seconds(self.__monotonic)
            + min(policy.provider_seconds, lease_expires_at - now),
        )
        now = now_seconds(self.__clock)
        validate_app_observation(observation, policy, request.context, now)
        check(request.received_at <= now < lease_expires_at, "STALE_CONTEXT")
        renewed = replace(
            request,
            received_at=now,
            api_observed_at=observation.observed_at,
            expires_at=min(now + policy.request_seconds, lease_expires_at),
        )
        renewed.validate()
        return renewed
