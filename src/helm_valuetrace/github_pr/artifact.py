"""Bounded schema verification. A checksum is integrity, never authorization."""

from __future__ import annotations

import json
from dataclasses import asdict

from helm_valuetrace.pr_reporting import MarkdownLimits, render_pr_report
from helm_valuetrace.pr_reporting.schema import (
    _constant,
    _integer,
    _pairs,
    _preflight,
    keys,
    validate_report,
)
from helm_valuetrace.snapshot_analysis.report import encode_bounded

from .models import AnalysisBundle, IntegrationError, PRContext

PROFILES = ("bubblewrap-v1", "offline-fixture-v1", "unavailable")


def native_exit(status, fail_on_changes=False):
    return {
        "clean": 0,
        "changed": 5 if fail_on_changes else 0,
        "violations": 2,
        "invalid_input": 1,
        "resource_limit": 4,
        "chart_error": 3,
        "internal_error": 4,
    }[status]


def bundle_result(
    result,
    context,
    *,
    profile,
    fail_on_changes=False,
    markdown_limits=MarkdownLimits(),
    max_artifact_bytes=512 * 1024,
):
    context.validate()
    document = validate_report(result, markdown_limits)
    code = native_exit(document["status"], fail_on_changes)
    encoded = encode_bounded(
        {
            "schema_version": 1,
            "context": asdict(context),
            "isolation_profile": profile,
            "native_exit_code": code,
            "report": document,
        },
        max_artifact_bytes,
    )
    if encoded is None:
        raise IntegrationError("ARTIFACT_BYTES_LIMIT")
    # Validate the same representation the trusted consumer will use.
    decode_artifact(encoded, maximum=max_artifact_bytes, markdown_limits=markdown_limits)
    return AnalysisBundle(
        encoded, render_pr_report(result, limits=markdown_limits).markdown, document["status"], code
    )


def decode_artifact(text, *, maximum=512 * 1024, markdown_limits=MarkdownLimits()):
    rejected = False
    try:
        _preflight(text, maximum)
        document = json.loads(
            text, object_pairs_hook=_pairs, parse_int=_integer, parse_constant=_constant
        )
        keys(
            document,
            ("schema_version", "context", "isolation_profile", "native_exit_code", "report"),
        )
        if type(document["schema_version"]) is not int or document["schema_version"] != 1:
            raise ValueError
        keys(document["context"], PRContext.__dataclass_fields__)
        context = PRContext(**document["context"])
        context.validate()
        if document["isolation_profile"] not in PROFILES:
            raise ValueError
        report_json = encode_bounded(document["report"], markdown_limits.max_input_bytes)
        if report_json is None:
            raise ValueError
        report = validate_report(report_json, markdown_limits)
        code = document["native_exit_code"]
        if type(code) is not int or code not in (
            native_exit(report["status"]),
            native_exit(report["status"], True),
        ):
            raise ValueError
        git = report["metadata"].get("git")
        if report["comparison_complete"] and (
            git is None
            or git["object_format"] != "sha1"
            or git["base_commit"] != context.base_sha
            or git["head_commit"] != context.head_sha
        ):
            raise ValueError
        if document["isolation_profile"] == "unavailable" and report["comparison_complete"]:
            raise ValueError
    except Exception:
        rejected = True
    if rejected:
        # Do not retain rejected secrets in this exception's frame or chain.
        text = document = report_json = report = context = git = None
        raise IntegrationError("INVALID_ARTIFACT") from None
    return context, report_json, document["isolation_profile"], code
