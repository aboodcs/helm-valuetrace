"""Actual Action output to existing strict reader; GitHub wire fixtures are synthetic."""

from __future__ import annotations

import hashlib
import io
import os
import stat
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from github_action import pr, run

from helm_valuetrace.github_pr.artifact import bundle_result
from helm_valuetrace.github_pr.artifact_acquisition.archive import validate_archive
from helm_valuetrace.github_pr.artifact_acquisition.errors import ArtifactAcquisitionError
from helm_valuetrace.github_pr.artifact_acquisition.models import ArtifactLimits
from helm_valuetrace.github_pr.artifact_acquisition.producer import build_canonical_archive
from helm_valuetrace.github_pr.artifact_acquisition.report import validate_payload
from tests.artifact_fixtures import build_acquisition, zip_payload
from tests.integration.test_github_pr_action import config_file, environment
from tests.test_github_pr import fixture as fixture


@pytest.fixture
def produced(fixture):
    _repo, config, result, _bundle = fixture
    bundle = bundle_result(result, config.context, profile="bubblewrap-v1")
    transfer = build_canonical_archive(bundle.artifact)
    request = build_acquisition(config.context, bundle.artifact, bundle.markdown)[0]
    return config, bundle, transfer, request


def test_real_analysis_report_produces_deterministic_strict_local_archive(produced):
    _config, bundle, transfer, request = produced
    assert build_canonical_archive(bundle.artifact) == transfer
    assert transfer.artifact != bundle.artifact
    assert transfer.archive_sha256 == hashlib.sha256(transfer.archive).hexdigest()
    assert transfer.report_sha256 == hashlib.sha256(transfer.artifact.encode()).hexdigest()
    members, expanded = validate_archive(
        io.BytesIO(transfer.archive), len(transfer.archive), request, ArtifactLimits(), lambda: None
    )
    assert set(members) == {"analysis.json", "report.md"}
    assert expanded == len(members["analysis.json"]) + len(members["report.md"])
    assert validate_payload(members, request, ArtifactLimits()) == (
        transfer.artifact,
        transfer.markdown,
    )
    with zipfile.ZipFile(io.BytesIO(transfer.archive)) as archive:
        assert all(stat.S_ISREG(info.external_attr >> 16) for info in archive.infolist())
        assert all(
            not info.extra and info.compress_type == zipfile.ZIP_STORED
            for info in archive.infolist()
        )


def test_actual_action_diagnostics_mismatch_but_transfer_outputs_match(produced, fixture, tmp_path):
    config, bundle, transfer, request = produced
    repo = fixture[0]
    path = config_file(tmp_path, config)
    with (
        patch.dict(os.environ, environment(repo, tmp_path, path)),
        patch.object(pr, "analyze_pull_request", return_value=bundle),
    ):
        assert run.main() == 0
    outputs = dict(line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines())
    diagnostic = Path(outputs["report-path"])
    old_archive = zip_payload(((diagnostic.name, diagnostic.read_bytes()),))
    with pytest.raises(ArtifactAcquisitionError, match="INVALID_ARCHIVE"):
        validate_archive(
            io.BytesIO(old_archive), len(old_archive), request, ArtifactLimits(), lambda: None
        )
    with pytest.raises(ArtifactAcquisitionError, match="INVALID_REPORT"):
        validate_payload({"analysis.json": diagnostic.read_bytes()}, request, ArtifactLimits())
    members = Path(outputs["artifact-directory"])
    assert {p.name for p in members.iterdir()} == {"analysis.json", "report.md"}
    assert (members / "analysis.json").read_text() == transfer.artifact
    assert (members / "report.md").read_text() == transfer.markdown
    assert Path(outputs["archive-path"]).read_bytes() == transfer.archive
    assert members.stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in members.iterdir())
    assert outputs["publication-status"] == "disabled"


@pytest.mark.parametrize(
    "kind", ["nested-zip", "extra-member", "directory", "symlink", "extra-field"]
)
def test_platform_like_wrapping_never_relaxes_archive_restrictions(produced, kind):
    _config, _bundle, transfer, request = produced
    if kind == "nested-zip":
        payload = zip_payload((("report.zip", transfer.archive),))
    elif kind == "extra-member":
        payload = zip_payload((("analysis.json", transfer.artifact), ("extra.txt", "untrusted")))
    elif kind == "directory":
        payload = zip_payload((("members/analysis.json", transfer.artifact),))
    else:
        output = io.BytesIO()
        info = zipfile.ZipInfo("analysis.json")
        if kind == "symlink":
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
        else:
            info.extra = b"\x55\x54\x05\x00\x01\x00\x00\x00\x00"
        with zipfile.ZipFile(output, "w") as archive:
            archive.writestr(info, transfer.artifact)
        payload = output.getvalue()
    with pytest.raises(ArtifactAcquisitionError):
        validate_archive(io.BytesIO(payload), len(payload), request, ArtifactLimits(), lambda: None)


@pytest.mark.parametrize("profile", ["offline-fixture-v1", "unavailable"])
def test_nonisolated_report_cannot_get_a_consumer_transfer_profile(fixture, profile):
    _repo, config, result, _bundle = fixture
    if profile == "unavailable":
        from helm_valuetrace.git_analysis.report import failure
        from helm_valuetrace.snapshot_analysis import AnalysisOutcome

        result = failure(AnalysisOutcome.INTERNAL_ERROR, "FAILED")
    bundle = bundle_result(result, config.context, profile=profile)
    with pytest.raises(ArtifactAcquisitionError):
        build_canonical_archive(bundle.artifact)


@pytest.mark.parametrize(
    "field,value",
    [("max_entries", 1), ("max_archive_bytes", 1024), ("max_uncompressed_bytes", 1024)],
)
def test_canonical_producer_preserves_consumer_resource_limits(produced, field, value):
    _config, bundle, _transfer, _request = produced
    with pytest.raises(ArtifactAcquisitionError, match="RESOURCE_LIMIT"):
        build_canonical_archive(bundle.artifact, limits=replace(ArtifactLimits(), **{field: value}))
