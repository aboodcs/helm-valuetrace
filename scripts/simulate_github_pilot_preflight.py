"""Check an offline acceptance PLAN, never authenticate evidence or authorize a pilot.

Checkout-only (simulate_* is excluded from distributions). No subprocess, network,
credentials, provider selection, workflow changes or publication capability.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

STATUSES = frozenset(("SATISFIED OFFLINE", "READY FOR AUTHORIZED TEST", "UNVERIFIED", "BLOCKED"))
FIELDS = frozenset(
    (
        "schema_version",
        "scope",
        "pilot_authorized",
        "publication_enabled",
        "decisions",
        "checks",
        "offline_commands",
        "future_stages",
        "capture_contract",
    )
)


def unique(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("SPEC_INVALID")
        result[key] = value
    return result


def validate(document):
    if type(document) is not dict or set(document) != FIELDS:
        raise ValueError("SPEC_INVALID")
    if (
        type(document["schema_version"]) is not int
        or document["schema_version"] != 1
        or document["scope"] != "offline-pilot-acceptance-plan"
        or document["pilot_authorized"] is not False
        or document["publication_enabled"] is not False
        or document["decisions"] != {"production": "NO-GO", "pilot": "NO-GO"}
    ):
        raise ValueError("SPEC_INVALID")
    checks = document["checks"]
    if type(checks) is not list or len(checks) != 16:
        raise ValueError("SPEC_INVALID")
    required = {"id", "name", "status", "pass_if", "fail_if", "evidence", "offline_tests"}
    for identifier, check in zip("ABCDEFGHIJKLMNOP", checks, strict=True):
        if (
            type(check) is not dict
            or set(check) != required
            or check["id"] != identifier
            or check["status"] not in STATUSES
            or type(check["name"]) is not str
            or not 1 <= len(check["name"]) <= 128
        ):
            raise ValueError("SPEC_INVALID")
        for field in ("pass_if", "fail_if", "evidence", "offline_tests"):
            value = check[field]
            if type(value) is not list or not 0 < len(value) <= 16:
                raise ValueError("SPEC_INVALID")
            if any(type(item) is not str or not 0 < len(item) <= 2048 for item in value):
                raise ValueError("SPEC_INVALID")
    if checks[12]["status"] != "BLOCKED":  # M: separately authorized first write
        raise ValueError("SPEC_INVALID")
    for field in ("offline_commands", "future_stages"):
        if type(document[field]) is not list or not 0 < len(document[field]) <= 16:
            raise ValueError("SPEC_INVALID")
    for position, stage in enumerate(document["future_stages"]):
        if (
            type(stage) is not dict
            or type(stage.get("stage")) is not int
            or stage["stage"] != position
            or stage.get("allowed_now") is not (position == 0)
            or (position > 0 and stage.get("publication_enabled") is not False)
        ):
            raise ValueError("SPEC_INVALID")
    if (
        type(document["capture_contract"]) is not dict
        or document["capture_contract"].get("current_capture_authorized") is not False
    ):
        raise ValueError("SPEC_INVALID")
    return {
        "plan_validation": "PASS",
        "checks": 16,
        "evidence_authenticated": False,
        "pilot_authorized": False,
        "production": "NO-GO",
        "pilot": "NO-GO",
        "publication": "LIVE_PUBLICATION_DISABLED",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", type=Path, required=True)
    args = parser.parse_args()
    result = None
    try:
        with args.spec.open("rb") as stream:
            raw = stream.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            raise ValueError("SPEC_INVALID")
        document = json.loads(raw, object_pairs_hook=unique, parse_constant=invalid_constant)
        result = validate(document)
    except (ValueError, TypeError, KeyError, OSError, RecursionError):
        pass
    if result is None:
        print('{"plan_validation":"FAIL","pilot_authorized":false,"pilot":"NO-GO"}')
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


def invalid_constant(_value):
    raise ValueError("SPEC_INVALID")


if __name__ == "__main__":
    raise SystemExit(main())
