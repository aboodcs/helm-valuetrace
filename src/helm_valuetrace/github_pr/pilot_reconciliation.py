"""Bounded read-only event correlation, not admission, retry or authorization."""

import json
from dataclasses import dataclass

from .app_github_contract import AppDeliveryReader
from .pilot_auth import check, safe
from .pilot_capture import SQLiteCaptureLedger


@dataclass(frozen=True)
class DeliveryCorrelation:
    guid: str
    attempt_id: int
    redelivery: bool
    status_code: int | None
    local_event_received: bool
    disposition: str  # received_event / missing_event / metadata_mismatch
    # Stable GUID cannot identify which numeric send reached this endpoint.
    attempt_receipt_verified: bool = False
    analysis_authorized: bool = False


@safe
def correlate_deliveries(*, reader, ledger, deadline, cancellation, max_pages=2):
    check(type(reader) is AppDeliveryReader and type(ledger) is SQLiteCaptureLedger)
    check(type(max_pages) is int and 1 <= max_pages <= 10)
    by_guid = {record.guid: record for record in ledger.records()}
    attempts, page = {}, 1
    for _ in range(max_pages):
        listing = reader.list_page(page=page, deadline=deadline, cancellation=cancellation)
        for attempt in listing.attempts:
            check(attempt.app_id == ledger.scope.app_id, "INVALID_DELIVERY_METADATA")
            old = attempts.get(attempt.attempt_id)
            check(old is None or old == attempt, "INVALID_DELIVERY_METADATA")
            attempts[attempt.attempt_id] = attempt
        if listing.next_page is None:
            break
        page = listing.next_page
    else:
        # Incomplete listing cannot be represented as "nothing missed".
        check(False, "PILOT_DEADLINE")
    result = []
    for attempt in sorted(attempts.values(), key=lambda a: (a.delivered_at, a.attempt_id)):
        scope = ledger.scope
        if attempt.event == "pull_request":
            if (attempt.installation_id, attempt.repository_id) != (
                scope.installation_id,
                scope.repository_id,
            ):
                continue
        elif attempt.event != "ping":
            continue
        record = by_guid.get(attempt.guid)
        disposition = "missing_event"
        if record is not None:
            projection = json.loads(record.projection)
            disposition = (
                "received_event"
                if (record.event == attempt.event and projection.get("action") == attempt.action)
                else "metadata_mismatch"
            )
        result.append(
            DeliveryCorrelation(
                attempt.guid,
                attempt.attempt_id,
                attempt.redelivery,
                attempt.status_code,
                record is not None,
                disposition,
            )
        )
    return tuple(result)
