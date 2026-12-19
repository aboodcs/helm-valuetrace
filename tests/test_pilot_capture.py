"""Real private SQLite/ASGI and synthetic RSA/API tests; no listener or network."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import multiprocessing
import os
import pickle
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest
from scripts.simulate_app_fixture import DELIVERY, OTHER_DELIVERY, SECRET, payload, raw, signature
from scripts.simulate_pilot_capture import Cancellation, authentication_fixture, request, simulate

from helm_valuetrace.github_pr import pilot_capture
from helm_valuetrace.github_pr.issuer_models import IssuerIdentity
from helm_valuetrace.github_pr.pilot_auth import PilotError, PilotReadIssuer, PilotScope
from helm_valuetrace.github_pr.pilot_capture import (
    CaptureLimits,
    PilotCaptureASGI,
    SQLiteCaptureLedger,
)
from helm_valuetrace.github_pr.pilot_reconciliation import correlate_deliveries
from helm_valuetrace.github_pr.rest_models import HTTPResponse
from helm_valuetrace.github_pr.secrets import Secret

CANARY = "PRIVATE_EXCEPTION_OR_PAYLOAD_CANARY_761ec"


@pytest.fixture
def auth():
    scope, issuer, http, key = authentication_fixture()
    yield SimpleNamespace(scope=scope, issuer=issuer, http=http)
    key.close()


@pytest.fixture
def rig(tmp_path):
    parent = tmp_path / "private"
    parent.mkdir(mode=0o700)
    scope = PilotScope(4, "valuetrace-pilot", 3, 1, 2)
    path = parent / "capture.db"
    ledger = SQLiteCaptureLedger.provision(path, scope=scope)
    return SimpleNamespace(
        path=path,
        scope=scope,
        ledger=ledger,
        app=PilotCaptureASGI(ledger=ledger, secret=Secret(SECRET), enabled=True),
        body=raw(payload(now=int(time.time()))),
    )


def capture(rig, **kwargs):
    return asyncio.run(request(rig.app, rig.body, **kwargs))


def reject(operation, code):
    with pytest.raises(PilotError) as caught:
        operation()
    assert caught.value.code == code
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert CANARY not in str(caught.value)


def sql(rig, statement, values=()):
    with sqlite3.connect(rig.path) as db:
        return db.execute(statement, values).fetchall()


def reopen(rig):
    return SQLiteCaptureLedger(
        rig.path, scope=rig.scope, database_id=rig.ledger.database_id, limits=rig.ledger.limits
    )


def test_real_synthetic_rsa_minimum_exchange_and_separate_administration(auth):
    credentials = auth.issuer.issue()
    assert credentials.scope == auth.scope and auth.http.token_posts == 1
    requests = auth.http.calls
    posted = [r for r in requests if r.method == "POST"]
    assert len(posted) == 1
    assert json.loads(posted[0].body) == {
        "repository_ids": [1],
        "permissions": {"contents": "read", "pull_requests": "read"},
    }
    reject(lambda: credentials.authorization_token(app=True), "INVALID_CREDENTIAL")
    auth.issuer.delivery_reader().list_page(deadline=8, cancellation=Cancellation())
    assert auth.http.token_posts == 1
    credentials.close()
    reject(credentials.authorization_token, "INVALID_CREDENTIAL")


@pytest.mark.parametrize(
    "permissions",
    [
        {"contents": "read", "pull_requests": "write"},
        {"contents": "write", "pull_requests": "read"},
        {"contents": "read", "pull_requests": "read", "actions": "read"},
        {"contents": "read", "pull_requests": "read", "issues": "read"},
        {"contents": "read", "pull_requests": "read", "checks": "write"},
        {"contents": "read", "pull_requests": "read", "metadata": "write"},
        {"contents": "read"},
        {},
        [],
    ],
)
def test_token_response_excessive_or_missing_permissions_rejected(auth, permissions):
    auth.http.token_permissions = permissions
    reject(auth.issuer.issue, "INVALID_PERMISSION")
    assert auth.http.token_posts == 1


@pytest.mark.parametrize(
    "permissions",
    [
        {"contents": "read", "pull_requests": "write"},
        {"contents": "read", "pull_requests": "read", "actions": "read"},
        {"contents": "read", "pull_requests": "read", "administration": "read"},
    ],
)
def test_app_installation_excessive_permissions_rejected_before_exchange(auth, permissions):
    auth.http.installation["permissions"] = permissions
    reject(auth.issuer.issue, "INVALID_PERMISSION")
    assert auth.http.token_posts == 0


@pytest.mark.parametrize("token", ["x", "opaque-no-github-prefix", "a" * 1024])
def test_token_opacity_not_fixed_prefix_or_length(auth, token):
    auth.http.token = token
    credentials = auth.issuer.issue()
    assert credentials.authorization_token() == token
    credentials.close()


@pytest.mark.parametrize("token", ["", "bad\nheader", "a" * 16385, None])
def test_invalid_header_safe_token_values_rejected(auth, token):
    auth.http.token = token
    with pytest.raises(PilotError):
        auth.issuer.issue()


@pytest.mark.parametrize(
    "field,value",
    [
        ("id", 99),
        ("id", True),
        ("app_id", 99),
        ("suspended_at", "suspended"),
        ("repository_selection", "all"),
        ("account", {"id": 99}),
    ],
)
def test_installation_identity_and_selection_cannot_be_event_selected(auth, field, value):
    auth.http.installation[field] = value
    reject(auth.issuer.issue, "INVALID_IDENTITY")
    assert auth.http.token_posts == 0


@pytest.mark.parametrize("field,value", [("id", 99), ("owner", {"id": 99}), ("private", True)])
def test_wrong_token_repository_scope_rejected(auth, field, value):
    auth.http.repository[field] = value
    reject(auth.issuer.issue, "INVALID_IDENTITY")


@pytest.mark.parametrize(
    "field,value",
    [("repositories", []), ("repositories", [{"id": 99}]), ("expires_at", "1970-01-01T00:00:00Z")],
)
def test_invalid_mocked_exchange_response_rejected(auth, field, value):
    real = auth.http.send

    def send(message):
        response = real(message)
        if message.method == "POST":
            data = json.loads(response.body)
            data[field] = value
            return HTTPResponse(201, body=json.dumps(data).encode())
        return response

    auth.http.send = send
    with pytest.raises(PilotError):
        auth.issuer.issue()


def test_disabled_issuer_never_obtains_key_or_contacts_transport(auth):
    issuer = PilotReadIssuer(scope=auth.scope, identity=IssuerIdentity("pilot", 4, "key"))
    reject(issuer.issue, "PILOT_DISABLED")
    assert not auth.http.calls


def test_unrelated_signer_app_cannot_configure_issuer(auth):
    reject(
        lambda: PilotReadIssuer(scope=auth.scope, identity=IssuerIdentity("pilot", 9, "key")),
        "INVALID_PILOT_SCOPE",
    )


@pytest.mark.parametrize("phase", ["GET", "POST"])
def test_transport_diagnostics_sanitized_and_token_post_never_retried(auth, phase):
    real = auth.http.send

    def fail(message):
        if message.method == phase:
            auth.http.calls.append(message)
            raise TimeoutError(CANARY)
        return real(message)

    auth.http.send = fail
    reject(auth.issuer.issue, "GITHUB_TIMEOUT")
    assert sum(r.method == phase for r in auth.http.calls) == 1


def test_shared_api_deadline_rejects_transport_overrun(auth):
    real = auth.http.send

    def late(message):
        result = real(message)
        auth.http.clock.elapsed += 9
        return result

    auth.http.send = late
    reject(auth.issuer.issue, "GITHUB_BUDGET")
    assert len(auth.http.calls) == 1 and auth.http.token_posts == 0


@pytest.mark.parametrize("operation", [copy.copy, copy.deepcopy, pickle.dumps])
def test_credentials_are_protected_and_cannot_enter_serialized_worker_data(auth, operation):
    credentials = auth.issuer.issue()
    with pytest.raises(TypeError):
        operation(credentials)
    assert auth.http.token not in repr(credentials)
    credentials.close()


def test_capture_ack_requires_committed_evidence_and_restart(rig):
    seen = []

    def ack(message):
        if message["status"] == 202:
            seen.append(reopen(rig).records()[0])

    status, response = capture(rig, on_ack=ack)
    assert status == 202 and seen[0].guid == DELIVERY
    assert response["analysis_authorized"] is False
    assert response["publication"] == "LIVE_PUBLICATION_DISABLED"
    assert seen[0].body_sha256 == hashlib.sha256(rig.body).hexdigest()
    assert seen[0].receipts == 1 and not seen[0].publication_approved


def test_capture_disabled_by_default_never_reads_body_or_storage(rig):
    rig.app = PilotCaptureASGI()
    assert capture(rig)[0] == 503
    assert not rig.ledger.records()


@pytest.mark.parametrize("secret", [None, "not-a-capability", Secret("too-short")])
def test_enablement_requires_explicit_protected_secret(rig, secret):
    with pytest.raises(PilotError):
        PilotCaptureASGI(ledger=rig.ledger, secret=secret, enabled=True)


@pytest.mark.parametrize("signed", ["sha256=" + "0" * 64, "sha1=" + "a" * 40, "bad"])
def test_invalid_signature_never_poisons_ledger(rig, signed):
    assert capture(rig, signed=signed)[0] == 401
    assert not rig.ledger.records()


def test_hmac_binds_exact_bytes_not_parsed_json(rig):
    changed = rig.body + b" "
    assert asyncio.run(request(rig.app, changed, signed=signature(rig.body)))[0] == 401
    assert asyncio.run(request(rig.app, changed))[0] == 202
    assert capture(rig)[0] == 409
    assert rig.ledger.records()[0].body_sha256 == hashlib.sha256(changed).hexdigest()


def headers(rig):
    return [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(rig.body)).encode()),
        (b"x-hub-signature-256", signature(rig.body).encode()),
        (b"x-github-delivery", DELIVERY.encode()),
        (b"x-github-event", b"pull_request"),
    ]


@pytest.mark.parametrize(
    "name",
    [
        b"content-type",
        b"content-length",
        b"x-hub-signature-256",
        b"x-github-delivery",
        b"x-github-event",
    ],
)
def test_duplicate_case_insensitive_security_headers_rejected(rig, name):
    pairs = headers(rig)
    value = next(value for key, value in pairs if key == name)
    pairs.append((name.upper(), value))
    assert capture(rig, headers=pairs)[0] == 400
    assert not rig.ledger.records()


@pytest.mark.parametrize(
    "pair",
    [
        (b"invalid name", b"value"),
        (b"evil", b"line\r\ninjection"),
        (b"evil", b"\xff"),
        ("not-bytes", b"value"),
        (b"cookie", b"a" * 8192),
    ],
)
def test_unsafe_or_oversized_headers_rejected(rig, pair):
    assert capture(rig, headers=headers(rig) + [pair])[0] == 400
    assert not rig.ledger.records()


@pytest.mark.parametrize(
    "name,value",
    [
        (b"content-type", b"text/plain"),
        (b"content-length", b"-1"),
        (b"content-length", b"4,4"),
        (b"x-github-delivery", b"../path"),
        (b"x-github-event", b"push"),
    ],
)
def test_request_framing_delivery_and_event_validation(rig, name, value):
    pairs = [(key, value if key == name else old) for key, old in headers(rig)]
    assert capture(rig, headers=pairs)[0] == 400
    assert not rig.ledger.records()


@pytest.mark.parametrize("name", [b"transfer-encoding", b"content-encoding"])
def test_ambiguous_or_encoded_body_rejected(rig, name):
    assert capture(rig, headers=headers(rig) + [(name, b"chunked")])[0] == 400


def test_request_declared_oversize_rejected_before_receive(rig):
    pairs = [
        (k, str(256 * 1024 + 1).encode() if k == b"content-length" else v) for k, v in headers(rig)
    ]
    assert capture(rig, headers=pairs, chunks=[])[0] == 413
    assert not rig.ledger.records()


@pytest.mark.parametrize(
    "chunk",
    [
        {"type": "http.request", "body": b"x"},
        {"type": "http.request", "body": b"x" * (256 * 1024 + 1)},
        {"type": "http.disconnect"},
        {"type": "http.request", "body": "text"},
    ],
)
def test_bounded_raw_read_rejects_length_mismatch_disconnect_and_wrong_types(rig, chunk):
    assert capture(rig, chunks=[chunk])[0] == 400
    assert not rig.ledger.records()


def test_chunked_asgi_frames_preserve_exact_raw_bytes(rig):
    chunks = [
        {"type": "http.request", "body": rig.body[:10], "more_body": True},
        {"type": "http.request", "body": rig.body[10:], "more_body": False},
    ]
    assert capture(rig, chunks=chunks)[0] == 202


def test_endless_empty_frames_bounded(rig):
    assert (
        capture(rig, chunks=[{"type": "http.request", "body": b"", "more_body": True}] * 1025)[0]
        == 400
    )


def test_actual_receive_timeout_no_false_success(rig):
    async def run():
        sent = []

        async def receive():
            await asyncio.Future()

        async def send(message):
            sent.append(message)

        await rig.app(
            {"type": "http", "method": "POST", "path": "/pilot-capture", "headers": headers(rig)},
            receive,
            send,
        )
        return sent

    started = time.monotonic()
    assert asyncio.run(run())[0]["status"] == 503
    assert time.monotonic() - started < 6
    assert not rig.ledger.records()


@pytest.mark.parametrize(
    "document",
    [
        None,
        [],
        {"action": "opened"},
        dict(payload(), installation={"id": 99}),
        dict(payload(), repository={"id": 99}),
        dict(payload(), action="attacker-action"),
    ],
)
def test_malformed_or_cross_tenant_payload_rejected_without_guards(rig, document):
    assert asyncio.run(request(rig.app, raw(document)))[0] == 400
    assert not rig.ledger.records()


def test_ping_is_durable_control_evidence_without_analysis_identity(rig):
    assert asyncio.run(request(rig.app, b"{}", event="ping"))[0] == 202
    assert json.loads(rig.ledger.records()[0].projection) == {
        "event": "ping",
        "analysis_authorized": False,
    }


def test_only_allowlisted_metadata_persists_and_stale_fork_context_never_authorizes(
    rig, monkeypatch
):
    from helm_valuetrace.github_pr import app_dispatch

    monkeypatch.setattr(app_dispatch, "dispatch_once", lambda **_: pytest.fail("analysis called"))
    document = payload(now=1)
    document["pull_request"]["title"] = CANARY
    document["pull_request"]["body"] = CANARY
    document["pull_request"]["head"]["repo"] = {"id": 55, "owner": {"id": 66}, "private": False}
    document["token"] = CANARY
    document["clone_url"] = "https://evil.example/" + CANARY
    body = raw(document)
    assert asyncio.run(request(rig.app, body))[0] == 202
    evidence = rig.ledger.records()[0]
    assert (
        not evidence.analysis_authorized
        and json.loads(evidence.projection)["context"]["head_repository_id"] == 55
    )
    stored = rig.path.read_bytes()
    assert body not in stored and CANARY.encode() not in stored and SECRET.encode() not in stored
    assert signature(body).encode() not in stored and "clone_url" not in evidence.projection


def test_duplicate_and_changed_guid_alias_are_distinguishable_and_bounded(rig):
    assert capture(rig)[0] == 202
    assert capture(rig)[1]["status"] == "duplicate"
    assert capture(rig, guid=OTHER_DELIVERY)[1]["status"] == "alias"
    records = reopen(rig).records()
    assert len(records) == 2 and sorted(r.receipts for r in records) == [1, 2]
    assert len({r.body_sha256 for r in records}) == 1


def test_concurrent_identical_capture_commits_one_record(rig):
    def send(_):
        ledger = reopen(rig)
        app = PilotCaptureASGI(ledger=ledger, secret=Secret(SECRET), enabled=True)
        return asyncio.run(request(app, rig.body))[0]

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(send, range(16)))
    assert results.count(202) == 1 and results.count(200) == 15
    assert reopen(rig).records()[0].receipts == 16


@pytest.mark.parametrize("phase,records", [("before_commit", 0), ("after_commit", 1)])
def test_capture_unknown_commit_outcome_has_no_false_success(rig, monkeypatch, phase, records):
    def fault(point):
        if point == "capture:" + phase:
            raise OSError(CANARY)

    monkeypatch.setattr(rig.ledger, "_fault", fault)
    status, response = capture(rig)
    assert status == 503 and CANARY not in str(response)
    assert len(reopen(rig).records()) == records


def crash_capture(path, scope, database_id, body, phase):
    ledger = SQLiteCaptureLedger(path, scope=scope, database_id=database_id)
    ledger._fault = lambda point: os._exit(56) if point == "capture:" + phase else None
    asyncio.run(request(PilotCaptureASGI(ledger=ledger, secret=Secret(SECRET), enabled=True), body))
    os._exit(57)


@pytest.mark.parametrize("phase,records", [("before_commit", 0), ("after_commit", 1)])
def test_capture_process_crash_and_restart_preserve_commit_boundary(rig, phase, records):
    process = multiprocessing.get_context("spawn").Process(
        target=crash_capture, args=(rig.path, rig.scope, rig.ledger.database_id, rig.body, phase)
    )
    process.start()
    process.join(10)
    if process.is_alive():
        process.kill()
        process.join(5)
        pytest.fail("capture crash timed out")
    assert process.exitcode == 56
    assert len(reopen(rig).records()) == records
    assert capture(rig)[0] == (202 if records == 0 else 200)


def test_lost_http_response_does_not_lose_committed_capture(rig):
    def lost(_):
        raise OSError(CANARY)

    with pytest.raises(OSError):
        capture(rig, on_ack=lost)
    assert reopen(rig).records()[0].receipts == 1
    assert capture(rig)[0] == 200


@pytest.mark.parametrize(
    "unsafe", ["missing", "mode", "symlink", "hardlink", "parent", "corrupt", "wal", "schema"]
)
def test_unsafe_or_unavailable_storage_rejects_capture_and_restart(rig, unsafe):
    if unsafe == "missing":
        rig.path.rename(rig.path.with_suffix(".saved"))
    elif unsafe == "mode":
        rig.path.chmod(0o644)
    elif unsafe == "symlink":
        rig.path.rename(rig.path.with_suffix(".saved"))
        rig.path.symlink_to(rig.path.with_suffix(".saved"))
    elif unsafe == "hardlink":
        os.link(rig.path, rig.path.with_suffix(".link"))
    elif unsafe == "parent":
        rig.path.parent.chmod(0o755)
    elif unsafe == "corrupt":
        rig.path.write_bytes(b"not SQLite")
    elif unsafe == "wal":
        sql(rig, "PRAGMA journal_mode=WAL")
    else:
        sql(rig, "CREATE TRIGGER unexpected AFTER INSERT ON captures BEGIN SELECT 1; END")
    assert capture(rig)[0] == 503
    with pytest.raises(PilotError):
        reopen(rig)
    if unsafe == "missing":
        assert not rig.path.exists()


def test_database_busy_deadline_leaves_no_receipt(rig):
    db = sqlite3.connect(rig.path)
    db.execute("BEGIN IMMEDIATE")
    try:
        assert capture(rig)[0] == 503
    finally:
        db.close()
    assert not rig.ledger.records()


def test_wrong_database_identity_and_scope_rejected(rig):
    reject(
        lambda: SQLiteCaptureLedger(rig.path, scope=rig.scope, database_id="0" * 64),
        "CAPTURE_UNAVAILABLE",
    )
    reject(
        lambda: SQLiteCaptureLedger(
            rig.path,
            scope=replace(rig.scope, installation_id=99),
            database_id=rig.ledger.database_id,
        ),
        "CAPTURE_UNAVAILABLE",
    )


def test_reprovision_never_overwrites_existing_evidence(rig):
    capture(rig)
    reject(lambda: SQLiteCaptureLedger.provision(rig.path, scope=rig.scope), "CAPTURE_EXISTS")
    assert reopen(rig).records()[0].receipts == 1


def test_clock_rollback_fails_closed_preserving_floor(rig, monkeypatch):
    capture(rig)
    floor = sql(rig, "SELECT floor FROM metadata")[0][0]
    monkeypatch.setattr(pilot_capture, "_server_now", lambda _: floor - 1)
    assert capture(rig)[0] == 503
    reject(lambda: reopen(rig), "CLOCK_ROLLBACK")
    assert sql(rig, "SELECT floor FROM metadata")[0][0] == floor


@pytest.mark.parametrize("bound", ["records", "hits", "bytes", "expired"])
def test_capacity_and_session_expiry_never_discard_captured_evidence(rig, bound):
    parent = rig.path.parent / "limited"
    parent.mkdir(mode=0o700)
    limits = CaptureLimits(
        max_records=1, max_hits=1, max_evidence_bytes=1 if bound == "bytes" else 1024**2
    )
    ledger = SQLiteCaptureLedger.provision(parent / "limited.db", scope=rig.scope, limits=limits)
    app = PilotCaptureASGI(ledger=ledger, secret=Secret(SECRET), enabled=True)
    if bound == "bytes":
        assert asyncio.run(request(app, rig.body))[0] == 503
        assert not ledger.records()
        return
    assert asyncio.run(request(app, rig.body))[0] == 202
    if bound == "expired":
        with sqlite3.connect(parent / "limited.db") as db:
            db.execute("UPDATE metadata SET expires=1")
    assert (
        asyncio.run(
            request(app, rig.body, guid=OTHER_DELIVERY if bound == "records" else DELIVERY)
        )[0]
        == 503
    )
    assert ledger.records()[0].receipts == 1


def test_corrupt_capture_projection_rejected_on_reload(rig):
    capture(rig)
    sql(rig, "UPDATE captures SET projection='{}'")
    with pytest.raises(PilotError):
        rig.ledger.records()


def crash_provision(path, scope, phase):
    SQLiteCaptureLedger._fault = lambda self, point: os._exit(58) if point == phase else None
    SQLiteCaptureLedger.provision(path, scope=scope, database_id="a" * 64)
    os._exit(59)


@pytest.mark.parametrize(
    "phase,published",
    [
        ("provision:before_commit", False),
        ("provision:after_commit", False),
        ("provision:before_publish", False),
        ("provision:after_publish", True),
    ],
)
def test_interrupted_capture_initialization_safe(rig, phase, published):
    path = rig.path.parent / "initial.db"
    process = multiprocessing.get_context("spawn").Process(
        target=crash_provision, args=(path, rig.scope, phase)
    )
    process.start()
    process.join(10)
    if process.is_alive():
        process.kill()
        process.join(5)
        pytest.fail("initialization timed out")
    assert process.exitcode == 58 and path.exists() is published
    if not published:
        reject(
            lambda: SQLiteCaptureLedger(path, scope=rig.scope, database_id="a" * 64),
            "CAPTURE_MISSING",
        )
        SQLiteCaptureLedger.provision(path, scope=rig.scope, database_id="a" * 64)
    assert not SQLiteCaptureLedger(path, scope=rig.scope, database_id="a" * 64).records()


def test_concurrent_provisioning_has_one_winner(rig):
    path = rig.path.parent / "new.db"

    def provision(_):
        try:
            return SQLiteCaptureLedger.provision(path, scope=rig.scope).database_id
        except PilotError as error:
            assert error.code in ("CAPTURE_EXISTS", "PILOT_UNAVAILABLE")
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        identifiers = [v for v in pool.map(provision, range(16)) if v is not None]
    assert len(identifiers) == 1
    assert not SQLiteCaptureLedger(path, scope=rig.scope, database_id=identifiers[0]).records()


def test_reconciliation_distinguishes_attempts_from_local_event_and_detects_missing(rig, auth):
    capture(rig)
    result = correlate_deliveries(
        reader=auth.issuer.delivery_reader(),
        ledger=rig.ledger,
        deadline=8,
        cancellation=Cancellation(),
    )
    assert [r.attempt_id for r in result] == [10, 11, 12]
    assert [r.redelivery for r in result] == [False, True, False]
    assert [r.disposition for r in result] == ["received_event", "received_event", "missing_event"]
    assert all(not r.analysis_authorized and not r.attempt_receipt_verified for r in result)
    assert all(message.method == "GET" for message in auth.http.calls)
    assert not auth.http.token_posts


def test_api_success_without_local_evidence_still_missing(rig, auth):
    auth.http.deliveries[2]["status_code"] = 202
    result = correlate_deliveries(
        reader=auth.issuer.delivery_reader(),
        ledger=rig.ledger,
        deadline=8,
        cancellation=Cancellation(),
    )
    assert all(r.disposition == "missing_event" for r in result)
    assert not rig.ledger.records()


def test_untrusted_api_metadata_does_not_grant_authorization_or_cross_tenant_capture(rig, auth):
    auth.http.deliveries[0]["installation_id"] = 99
    result = correlate_deliveries(
        reader=auth.issuer.delivery_reader(),
        ledger=rig.ledger,
        deadline=8,
        cancellation=Cancellation(),
    )
    assert len(result) == 2 and not rig.ledger.records()


def test_reconciliation_idempotent_and_metadata_disagreement_visible(rig, auth):
    capture(rig)
    auth.http.deliveries[0]["action"] = "opened"
    reader = auth.issuer.delivery_reader()
    kwargs = {"reader": reader, "ledger": rig.ledger, "deadline": 8, "cancellation": Cancellation()}
    first = correlate_deliveries(**kwargs)
    assert first == correlate_deliveries(**kwargs)
    assert first[0].disposition == "metadata_mismatch"
    assert rig.ledger.records()[0].receipts == 1


def test_listing_outage_or_incomplete_pagination_cannot_claim_success(rig, auth):
    reader = auth.issuer.delivery_reader()
    real = auth.http.send

    def incomplete(message):
        reply = real(message)
        return HTTPResponse(
            200,
            (
                (
                    "Link",
                    '<https://api.github.com/app/hook/deliveries?per_page=100&page=2>; rel="next"',
                ),
            ),
            reply.body,
        )

    auth.http.send = incomplete
    reject(
        lambda: correlate_deliveries(
            reader=reader, ledger=rig.ledger, deadline=8, cancellation=Cancellation(), max_pages=1
        ),
        "PILOT_DEADLINE",
    )


def test_demo_exercises_required_synthetic_path():
    result = simulate()
    assert result["classification"] == "SYNTHETIC_OFFLINE"
    assert result["accepted_http"] == 202 and result["persisted_before_ack"]
    assert result["receipts_after_restart"] == 2 and result["missed_deliveries_detected"] == 1
    assert (
        result["storage_failure_http"] == 503
        and result["excessive_permission"] == "INVALID_PERMISSION"
    )
    assert (
        result["analysis_dispatch_calls"]
        == result["real_tokens_issued"]
        == result["network_calls"]
        == 0
    )
    assert result["publication"] == "LIVE_PUBLICATION_DISABLED"
