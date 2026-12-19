"""Explicit trusted policy. Names, refs and report fields never confer authority."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

from helm_valuetrace.github_pr.artifact_acquisition.models import ArtifactRequest
from helm_valuetrace.github_pr.issuer_models import CredentialRequest, IssuerIdentity
from helm_valuetrace.github_pr.models import PRContext

from .crypto import GITHUB_ISSUER, TrustedKeyPolicy, integer, text_value
from .errors import check

ISOLATION_CONTROLS = (
    "network_denied",
    "credential_separation",
    "read_only_mounts",
    "ephemeral_storage",
    "aggregate_cgroups",
    "seccomp",
    "host_isolation",
    "artifact_retention",
)


def commit(value):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{40}", value) is not None


def workflow_ref(value):
    return (
        type(value) is str
        and re.fullmatch(
            r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/\.github/workflows/[A-Za-z0-9_-]+\.ya?ml@"
            r"(?:refs/(?:heads|tags)/[A-Za-z0-9_./-]+|[0-9a-f]{40})",
            value,
        )
        is not None
        and ".." not in value
    )


@dataclass(frozen=True)
class FreshnessPolicy:
    token_seconds: int = 600
    max_age_seconds: int = 300
    clock_skew_seconds: int = 30
    approval_seconds: int = 120

    def validate(self):
        check(integer(self.token_seconds, 1, 600))
        check(integer(self.max_age_seconds, 1, 600))
        check(integer(self.clock_skew_seconds, 0, 60))
        check(integer(self.approval_seconds, 1, 300))


@dataclass(frozen=True)
class WorkflowIdentityPolicy:
    context: PRContext
    repository_owner_id: int
    audience: str
    subject: str
    workflow_ref: str
    workflow_sha: str
    job_workflow_ref: str | None = None
    job_workflow_sha: str | None = None
    freshness: FreshnessPolicy = FreshnessPolicy()

    def validate(self):
        check(type(self.context) is PRContext)
        self.context.validate()
        check(integer(self.repository_owner_id) and text_value(self.audience, 256))
        check(text_value(self.subject) and workflow_ref(self.workflow_ref))
        check(commit(self.workflow_sha))
        prefix = f"{self.context.owner}/{self.context.repository}/"
        check(self.workflow_ref.startswith(prefix))
        # A mutable ref ALWAYS has an independently configured authorized commit.
        ref_revision = self.workflow_ref.rsplit("@", 1)[1]
        check(not commit(ref_revision) or ref_revision == self.workflow_sha)
        check((self.job_workflow_ref is None) == (self.job_workflow_sha is None))
        if self.job_workflow_ref is not None:
            check(workflow_ref(self.job_workflow_ref) and commit(self.job_workflow_sha))
            # Narrow offline profile requires reusable workflow invocations pinned by SHA.
            check(self.job_workflow_ref.rsplit("@", 1)[1] == self.job_workflow_sha)
        check(type(self.freshness) is FreshnessPolicy)
        self.freshness.validate()


@dataclass(frozen=True)
class ProvenancePolicy:
    request: ArtifactRequest
    identity: WorkflowIdentityPolicy
    keys: TrustedKeyPolicy
    audience: str
    runner_id: str
    runner_environment: str
    isolation_profile: str = "bubblewrap-v1"
    freshness: FreshnessPolicy = FreshnessPolicy()

    def validate(self):
        check(
            type(self.request) is ArtifactRequest and type(self.identity) is WorkflowIdentityPolicy
        )
        self.request.validate()
        self.identity.validate()
        check(type(self.keys) is TrustedKeyPolicy)
        self.keys.validate()
        check(self.keys.issuer != GITHUB_ISSUER and text_value(self.audience, 256))
        check(text_value(self.runner_id, 128))
        check(self.runner_environment in ("github-hosted", "self-hosted"))
        check(self.isolation_profile == "bubblewrap-v1")
        publication = self.request.publication
        check(publication.context == self.identity.context)
        check(publication.workflow_revision == self.identity.workflow_sha)
        repository_name = f"{publication.context.owner}/{publication.context.repository}"
        check(
            self.identity.workflow_ref.split("@", 1)[0]
            == f"{repository_name}/{publication.workflow_path}"
        )
        check(type(self.freshness) is FreshnessPolicy)
        self.freshness.validate()


@dataclass(frozen=True)
class CredentialScopePolicy:
    request: CredentialRequest
    issuer: IssuerIdentity

    def validate(self, artifact_request):
        check(type(self.request) is CredentialRequest and type(self.issuer) is IssuerIdentity)
        self.request.validate()
        self.issuer.validate()
        check(self.request.app == artifact_request.app)
        check(self.request.installation_id == artifact_request.installation_id)
        check(self.request.publication == artifact_request.publication)
        check(self.issuer.app_id == self.request.app.app_id)


class CurrentContextProvider(Protocol):
    def current_context(self, expected: PRContext) -> PRContext:
        """Independently authenticate current PR BASE/HEAD, fork ID and newest run/attempt.

        Bounded external freshness and provider I/O deadlines are required.
        No PR JSON, report metadata or environment fallback is permitted.
        """
        ...


class ReplayStore(Protocol):
    def consume(self, namespace: str, identifier_sha256: str, expires_at: int, now: int) -> bool:
        """Atomic insert-if-absent; True only for a new identifier, never on outage.

        Shared across verifier instances/processes; retain through expiry + skew.
        Caller has consume/read privileges only, no reset/delete/admin capability.
        """
        ...

    def active(self, namespace: str, identifier_sha256: str, expires_at: int, now: int) -> bool:
        """Validate an existing reservation, exact expiry and trusted storage health."""
        ...
