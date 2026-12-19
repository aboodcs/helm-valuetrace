"""Offline adversarial archive, provenance, credential and redirect verification."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import pickle
import stat
import struct
import tempfile
import traceback
import zipfile
from dataclasses import FrozenInstanceError, replace
from unittest.mock import patch

import pytest

from helm_valuetrace.github_pr import publish_report
from helm_valuetrace.github_pr.artifact import bundle_result
from helm_valuetrace.github_pr.artifact_acquisition import (
    ArtifactAcquisitionError,
    ArtifactLimits,
    DownloadPolicy,
    canonical_artifact,
)
from helm_valuetrace.github_pr.artifact_acquisition.models import READ_PERMISSIONS
from helm_valuetrace.github_pr.client import GitHubAPIError
from tests.artifact_fixtures import (
    READ_TOKEN,
    SIGNED_URL,
    FakeStream,
    build_acquisition,
    replace_archive,
    zip_payload,
)
from tests.rest_fixtures import build_client, reply
from tests.test_github_pr import AFTER, BOT, CANARY
from tests.test_github_pr import fixture as fixture


@pytest.fixture
def acquisition(fixture):
    _repo, config, result, _bundle = fixture
    bundle = bundle_result(result, config.context, profile="bubblewrap-v1")
    return build_acquisition(config.context, bundle.artifact, bundle.markdown)


def acquire(data):
    request, credentials, acquirer, *_ = data
    return acquirer.acquire(request, credentials)


def rejects(data, code=None):
    with pytest.raises(ArtifactAcquisitionError) as caught:
        acquire(data)
    if code is not None:
        assert caught.value.code == code
    rendered = "".join(traceback.format_exception(caught.type, caught.value, caught.tb))
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    for secret in (READ_TOKEN, SIGNED_URL, CANARY, AFTER):
        assert secret not in rendered + repr(caught.value)
    assert all(stream.closed for stream in data[4].streams)
    return caught.value


def test_valid_canonical_git_report_download_proof_and_disabled_publication(acquisition):
    request, credentials, _acquirer, api, streams, producers, clock, _, _, canonical, archive = (
        acquisition
    )
    result = acquire(acquisition)
    assert result.artifact == canonical and result.archive_bytes == len(archive)
    assert result.archive_sha256 == hashlib.sha256(archive).hexdigest()
    assert result.report_sha256 == hashlib.sha256(canonical.encode()).hexdigest()
    assert result.metadata.run_attempt == request.publication.context.run_attempt
    assert result.metadata.job_id == producers.receipt.analysis.job_id
    assert credentials.binding.permissions == READ_PERMISSIONS
    assert all(stream.closed for stream in streams.streams)
    assert len(streams.calls) == 2 and "Authorization" not in dict(streams.calls[1].headers)
    provider = result.approval_provider(producer_provider=producers, clock=clock.wall)
    assert provider.verified_analysis(request.publication.context, 51) == producers.receipt.analysis
    client, publisher_api, *_ = build_client(request.publication.context, result.artifact)
    client.approvals = provider
    client.coordinator = None
    status = publish_report(
        result.artifact,
        expected_context=request.publication.context,
        bot=BOT,
        artifact_id=51,
        client=client,
        enabled=True,
        now=clock.wall(),
    )
    assert status.diagnostic == "LIVE_PUBLICATION_DISABLED" and not publisher_api.calls
    assert not any(r.method in ("POST", "PATCH") for r in api.calls if "/issues/" in r.url)
    for canary in (READ_TOKEN, SIGNED_URL, CANARY, AFTER):
        assert canary not in result.artifact + result.markdown + repr(result) + repr(streams.calls)


def test_identical_verification_is_deterministic_and_immutable(acquisition):
    original = acquire(acquisition)
    second = build_acquisition(
        original.request.publication.context, original.artifact, original.markdown
    )
    assert acquire(second) == original
    with pytest.raises(FrozenInstanceError):
        original.archive_sha256 = "a" * 64


def test_missing_producer_evidence_has_no_download(acquisition):
    acquisition[2].producers = None
    rejects(acquisition, "UNVERIFIED_PRODUCER")
    assert not acquisition[4].calls


def test_no_default_storage_redirect_policy(acquisition):
    acquisition[2].download_policy = DownloadPolicy()
    rejects(acquisition, "REDIRECT_REJECTED")
    assert len(acquisition[4].calls) == 1


def test_read_credentials_cannot_be_serialized_and_have_no_app_jwt(acquisition):
    credentials = acquisition[1]
    assert not hasattr(credentials, "app_jwt")
    for operation in (
        lambda: pickle.dumps(credentials),
        lambda: copy.deepcopy(credentials),
        lambda: json.dumps(credentials),
    ):
        with pytest.raises(TypeError) as caught:
            operation()
        assert READ_TOKEN not in str(caught.value)


@pytest.mark.parametrize(
    "field,value",
    [
        ("repository_id", 99),
        ("pull_request", 8),
        ("base_sha", "a" * 40),
        ("head_sha", "b" * 40),
        ("head_repository_id", 99),
        ("workflow_id", 99),
        ("run_id", 99),
        ("run_attempt", 2),
    ],
)
def test_producer_cannot_substitute_approved_context(acquisition, field, value):
    producers = acquisition[5]
    request = producers.receipt.request
    producers.receipt = replace(
        producers.receipt,
        request=replace(
            request,
            publication=replace(
                request.publication, context=replace(request.publication.context, **{field: value})
            ),
        ),
    )
    rejects(acquisition)
    assert not acquisition[4].calls


@pytest.mark.parametrize(
    "field,value",
    [
        ("artifact_id", 99),
        ("job_id", 99),
        ("job_name", "another-job"),
        ("workflow_revision", "a" * 40),
        ("isolation_profile", "offline-fixture-v1"),
        ("network_denied", False),
        ("host_isolation", False),
        ("seccomp", False),
        ("aggregate_cgroups", False),
        ("artifact_retention", False),
    ],
)
def test_missing_or_wrong_independent_producer_evidence(acquisition, field, value):
    producers = acquisition[5]
    producers.receipt = replace(
        producers.receipt, analysis=replace(producers.receipt.analysis, **{field: value})
    )
    rejects(acquisition)
    assert not acquisition[4].calls


@pytest.mark.parametrize("bad", [None, {}, True, "artifact metadata claims approval"])
def test_untrusted_claims_do_not_authorize_acquisition(acquisition, bad):
    acquisition[5].receipt = bad
    rejects(acquisition, "UNVERIFIED_PRODUCER")
    assert not acquisition[4].calls


@pytest.mark.parametrize(
    "field,value",
    [
        ("id", 99),
        ("name", "other-report"),
        ("expired", True),
        ("size_in_bytes", True),
        ("created_at", "2000-01-01T00:00:00Z"),
        ("expires_at", "2000-01-01T00:00:00Z"),
        ("digest", "sha256:" + "f" * 64),
    ],
)
def test_metadata_replacement_expiry_and_digest_mismatch(acquisition, field, value):
    api = acquisition[3]
    api.documents[api.root + "/actions/artifacts/51"][field] = value
    rejects(acquisition)
    assert not acquisition[4].calls


@pytest.mark.parametrize(
    "field,value",
    [("id", 99), ("repository_id", 99), ("head_repository_id", 99), ("head_sha", "a" * 40)],
)
def test_artifact_run_association_is_checked(acquisition, field, value):
    api = acquisition[3]
    api.documents[api.root + "/actions/artifacts/51"]["workflow_run"][field] = value
    rejects(acquisition, "METADATA_MISMATCH")
    assert not acquisition[4].calls


def test_missing_producing_job_and_stale_attempt_fail_closed(acquisition):
    api = acquisition[3]
    jobs = api.documents[api.root + "/actions/runs/33/attempts/1/jobs"]["jobs"]
    saved = jobs.copy()
    jobs.clear()
    rejects(acquisition)
    jobs[:] = saved
    api.documents[api.root + "/actions/runs/33"]["run_attempt"] = 2
    rejects(acquisition)
    assert not acquisition[4].calls


def test_artifact_does_not_infer_attempt_from_self_declared_fields(acquisition):
    api = acquisition[3]
    api.documents[api.root + "/actions/artifacts/51"]["run_attempt"] = 999
    result = acquire(acquisition)
    assert result.metadata.run_attempt == 1  # Independently attested, exact-attempt jobs endpoint.


def test_absent_api_digest_requires_independent_archive_digest(acquisition):
    api = acquisition[3]
    del api.documents[api.root + "/actions/artifacts/51"]["digest"]
    assert acquire(acquisition).metadata.digest is None


def test_stale_head_before_and_after_download(acquisition):
    request, _, _, api, stream, *_ = acquisition
    pull = api.documents[api.root + "/pulls/7"]
    pull["head"]["sha"] = "a" * 40
    rejects(acquisition, "STALE_CONTEXT")
    assert not stream.calls
    pull["head"]["sha"] = request.publication.context.head_sha
    original = stream.open

    def change(wire):
        response = original(wire)
        if len(stream.calls) == 2:
            pull["head"]["sha"] = "a" * 40
        return response

    with patch.object(stream, "open", side_effect=change):
        rejects(acquisition, "STALE_CONTEXT")


def test_fork_context_and_token_scope_remain_separate(acquisition):
    context = replace(acquisition[0].publication.context, head_repository_id=99)
    document = json.loads(acquisition[9])
    document["context"]["head_repository_id"] = 99
    fork = build_acquisition(context, json.dumps(document), acquire(acquisition).markdown)
    result = acquire(fork)
    assert result.request.publication.context.head_repository_id == 99
    assert fork[1].binding.request.publication.context.repository_id == 1


@pytest.mark.parametrize(
    "location",
    [
        "http://artifact-storage.fixture.test/archive",
        "https://evil.test/archive",
        "//artifact-storage.fixture.test/archive",
        "https://api.github.com/archive",
        "https://artifact-storage.fixture.test@evil.test/archive",
        "https://artifact-storage.fixture.test/archive#fragment",
        "https://artifact-storage.fixture.test/archive%0d%0aAuthorization",
        "https://artifact-storage.fixture.test/archive\\evil",
        "https://127.0.0.1/archive",
        "https://artifact-storage.fixture.test:443/archive",
        "https://artifact-storage.fixture.test/archive\n",
    ],
)
def test_malicious_redirects_never_receive_credentials(acquisition, location):
    acquisition[4].responses[0].headers = (("Location", location),)
    rejects(acquisition, "GITHUB_INVALID_RESPONSE" if "\n" in location else "REDIRECT_REJECTED")
    assert len(acquisition[4].calls) == 1


def test_redirect_loop_is_bounded_without_auth_forwarding(acquisition):
    stream = acquisition[4]
    stream.responses[1] = FakeStream(status=302, headers=(("Location", SIGNED_URL),))
    rejects(acquisition, "REDIRECT_REJECTED")
    assert len(stream.calls) == 2 and "Authorization" not in dict(stream.calls[1].headers)


def test_direct_api_download_and_missing_content_length(acquisition):
    acquisition[4].responses = [FakeStream(acquisition[10])]
    result = acquire(acquisition)
    assert result.archive_bytes == len(acquisition[10]) and len(acquisition[4].calls) == 1


@pytest.mark.parametrize("length", ["1", "-1", "+1", "not-a-length", "99999999999999999999999"])
def test_incorrect_content_length_is_rejected(acquisition, length):
    acquisition[4].responses[1].headers = (("Content-Length", length),)
    rejects(acquisition)


def test_actual_stream_bytes_are_bounded_without_content_length(acquisition):
    acquisition[2].limits = replace(ArtifactLimits(), max_archive_bytes=1024)
    acquisition[4].responses[1] = FakeStream(b"x" * 1025)
    rejects(acquisition, "RESOURCE_LIMIT")


@pytest.mark.parametrize("error", [TimeoutError(SIGNED_URL), RuntimeError(READ_TOKEN)])
def test_interrupted_stream_never_returns_partial_report_or_retries(acquisition, error):
    acquisition[4].responses[1].error = error
    rejects(acquisition)
    assert len(acquisition[4].calls) == 2


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_metadata_bytes", 1),
        ("max_archive_bytes", 1024),
        ("max_entries", 1),
        ("max_uncompressed_bytes", 1024),
        ("max_entry_bytes", 1024),
        ("max_ratio", 1),
        ("max_json_depth", 4),
    ],
)
def test_resource_budgets_fail_explicitly(acquisition, field, value):
    acquisition[2].limits = replace(ArtifactLimits(), **{field: value})
    rejects(acquisition)


@pytest.mark.parametrize(
    "name",
    [
        "../analysis.json",
        "/analysis.json",
        "C:/analysis.json",
        "C:\\analysis.json",
        "folder/analysis.json",
        "analysis.json\x00hidden",
        "\u202eanalysis.json",
        "secrets.txt",
    ],
)
def test_unsafe_zip_member_paths_and_unexpected_files(acquisition, name):
    if "\x00" in name:
        # zipfile sanitizes NUL names while writing; mutate wire headers instead.
        payload = zip_payload([("analysis.jsonX", acquisition[9])]).replace(
            b"analysis.jsonX", b"analysis.json\x00"
        )
    else:
        payload = zip_payload([(name, acquisition[9])])
    replace_archive(acquisition, payload)
    rejects(acquisition)


def test_duplicate_archive_entries_are_rejected(acquisition):
    with pytest.warns(UserWarning, match="Duplicate name"):
        payload = zip_payload(
            [("analysis.json", acquisition[9]), ("analysis.json", acquisition[9])]
        )
    replace_archive(acquisition, payload)
    rejects(acquisition, "INVALID_ARCHIVE")


@pytest.mark.parametrize("file_type", [stat.S_IFLNK, stat.S_IFCHR, stat.S_IFIFO, stat.S_IFDIR])
def test_symlinks_and_special_files_are_rejected(acquisition, file_type):
    entry = zipfile.ZipInfo("analysis.json")
    entry.create_system = 3
    entry.external_attr = (file_type | 0o777) << 16
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(entry, acquisition[9])
    replace_archive(acquisition, buffer.getvalue())
    rejects(acquisition, "INVALID_ARCHIVE")


def test_zip_bomb_declared_and_actual_limits(acquisition):
    payload = zip_payload([("analysis.json", "x" * (512 * 1024 + 1))])
    replace_archive(acquisition, payload)
    rejects(acquisition, "RESOURCE_LIMIT")


@pytest.mark.parametrize("method", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_unsupported_compression_is_rejected(acquisition, method):
    payload = zip_payload([("analysis.json", acquisition[9])], compression=method)
    replace_archive(acquisition, payload)
    rejects(acquisition, "INVALID_ARCHIVE")


@pytest.mark.parametrize(
    "mutation", ["crc", "truncated", "prefix", "trailer", "extra", "encrypted"]
)
def test_malformed_zip_headers_and_crc(acquisition, mutation):
    payload = bytearray(acquisition[10])
    central = payload.index(b"PK\x01\x02")
    if mutation == "crc":
        crc = struct.unpack_from("<I", payload, central + 16)[0] ^ 1
        struct.pack_into("<I", payload, central + 16, crc)
        struct.pack_into("<I", payload, 14, crc)
    elif mutation == "truncated":
        payload = payload[:-5]
    elif mutation == "prefix":
        payload = b"prefix" + payload
    elif mutation == "trailer":
        payload += b"extra"
    elif mutation == "extra":
        struct.pack_into("<H", payload, central + 30, 65535)
    else:
        struct.pack_into("<H", payload, central + 8, 1)
    replace_archive(acquisition, bytes(payload))
    rejects(acquisition, "INVALID_ARCHIVE")


def test_nested_archives_are_not_interpreted(acquisition):
    payload = zip_payload([("analysis.json", acquisition[10])])
    replace_archive(acquisition, payload, report=acquisition[10])
    rejects(acquisition, "INVALID_ARCHIVE")


def test_zip_data_descriptors_are_supported(acquisition):
    class Unseekable(io.BytesIO):
        def seek(self, *args):
            raise io.UnsupportedOperation

    buffer = Unseekable()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("analysis.json", acquisition[9])
    replace_archive(acquisition, buffer.getvalue())
    assert acquire(acquisition).artifact == acquisition[9]


@pytest.mark.parametrize(
    "mutation",
    [
        "duplicate",
        "schema",
        "status",
        "completion",
        "summary",
        "redaction",
        "noncanonical",
        "unknown",
    ],
)
def test_invalid_report_schema_canonicalization_and_redaction(acquisition, mutation):
    document = json.loads(acquisition[9])
    if mutation == "schema":
        document["schema_version"] = 2
    elif mutation == "status":
        document["report"]["status"] = "everything-is-fine"
    elif mutation == "completion":
        document["report"]["comparison_complete"] = 1
    elif mutation == "summary":
        document["report"]["summary"]["changed_paths"] = 0
    elif mutation == "redaction":
        password = next(c for c in document["report"]["changes"] if c["key"] == "password")
        password["after"]["value"] = AFTER
    elif mutation == "unknown":
        document["untrusted_approval"] = {"approved": True}
    text = json.dumps(document, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    if mutation == "duplicate":
        text = text.replace('"schema_version":1', '"schema_version":1,"schema_version":1', 1)
    elif mutation == "noncanonical":
        text += "\n"
    replace_archive(acquisition, zip_payload([("analysis.json", text)]), report=text)
    rejects(acquisition)


def test_report_digest_and_archive_digest_are_distinct(acquisition):
    producers = acquisition[5]
    producers.receipt = replace(
        producers.receipt,
        analysis=replace(
            producers.receipt.analysis, report_sha256=producers.receipt.analysis.archive_sha256
        ),
    )
    rejects(acquisition, "REPORT_INTEGRITY_FAILED")


def test_markdown_must_equal_safe_regeneration(acquisition):
    text = '<img src="https://evil.test"> @everyone ' + READ_TOKEN
    payload = zip_payload([("analysis.json", acquisition[9]), ("report.md", text)])
    replace_archive(acquisition, payload)
    rejects(acquisition, "MARKDOWN_MISMATCH")


def test_incomplete_reports_cannot_be_verified_as_clean(acquisition):
    from helm_valuetrace.git_analysis.report import failure
    from helm_valuetrace.snapshot_analysis import AnalysisOutcome

    request = acquisition[0]
    bundle = bundle_result(
        failure(AnalysisOutcome.RESOURCE_LIMIT, "INPUT_BYTES_LIMIT"),
        request.publication.context,
        profile="bubblewrap-v1",
    )
    text = canonical_artifact(bundle.artifact)
    replace_archive(acquisition, zip_payload([("analysis.json", text)]), report=text)
    rejects(acquisition, "INCOMPLETE_ANALYSIS")


def test_credentials_expire_and_close_without_implicit_renewal(acquisition):
    credentials, clock = acquisition[1], acquisition[6]
    clock.elapsed = 301
    rejects(acquisition)
    assert not acquisition[4].calls
    clock.elapsed = 0
    credentials.close()
    rejects(acquisition)
    assert not acquisition[4].calls


def test_publisher_credentials_are_never_used_for_download(acquisition):
    request = acquisition[0]
    client, *_ = build_client(request.publication.context, acquisition[9])
    altered = list(acquisition)
    altered[1] = client.http.credentials
    rejects(tuple(altered), "INVALID_READ_SCOPE")
    assert not acquisition[4].calls


@pytest.mark.parametrize(
    "scope,value",
    [("pull_requests", "write"), ("actions", "write"), ("contents", "write"), ("issues", "read")],
)
def test_read_issuance_rejects_permission_escalation(acquisition, scope, value):
    request, _, _, api, _, _, _, issuer, *_ = acquisition
    api.token_response["permissions"][scope] = value
    with pytest.raises(ArtifactAcquisitionError, match="INVALID_READ_SCOPE"):
        issuer.issue(request)


@pytest.mark.parametrize("component", ["approvals", "signers", "transport"])
def test_read_issuer_requires_independent_services(acquisition, component):
    issuer = acquisition[7]
    setattr(issuer, component, None)
    before = len(acquisition[3].calls)
    with pytest.raises(ArtifactAcquisitionError, match="READ_AUTHORIZATION_REQUIRED"):
        issuer.issue(acquisition[0])
    assert len(acquisition[3].calls) == before


@pytest.mark.parametrize(
    "status,code",
    [
        (401, "UNAUTHORIZED"),
        (403, "PERMISSION"),
        (404, "NOT_FOUND"),
        (429, "RATE_LIMIT"),
        (500, "TEMPORARY"),
    ],
)
def test_download_http_failures_are_safe_without_retries(acquisition, status, code):
    acquisition[4].responses = [FakeStream(READ_TOKEN.encode(), status=status)]
    rejects(acquisition, "GITHUB_" + code)
    assert len(acquisition[4].calls) == 1


def test_rate_limit_retry_after_is_exposed_without_url_or_body(acquisition):
    acquisition[4].responses = [FakeStream(status=429, headers=(("Retry-After", "120"),))]
    assert rejects(acquisition, "GITHUB_RATE_LIMIT").retry_after_seconds == 120


def test_temp_files_cleaned_after_success_and_failed_acquisition(acquisition, tmp_path):
    temporary = tmp_path / "acquisition-temporary"
    temporary.mkdir()
    with patch.object(tempfile, "tempdir", str(temporary)):
        assert acquire(acquisition)
        assert not list(temporary.iterdir())
    acquisition[4].responses = [FakeStream(status=200, error=RuntimeError(SIGNED_URL))]
    with patch.object(tempfile, "tempdir", str(temporary)):
        rejects(acquisition)
        assert not list(temporary.iterdir())


def test_producer_revocation_blocks_reuse_of_verified_approval(acquisition):
    result = acquire(acquisition)
    provider = result.approval_provider(producer_provider=acquisition[5], clock=acquisition[6].wall)
    acquisition[5].receipt = None
    with pytest.raises(GitHubAPIError):
        provider.verified_analysis(result.request.publication.context, 51)


def test_download_deadline_is_checked_after_blocking_transport(acquisition):
    stream, clock = acquisition[4], acquisition[6]
    original = stream.open

    def slow(request):
        response = original(request)
        clock.elapsed = 31
        return response

    with patch.object(stream, "open", side_effect=slow):
        rejects(acquisition, "DEADLINE_EXCEEDED")


def test_producer_service_is_inside_overall_deadline(acquisition):
    provider, clock = acquisition[5], acquisition[6]
    original = provider.approve_producer

    def slow(request):
        clock.elapsed = 31
        return original(request)

    with patch.object(provider, "approve_producer", side_effect=slow):
        rejects(acquisition, "DEADLINE_EXCEEDED")
    assert not acquisition[4].calls


def test_private_paths_urls_tokens_never_reach_logs_or_results(acquisition, caplog, capsys):
    result = acquire(acquisition)
    captured = capsys.readouterr()
    visible = (
        repr(result)
        + repr(acquisition[1])
        + repr(acquisition[4].calls)
        + caplog.text
        + captured.out
        + captured.err
    )
    for secret in (SIGNED_URL, READ_TOKEN, CANARY, AFTER):
        assert secret not in visible + result.artifact + result.markdown


@pytest.mark.parametrize("secret", [READ_TOKEN, SIGNED_URL, "SIGNED_URL_CANARY_62a405"])
def test_known_transport_secrets_in_otherwise_valid_reports_are_rejected(acquisition, secret):
    document = json.loads(acquisition[9])
    message = next(c for c in document["report"]["changes"] if c["key"] == "message")
    message["after"]["value"] = secret
    text = canonical_artifact(json.dumps(document))
    replace_archive(acquisition, zip_payload([("analysis.json", text)]), report=text)
    rejects(acquisition, "INVALID_REPORT")


def test_central_header_cannot_hide_actual_decompression_overflow(acquisition):
    payload = bytearray(zip_payload([("analysis.json", acquisition[9])]))
    central = payload.index(b"PK\x01\x02")
    struct.pack_into("<I", payload, central + 24, 10)
    struct.pack_into("<I", payload, 22, 10)
    replace_archive(acquisition, bytes(payload))
    rejects(acquisition, "RESOURCE_LIMIT")


def test_trailing_deflate_data_is_not_ignored(acquisition):
    payload = bytearray(zip_payload([("analysis.json", acquisition[9])]))
    central = payload.index(b"PK\x01\x02")
    compressed = struct.unpack_from("<I", payload, central + 20)[0]
    payload[central:central] = b"junk"
    central += 4
    struct.pack_into("<I", payload, central + 20, compressed + 4)
    struct.pack_into("<I", payload, 18, compressed + 4)
    struct.pack_into("<I", payload, len(payload) - 6, central)
    replace_archive(acquisition, bytes(payload))
    rejects(acquisition, "INVALID_ARCHIVE")


@pytest.mark.parametrize(
    "headers",
    [
        (("Content-Length", "1"), ("content-length", "1")),
        (("Invalid\nName", "value"),),
        (("Content-Encoding", "gzip"),),
        (("X-Extra", "x" * 16385),),
    ],
)
def test_response_headers_are_bounded_and_unambiguous(acquisition, headers):
    acquisition[4].responses[1].headers = headers
    rejects(acquisition)


def test_api_metadata_download_url_is_not_used_as_authority(acquisition):
    api = acquisition[3]
    api.documents[api.root + "/actions/artifacts/51"]["archive_download_url"] = (
        "https://evil.test/" + READ_TOKEN
    )
    assert acquire(acquisition)
    assert (
        acquisition[4].calls[0].url
        == "https://api.github.com" + api.root + "/actions/artifacts/51/zip"
    )


def test_forged_verified_result_cannot_release_mismatched_member_approval(acquisition):
    original = acquire(acquisition)
    forged = replace(original, artifact=original.artifact + "\n")
    provider = forged.approval_provider(producer_provider=acquisition[5], clock=acquisition[6].wall)
    with pytest.raises(GitHubAPIError):
        provider.verified_analysis(original.request.publication.context, 51)


def test_producer_exception_details_are_safe_at_both_boundaries(acquisition):
    result = acquire(acquisition)
    provider = result.approval_provider(producer_provider=acquisition[5], clock=acquisition[6].wall)
    with patch.object(
        acquisition[5], "approve_producer", side_effect=RuntimeError(SIGNED_URL + READ_TOKEN)
    ):
        rejects(acquisition)
        with pytest.raises(GitHubAPIError) as caught:
            provider.verified_analysis(result.request.publication.context, 51)
        assert caught.value.__context__ is None and SIGNED_URL not in str(caught.value)


def test_verified_approval_cannot_cross_pr_or_repository(acquisition):
    result = acquire(acquisition)
    provider = result.approval_provider(producer_provider=acquisition[5], clock=acquisition[6].wall)
    for context in (
        replace(result.request.publication.context, pull_request=8),
        replace(result.request.publication.context, repository_id=99),
    ):
        with pytest.raises(GitHubAPIError):
            provider.verified_analysis(context, 51)


def test_permission_revocation_and_api_failure_prevent_download(acquisition):
    api = acquisition[3]
    api.overrides[("GET", "/installation/repositories")] = reply({"message": READ_TOKEN}, 403)
    rejects(acquisition, "GITHUB_PERMISSION")
    assert not acquisition[4].calls


def test_read_issuer_ambiguous_post_timeout_is_not_retried(acquisition):
    request, _, _, api, _, _, _, issuer, *_ = acquisition
    route = "/app/installations/41/access_tokens"
    before = sum(r.method == "POST" for r in api.calls)

    def timeout(_request):
        raise TimeoutError(READ_TOKEN)

    api.overrides[("POST", route)] = timeout
    with pytest.raises(ArtifactAcquisitionError, match="GITHUB_TIMEOUT"):
        issuer.issue(request)
    assert sum(r.method == "POST" for r in api.calls) == before + 1


def test_unicode_report_values_preserve_canonical_ascii_transfer(acquisition):
    document = json.loads(acquisition[9])
    message = next(c for c in document["report"]["changes"] if c["key"] == "message")
    message["after"]["value"] = "مرحبا 🌍"
    text = canonical_artifact(json.dumps(document, ensure_ascii=True))
    replace_archive(acquisition, zip_payload([("analysis.json", text)]), report=text)
    assert (
        json.loads(acquire(acquisition).artifact)["report"]["changes"]
        == document["report"]["changes"]
    )


def test_zip_unicode_name_collision_does_not_merge_distinct_members(acquisition):
    payload = zip_payload([("café.json", acquisition[9]), ("cafe\u0301.json", acquisition[9])])
    replace_archive(acquisition, payload)
    rejects(acquisition, "INVALID_ARCHIVE")


def test_directory_nesting_is_rejected_without_extraction(acquisition):
    payload = zip_payload([("nested/" * 100 + "analysis.json", acquisition[9])])
    replace_archive(acquisition, payload)
    rejects(acquisition, "INVALID_ARCHIVE")


def test_read_access_approval_cannot_cross_pr_before_issuance(acquisition):
    request, _, _, api, _, _, _, issuer, grants, *_ = acquisition
    grants.grant = replace(
        grants.grant,
        request=replace(
            request,
            publication=replace(
                request.publication, context=replace(request.publication.context, pull_request=8)
            ),
        ),
    )
    before = len(api.calls)
    with pytest.raises(ArtifactAcquisitionError, match="INVALID_READ_APPROVAL"):
        issuer.issue(request)
    assert len(api.calls) == before


@pytest.mark.parametrize("kind", ["installation", "repository", "expiration"])
def test_read_issuance_checks_installation_repository_and_expiration(acquisition, kind):
    request, _, _, api, _, _, clock, issuer, *_ = acquisition
    if kind == "installation":
        api.documents["/app/installations/41"]["id"] = 99
    elif kind == "repository":
        api.token_response["repositories"] = [{**api.documents[api.root], "id": 99}]
    else:
        from tests.rest_fixtures import timestamp

        api.token_response["expires_at"] = timestamp(clock.wall() + 60)
    with pytest.raises(ArtifactAcquisitionError):
        issuer.issue(request)


def test_repository_scope_change_blocks_reading_artifact(acquisition):
    api = acquisition[3]
    api.documents["/installation/repositories"]["repositories"] = [
        {**api.documents[api.root], "id": 99}
    ]
    rejects(acquisition, "INVALID_READ_SCOPE")
    assert not acquisition[4].calls


def test_expired_producer_receipt_is_not_released(acquisition):
    acquisition[5].receipt = replace(acquisition[5].receipt, expires_at=acquisition[6].now - 1)
    rejects(acquisition)
    assert not acquisition[4].calls


def test_missing_artifact_does_not_attempt_download(acquisition):
    api = acquisition[3]
    api.overrides[("GET", api.root + "/actions/artifacts/51")] = reply({"message": SIGNED_URL}, 404)
    rejects(acquisition, "GITHUB_NOT_FOUND")
    assert not acquisition[4].calls


def test_complete_policy_violation_remains_explicit(acquisition):
    document = json.loads(acquisition[9])
    document["report"]["status"], document["native_exit_code"] = "violations", 2
    head = document["report"]["validation"]["head"]
    head.update(unknown_keys=1, status="violations", failed=True)
    text = canonical_artifact(json.dumps(document))
    replace_archive(acquisition, zip_payload([("analysis.json", text)]), report=text)
    verified = acquire(acquisition)
    assert json.loads(verified.artifact)["report"]["status"] == "violations"
    assert "Validation or policy violations" in verified.markdown


@pytest.mark.parametrize("field", ["repository_id", "run_id", "run_attempt", "job_id"])
def test_forged_metadata_cannot_release_verification_approval(acquisition, field):
    original = acquire(acquisition)
    forged = replace(original, metadata=replace(original.metadata, **{field: 99}))
    provider = forged.approval_provider(producer_provider=acquisition[5], clock=acquisition[6].wall)
    with pytest.raises(GitHubAPIError):
        provider.verified_analysis(original.request.publication.context, 51)
