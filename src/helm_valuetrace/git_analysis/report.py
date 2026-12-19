"""Add safe immutable Git identities within the existing bounded schema-1 contract."""

from __future__ import annotations

import json

from helm_valuetrace.snapshot_analysis.models import decode_report
from helm_valuetrace.snapshot_analysis.report import encode_bounded, failure_report


def attach_git(report, metadata, maximum):
    document = report.to_dict()
    document["metadata"]["git"] = metadata
    encoded = encode_bounded(document, maximum)
    if encoded is not None:
        return decode_report(encoded)
    entries = document["changes"]
    original = len(entries)
    omitted = document["truncation"]["omitted_changes"]

    def prefix(count):
        document["changes"] = entries[:count]
        document["truncation"].update(
            truncated=True, byte_limit=True, omitted_changes=omitted + original - count
        )
        return encode_bounded(document, maximum)

    # A bounded original report is already safe to materialize. Search avoids
    # repeatedly serializing thousands of decreasing prefixes linearly.
    best = prefix(0)
    if best is None:
        raise RuntimeError("Git report envelope exceeds configured limit")
    low, high = 0, original
    while low < high:
        middle = (low + high + 1) // 2
        candidate = prefix(middle)
        if candidate is None:
            high = middle - 1
        else:
            best = candidate
            low = middle
    return decode_report(best)


def failure(outcome, code, maximum=2048, metadata=None):
    document = json.loads(failure_report(outcome, code))
    document["metadata"]["git"] = metadata or {
        "base_commit": None,
        "head_commit": None,
        "object_format": None,
    }
    encoded = encode_bounded(document, maximum)
    if encoded is None:
        raise RuntimeError("Git failure envelope exceeds configured limit")
    return decode_report(encoded)
