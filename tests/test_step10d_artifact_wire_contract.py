"""Synthetic wire evidence with signed producer provenance and strict acquisition.

Authorization is process-local, not a signed approval receipt. No fixture came
from GitHub. Equal members never imply equal ZIP digests.
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from unittest.mock import patch

import pytest

from helm_valuetrace.github_pr.artifact_acquisition import ArtifactAcquisitionError
from tests.artifact_fixtures import READ_TOKEN, SIGNED_URL, zip_payload
from tests.observer_provider_fixtures import replace_download
from tests.rest_fixtures import reply
from tests.test_github_pr import fixture as fixture
from tests.test_observer_provenance import observer_chain as observer_chain
from tests.test_observer_provenance import observer_keys as observer_keys


def producer(data, trust):
    _identity, _grant, approved = trust.approve()
    data[2].producers = approved


def test_identical_members_with_different_zip_bytes_need_download_digest(observer_chain):
    trust, local, data = observer_chain
    downloaded = zip_payload(
        (("analysis.json", local.artifact), ("report.md", local.markdown)),
        compression=zipfile.ZIP_DEFLATED,
    )
    downloaded_digest = hashlib.sha256(downloaded).hexdigest()
    assert downloaded_digest != local.archive_sha256
    with zipfile.ZipFile(io.BytesIO(downloaded)) as archive:
        assert archive.read("analysis.json") == local.artifact.encode("ascii")
    # Observe the actual downloaded ZIP, rather than copying the local ZIP hash.
    trust.evidence_claims.update(
        archive_sha256=downloaded_digest,
        api_metadata_sha256=downloaded_digest,
        uploaded_content_sha256=local.archive_sha256,
    )
    replace_download(data, downloaded)
    producer(data, trust)
    verified = data[2].acquire(data[0], data[1])
    assert verified.archive_sha256 == downloaded_digest
    assert verified.report_sha256 == local.report_sha256
    assert verified.artifact == local.artifact


def test_api_upload_domain_digest_does_not_substitute_for_download_digest(observer_chain):
    trust, local, data = observer_chain
    other_upload_digest = hashlib.sha256(local.archive + b"different-upload-domain").hexdigest()
    trust.evidence_claims["uploaded_content_sha256"] = other_upload_digest
    data[3].documents[data[3].root + "/actions/artifacts/51"]["digest"] = (
        "sha256:" + other_upload_digest
    )
    producer(data, trust)
    with pytest.raises(ArtifactAcquisitionError, match="ARCHIVE_INTEGRITY_FAILED"):
        data[2].acquire(data[0], data[1])
    assert not data[4].calls


def test_attacker_replaced_zip_and_api_digest_do_not_replace_signed_evidence(observer_chain):
    trust, local, data = observer_chain
    producer(data, trust)
    replace_download(data, local.archive + b"replacement")
    with pytest.raises(ArtifactAcquisitionError, match="ARCHIVE_INTEGRITY_FAILED"):
        data[2].acquire(data[0], data[1])
    assert not data[4].calls


@pytest.mark.parametrize("status", [301, 303, 307, 308])
def test_only_302_redirects_are_followed(observer_chain, status):
    trust, _local, data = observer_chain
    producer(data, trust)
    first = data[4].responses[0]
    first.status = status
    with pytest.raises(ArtifactAcquisitionError, match="GITHUB_INVALID_RESPONSE"):
        data[2].acquire(data[0], data[1])
    assert first.closed and len(data[4].calls) == 1


@pytest.mark.parametrize("status", [404, 410])
def test_deleted_or_expired_storage_link_is_not_retried_or_given_auth(observer_chain, status):
    trust, _local, data = observer_chain
    producer(data, trust)
    storage = data[4].responses[1]
    storage.status = status
    with pytest.raises(ArtifactAcquisitionError, match="GITHUB_NOT_FOUND"):
        data[2].acquire(data[0], data[1])
    first, redirected = data[4].calls
    assert first.url.startswith("https://api.github.com/repos/")
    assert first.url.endswith("/actions/artifacts/51/zip")
    assert dict(first.headers)["Authorization"] == "Bearer " + READ_TOKEN
    assert redirected.url == SIGNED_URL
    assert "Authorization" not in dict(redirected.headers)
    assert "Cookie" not in dict(redirected.headers)
    assert not redirected.follow_redirects and storage.closed


@pytest.mark.parametrize("status", [404, 410])
def test_missing_artifact_metadata_never_downloads(observer_chain, status):
    trust, _local, data = observer_chain
    producer(data, trust)
    data[3].overrides[("GET", data[3].root + "/actions/artifacts/51")] = reply({}, status)
    diagnostic = "GITHUB_NOT_FOUND" if status == 404 else "GITHUB_INVALID_RESPONSE"
    with pytest.raises(ArtifactAcquisitionError, match=diagnostic):
        data[2].acquire(data[0], data[1])
    assert not data[4].calls


@pytest.mark.parametrize("boundary", ["connect", "read"])
def test_stream_transport_gets_remaining_absolute_budget(observer_chain, boundary):
    trust, _local, data = observer_chain
    producer(data, trust)
    stream, clock = data[4], data[-1]
    if boundary == "connect":
        original = stream.open

        def delayed(request):
            assert request.timeout <= 5 and request.deadline == 30
            clock.sleep(31)
            return original(request)

        with (
            patch.object(stream, "open", side_effect=delayed),
            pytest.raises(ArtifactAcquisitionError, match="DEADLINE_EXCEEDED"),
        ):
            data[2].acquire(data[0], data[1])
    else:
        storage = stream.responses[1]
        original_read = storage.read

        def delayed_read(maximum, timeout):
            assert maximum <= 64 * 1024 and 0 < timeout <= 5
            clock.sleep(31)
            return original_read(maximum, timeout)

        with (
            patch.object(storage, "read", side_effect=delayed_read),
            pytest.raises(ArtifactAcquisitionError, match="DEADLINE_EXCEEDED"),
        ):
            data[2].acquire(data[0], data[1])
    assert all(response.closed for response in stream.streams)


def test_missing_platform_digest_can_acquire_but_does_not_prove_publisher_compatibility(
    observer_chain,
):
    trust, local, data = observer_chain
    trust.evidence_claims["api_metadata_sha256"] = None
    del data[3].documents[data[3].root + "/actions/artifacts/51"]["digest"]
    producer(data, trust)
    result = data[2].acquire(data[0], data[1])
    assert result.metadata.digest is None and result.archive_sha256 == local.archive_sha256
    # REST publication requires a nonmissing matching API digest separately.
    assert data[0].publication.writes_enabled is False
    assert not data[3].comments
