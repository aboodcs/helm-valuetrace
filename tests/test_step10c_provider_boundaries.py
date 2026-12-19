"""Adversarial checks at the signed observer, custody and archive boundaries."""

from __future__ import annotations

import io
import struct
import zipfile
from dataclasses import replace

import pytest

from helm_valuetrace.github_pr.artifact_acquisition.archive import validate_archive
from helm_valuetrace.github_pr.artifact_acquisition.models import ArtifactLimits
from helm_valuetrace.github_pr.producer_identity import (
    IdentityVerificationError,
    KeyLifecycleRequest,
    ProviderAuditEvent,
)
from tests.test_artifact_contract import produced as produced
from tests.test_github_pr import fixture as fixture
from tests.test_observer_provenance import observed as observed
from tests.test_observer_provenance import observer_keys as observer_keys


@pytest.mark.parametrize(
    "field,value",
    [
        ("producer_status", "in_progress"),
        ("producer_status", "queued"),
        ("producer_status", True),
        ("producer_conclusion", "cancelled"),
        ("producer_conclusion", "timed_out"),
        ("producer_conclusion", None),
        ("producer_conclusion", True),
    ],
)
def test_signed_nonterminal_or_aborted_producer_cannot_approve(observed, field, value):
    observed.evidence_claims[field] = value
    identity = observed.identities.verify(observed.token)
    with pytest.raises(IdentityVerificationError, match="UNVERIFIED_PROVENANCE"):
        observed.service.approve(identity)
    assert not observed.audit.events


def test_completed_policy_failure_can_report_without_publication_authority(observed):
    # An analysis finding can produce exit 2 and a failed job with a complete report.
    observed.evidence_claims["producer_conclusion"] = "failure"
    _identity, _grant, provider = observed.approve()
    assert provider.approve_producer(observed.request).analysis.isolation_profile == "bubblewrap-v1"


def test_nested_state_calls_share_one_operation_deadline(observed):
    # Every individual call is below 3s, but approval's total is limited to 5s.
    # A later state call previously received a fresh deadline beyond the total.
    observed.service._TrustedObserverApproval__policy = replace(
        observed.observer_policy, operation_seconds=5
    )
    deadlines = []
    original = observed.states.current

    def delayed(observer_id, *, principal, deadline):
        deadlines.append(deadline)
        observed.clock.sleep(1.8)
        return original(observer_id, principal=principal, deadline=deadline)

    observed.states.current = delayed
    start = observed.clock.monotonic()
    identity = observed.identities.verify(observed.token)
    with pytest.raises(IdentityVerificationError, match="PROVIDER_TIMEOUT"):
        observed.service.approve(identity)
    assert len(deadlines) == 3
    assert all(deadline <= start + 5 for deadline in deadlines)
    # Evidence was audited; the expired operation still returned no approval.
    assert len(observed.audit.events) == 1


def test_operation_deadline_is_reset_after_failed_approval(observed):
    observed.evidence_provider.before = lambda: observed.clock.sleep(4)
    identity = observed.identities.verify(observed.token)
    with pytest.raises(IdentityVerificationError, match="PROVIDER_TIMEOUT"):
        observed.service.approve(identity)
    observed.evidence_provider.before = None
    # Same validated identity can retry after an unavailable provider; no evidence was consumed.
    grant = observed.service.approve(identity)
    assert observed.approvals.producer_provider(grant).approve_producer(observed.request)


@pytest.mark.parametrize(
    "decision", ["evidence_denied", "provider_unavailable", "provider_timeout"]
)
def test_custody_audit_can_record_failure_without_tokens_or_statement(decision):
    event = ProviderAuditEvent(
        "observer", "v2", "1" * 32, 1, 7, 1800000000, None, decision, "PROVIDER_UNAVAILABLE"
    )
    event.validate()
    with pytest.raises(IdentityVerificationError, match="INVALID_SCOPE"):
        replace(event, diagnostic="PRIVATE_PROVIDER_EXCEPTION_CANARY").validate()
    with pytest.raises(IdentityVerificationError, match="INVALID_SCOPE"):
        replace(event, decision="evidence_verified").validate()


def test_rotation_contract_requires_distinct_successor_and_expected_epoch():
    request = KeyLifecycleRequest("observer", "v2", 2, "old", "next", 1800000000)
    request.validate()
    replace(request, successor_key_id=None).validate()  # emergency retirement
    for changed in (
        replace(request, successor_key_id="old"),
        replace(request, expected_epoch=True),
        replace(request, expected_epoch=0),
    ):
        with pytest.raises(IdentityVerificationError):
            changed.validate()


@pytest.mark.parametrize("compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
@pytest.mark.parametrize("descriptor", [False, True])
def test_synthetic_platform_like_streaming_zip_profile(produced, compression, descriptor):
    # ZIP-level compatibility only. This is NOT an authentic GitHub fixture.
    class Unseekable(io.BytesIO):
        def seek(self, *_args):
            raise io.UnsupportedOperation

    _config, _bundle, transfer, request = produced
    output = Unseekable() if descriptor else io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=compression, allowZip64=False) as archive:
        archive.writestr("analysis.json", transfer.artifact)
        archive.writestr("report.md", transfer.markdown)
    payload = output.getvalue()
    members, _expanded = validate_archive(
        io.BytesIO(payload), len(payload), request, ArtifactLimits(), lambda: None
    )
    assert members["analysis.json"] == transfer.artifact.encode("ascii")
    assert bool(struct.unpack_from("<H", payload, 6)[0] & 8) is descriptor
