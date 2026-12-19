"""Data-only canonical ZIP producer. Packaging never establishes provenance."""

from __future__ import annotations

import hashlib
import io
import json
import stat
import zipfile
from dataclasses import dataclass, field

from helm_valuetrace.github_pr.artifact import decode_artifact
from helm_valuetrace.pr_reporting import MarkdownLimits, render_pr_report

from .archive import validate_archive
from .errors import check, safe
from .models import ArtifactLimits
from .report import canonical_artifact, depth_bound


@dataclass(frozen=True)
class CanonicalArchive:
    archive: bytes = field(repr=False)
    artifact: str = field(repr=False)
    markdown: str = field(repr=False)
    archive_sha256: str
    report_sha256: str


@dataclass(frozen=True)
class _Members:
    report_member: str = "analysis.json"
    markdown_member: str = "report.md"


@safe
def build_canonical_archive(artifact: str, *, limits=ArtifactLimits()) -> CanonicalArchive:
    """Produce the existing consumer's exact local profile, not a GitHub wire profile.

    Root members, timestamps, regular-file modes and stored compression are fixed.
    GitHub upload/download wrapping and metadata digest semantics remain separate.
    Completion/profile here are data checks, never authenticated runner evidence.
    """
    check(type(limits) is ArtifactLimits, "INVALID_REQUEST")
    limits.validate()
    canonical = canonical_artifact(artifact, maximum=limits.max_report_bytes)
    depth_bound(canonical, limits.max_json_depth)
    _context, report, profile, _code = decode_artifact(canonical)
    check(profile == "bubblewrap-v1", "INVALID_REPORT")
    check(json.loads(report)["comparison_complete"] is True, "INCOMPLETE_ANALYSIS")
    rendered = render_pr_report(
        report, limits=MarkdownLimits(max_markdown_bytes=limits.max_markdown_bytes)
    )
    check(rendered.comparison_complete, "INCOMPLETE_ANALYSIS")
    members = (
        ("analysis.json", canonical.encode("ascii")),
        ("report.md", rendered.markdown.encode()),
    )
    check(
        len(members) <= limits.max_entries
        and sum(len(data) for _name, data in members) <= limits.max_uncompressed_bytes
        and all(0 < len(data) <= limits.max_entry_bytes for _name, data in members),
        "RESOURCE_LIMIT",
    )
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED, allowZip64=False) as archive:
        for name, data in members:
            info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o600) << 16
            archive.writestr(info, data)
    payload = output.getvalue()
    check(len(payload) <= limits.max_archive_bytes, "RESOURCE_LIMIT")
    # Exercise the same strict parser; no permissive alternative ZIP reader.
    parsed, _expanded = validate_archive(
        io.BytesIO(payload), len(payload), _Members(), limits, lambda: None
    )
    check(parsed == dict(members), "INVALID_ARCHIVE")
    return CanonicalArchive(
        payload,
        canonical,
        rendered.markdown,
        hashlib.sha256(payload).hexdigest(),
        hashlib.sha256(members[0][1]).hexdigest(),
    )
