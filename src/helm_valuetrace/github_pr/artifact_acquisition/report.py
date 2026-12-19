"""Canonical transfer JSON and existing safe schema/renderer verification."""

import json

from helm_valuetrace.github_pr.artifact import decode_artifact
from helm_valuetrace.github_pr.rest_http import parse_json
from helm_valuetrace.pr_reporting import MarkdownLimits, render_pr_report

from .errors import check, safe


def depth_bound(text, maximum):
    depth, quoted, escaped = 0, False, False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            check(depth <= maximum, "RESOURCE_LIMIT")
        elif char in "]}":
            depth -= 1
            check(depth >= 0, "INVALID_REPORT")


@safe
def canonical_artifact(text, *, maximum=512 * 1024):
    """Trusted producer helper: transfer form uses sorted keys, compact ASCII JSON.

    Does not change CLI/Action encoding. Not RFC 8785; schema version 1 uses the
    existing Python JSON scalar representation. Validate before canonicalizing.
    """
    check(type(text) is str and len(text) <= maximum and text.isascii(), "INVALID_REPORT")
    decode_artifact(text, maximum=maximum)
    document = parse_json(text.encode("utf-8"), maximum)
    encoded = json.dumps(
        document, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":")
    )
    check(len(encoded) <= maximum, "RESOURCE_LIMIT")
    return encoded


def validate_payload(members, request, limits, *, forbidden=()):
    raw = members[request.report_member]
    check(len(raw) <= limits.max_report_bytes, "RESOURCE_LIMIT")
    text = raw.decode("utf-8")
    depth_bound(text, limits.max_json_depth)
    check(canonical_artifact(text, maximum=limits.max_report_bytes) == text, "INVALID_REPORT")
    context, report, profile, _code = decode_artifact(text, maximum=limits.max_report_bytes)
    check(context == request.publication.context and profile == "bubblewrap-v1", "INVALID_REPORT")
    document = parse_json(report.encode("utf-8"), limits.max_report_bytes)
    pending = [parse_json(raw, limits.max_report_bytes)]
    while pending:
        item = pending.pop()
        if type(item) is str:
            check(not any(secret in item for secret in forbidden), "INVALID_REPORT")
        elif type(item) is dict:
            pending.extend(item.keys())
            pending.extend(item.values())
        elif type(item) is list:
            pending.extend(item)
    check(document["comparison_complete"] is True, "INCOMPLETE_ANALYSIS")
    rendered = render_pr_report(
        report, limits=MarkdownLimits(max_markdown_bytes=limits.max_markdown_bytes)
    )
    check(rendered.comparison_complete, "INCOMPLETE_ANALYSIS")
    if request.markdown_member in members:
        markdown = members[request.markdown_member]
        check(len(markdown) <= limits.max_markdown_bytes, "RESOURCE_LIMIT")
        check(markdown == rendered.markdown.encode("utf-8"), "MARKDOWN_MISMATCH")
    return text, rendered.markdown
