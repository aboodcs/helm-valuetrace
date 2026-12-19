"""V2 evidence through actual crypto/approval/acquisition/issuer boundaries."""

from __future__ import annotations

import copy
import hashlib
import json
import pickle
import traceback
from dataclasses import asdict, replace

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from helm_valuetrace.github_pr import RESTHTTP, GitHubRESTClient, publish_report
from helm_valuetrace.github_pr.artifact import bundle_result
from helm_valuetrace.github_pr.artifact_acquisition import ArtifactAcquisitionError
from helm_valuetrace.github_pr.artifact_acquisition.producer import build_canonical_archive
from helm_valuetrace.github_pr.issuer import CredentialIssuanceError
from helm_valuetrace.github_pr.producer_identity import (
    EvidenceBatch,
    IdentityVerificationError,
    ObserverContract,
    ProviderPrincipal,
    SignedProvenanceVerifier,
    TrustedApprovalVerifier,
    TrustedObserverApproval,
    VerifiedArtifactEvidence,
)
from helm_valuetrace.github_pr.producer_identity.providers import OBSERVER_FIELDS
from tests.identity_fixtures import generate_keys, key_configuration, signed_token
from tests.observer_provider_fixtures import ObserverFoundation, acquisition, replace_download
from tests.signing_transport_fixtures import real_issuer_fixture
from tests.test_github_https_transport import local_certificate as local_certificate
from tests.test_github_pr import BOT
from tests.test_github_pr import fixture as fixture


@pytest.fixture(scope="session")
def observer_keys():
    return (
        *generate_keys(),
        *(rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2)),
    )


@pytest.fixture
def observed(tmp_path, observer_keys):
    return ObserverFoundation(tmp_path / "observed", observer_keys)


@pytest.fixture
def observer_chain(fixture, tmp_path, observer_keys):
    _repo, config, result, _bundle = fixture
    bundle = bundle_result(result, config.context, profile="bubblewrap-v1")
    transfer = build_canonical_archive(bundle.artifact)
    data = acquisition(config.context, transfer)
    trust = ObserverFoundation(
        tmp_path / "provider", observer_keys, request=data[0], clock=data[-1]
    )
    trust.evidence_claims.update(
        archive_sha256=transfer.archive_sha256,
        report_sha256=transfer.report_sha256,
        api_metadata_sha256=transfer.archive_sha256,
    )
    yield trust, transfer, data
    data[1].close()


def reject(operation, code=None):
    with pytest.raises(IdentityVerificationError) as caught:
        operation()
    if code:
        assert caught.value.code == code
    assert caught.value.__context__ is None and caught.value.__cause__ is None
    return caught.value


def test_correct_signed_evidence_binds_short_approval_and_audit(observed):
    identity, grant, provider = observed.approve()
    receipt = provider.approve_producer(observed.request)
    assert receipt.analysis.job_id == 61 and receipt.analysis.job_name == "isolated-analysis"
    assert receipt.expires_at == int(observed.clock.wall()) + 60
    assert len(observed.audit.events) == 1
    assert observed.audit.events[0].decision == "evidence_verified"
    assert (
        observed.evidence_provider.calls[0][0].producer_token_sha256
        == hashlib.sha256(observed.token._authorization_value().encode()).hexdigest()
    )
    assert not hasattr(identity, "sign") and not hasattr(grant, "sign")


@pytest.mark.parametrize(
    "field,value",
    [
        ("observer_id", "wrong-observer"),
        ("approval_policy_version", "policy-v1"),
        ("approval_authority", "wrong-authority"),
        ("repository_owner_id", 999),
        ("head_repository_owner_id", 999),
        ("workflow_ref", "owner/fork/.github/workflows/analysis.yml@refs/heads/main"),
        ("workflow_sha", "f" * 40),
        ("job_workflow_sha", "f" * 40),
        ("trigger_sha", "f" * 40),
        ("job_id", 62),
        ("job_name", "another-job"),
        ("artifact_id", 52),
        ("artifact_name", "another-artifact"),
        ("report_complete", False),
        ("runner_id", "unapproved-runner"),
        ("runner_environment", "github-hosted"),
        ("isolation_profile", "unavailable"),
        ("artifact_contract", "github-native-unverified"),
        ("archive_sha256", "invalid"),
        ("report_sha256", "invalid"),
        ("uploaded_content_sha256", "invalid"),
        ("api_metadata_sha256", "f" * 64),
        ("observed_at", 1799999939),
        ("observed_at", 1800000001),
        ("observed_at", True),
        ("iat", 1799999939),
        ("exp", 1800000000),
        ("exp", 1800000301),
        ("schema_version", 1),
        ("schema_version", True),
    ],
)
def test_signed_but_substituted_claims_never_create_approval(observed, field, value):
    observed.evidence_claims[field] = value
    identity = observed.identities.verify(observed.token)
    reject(lambda: observed.service.approve(identity))
    assert not observed.audit.events


@pytest.mark.parametrize(
    "field,value",
    [
        ("repository_id", 99),
        ("pull_request", 8),
        ("base_sha", "f" * 40),
        ("head_sha", "f" * 40),
        ("head_repository_id", 99),
        ("workflow_id", 23),
        ("run_id", 34),
        ("run_attempt", 2),
        ("owner", "renamed-owner"),
        ("repository", "renamed-repo"),
        ("event", "push"),
    ],
)
def test_signed_context_substitutions_fail(observed, field, value):
    observed.evidence_claims["context"][field] = value
    identity = observed.identities.verify(observed.token)
    reject(lambda: observed.service.approve(identity))


@pytest.mark.parametrize(
    "field", sorted(OBSERVER_FIELDS | {"job_id", "archive_sha256", "report_sha256"})
)
def test_partial_evidence_has_no_legacy_downgrade(observed, field):
    del observed.evidence_claims[field]
    identity = observed.identities.verify(observed.token)
    reject(lambda: observed.service.approve(identity), "UNVERIFIED_PROVENANCE")


@pytest.mark.parametrize("signer", [0, 2, 3, 4])
def test_worker_app_approval_or_unknown_key_signatures_fail(observed, signer):
    observed.evidence_provider.private = observed.keys[signer]
    identity = observed.identities.verify(observed.token)
    reject(lambda: observed.service.approve(identity), "INVALID_SIGNATURE")


def test_unknown_trust_root_fails(observed):
    observed.evidence_provider.kid = "unknown-root"
    identity = observed.identities.verify(observed.token)
    reject(lambda: observed.service.approve(identity), "UNAPPROVED_KEY")


@pytest.mark.parametrize("kind", ["same", "conflicting", "empty", "wrong-type", "oversized"])
def test_duplicate_ambiguous_or_unbounded_batches_never_authorize(observed, kind):
    statement = observed.evidence_provider.statement()
    if kind == "same":
        response = EvidenceBatch((statement, statement))
    elif kind == "conflicting":
        observed.evidence_claims["artifact_id"] += 1
        response = EvidenceBatch((statement, observed.evidence_provider.statement()))
    elif kind == "empty":
        response = EvidenceBatch(())
    elif kind == "oversized":
        from helm_valuetrace.github_pr.secrets import Secret

        response = EvidenceBatch((Secret("a" * (24 * 1024 + 1)),))
    else:
        response = {"statements": [statement]}
    observed.evidence_provider.response = response
    identity = observed.identities.verify(observed.token)
    reject(lambda: observed.service.approve(identity), "INVALID_PROVIDER_EVIDENCE")


@pytest.mark.parametrize("boundary", ["evidence", "states", "audit"])
@pytest.mark.parametrize("kind", ["outage", "timeout", "late"])
def test_provider_outages_and_timeouts_fail_closed(observed, boundary, kind, caplog):
    provider = getattr(observed, "evidence_provider" if boundary == "evidence" else boundary)
    canary = "SYNTHETIC_PROVIDER_SECRET_dc74"
    if kind == "outage":
        provider.error = RuntimeError(canary)
    elif kind == "timeout":
        provider.error = TimeoutError(canary)
    else:
        provider.before = lambda: observed.clock.sleep(4)
    identity = observed.identities.verify(observed.token)
    error = reject(
        lambda: observed.service.approve(identity),
        "PROVIDER_UNAVAILABLE" if kind == "outage" else "PROVIDER_TIMEOUT",
    )
    assert canary not in "".join(traceback.format_exception(error)) + caplog.text


@pytest.mark.parametrize("change", ["enabled", "version", "authority", "epoch", "key"])
def test_revocation_or_policy_change_invalidates_grant(observed, change):
    _identity, _grant, provider = observed.approve()
    state = observed.states.snapshot
    updates = (
        {"enabled": False}
        if change == "enabled"
        else (
            {"policy_version": "policy-v3"}
            if change == "version"
            else {"approval_authority": "other"}
            if change == "authority"
            else {"epoch": state.epoch + 1}
            if change == "epoch"
            else {"active_key_ids": ()}
        )
    )
    observed.states.snapshot = replace(state, **updates)
    reject(lambda: provider.approve_producer(observed.request), "POLICY_REVOKED")


@pytest.mark.parametrize(
    "kind",
    ["expired", "stale", "future", "duplicate-keys", "unknown-key", "bool-epoch", "rollback"],
)
def test_invalid_authorization_state_is_never_a_grant(observed, kind):
    state = observed.states.snapshot
    updates = {
        "expired": {"observed_at": 1799999930, "expires_at": 1800000000},
        "stale": {"observed_at": 1799999969, "expires_at": 1800000029},
        "future": {"observed_at": 1800000001},
        "duplicate-keys": {"active_key_ids": ("observer-synthetic",) * 2},
        "unknown-key": {"active_key_ids": ("observer-synthetic", "unknown")},
        "bool-epoch": {"epoch": True},
        "rollback": {"epoch": 0},
    }[kind]
    observed.states.snapshot = replace(state, **updates)
    identity = observed.identities.verify(observed.token)
    reject(lambda: observed.service.approve(identity))


def test_evidence_expiry_is_not_renewed_and_oidc_replay_fails(observed):
    _identity, _grant, provider = observed.approve()
    observed.clock.sleep(61)
    reject(lambda: provider.approve_producer(observed.request), "TOKEN_LIFETIME")
    reject(lambda: observed.identities.verify(observed.token), "REPLAY")


def test_attestation_replay_and_forged_evidence_handle_are_rejected(observed):
    identity, _grant, _provider = observed.approve()
    reject(lambda: observed.service.approve(identity), "REPLAY")
    reject(
        lambda: observed.provenance.verify(observed.evidence_provider.statement(), identity),
        "REPLAY",
    )
    reject(
        lambda: observed.approvals.verify(identity, VerifiedArtifactEvidence()),
        "UNVERIFIED_PROVENANCE",
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("head_sha", "f" * 40),
        ("base_sha", "f" * 40),
        ("run_attempt", 2),
        ("head_repository_id", 99),
    ],
)
def test_current_context_rejects_force_push_stale_base_rerun_fork(observed, field, value):
    observed.contexts.context = replace(observed.contexts.context, **{field: value})
    identity = observed.identities.verify(observed.token)
    reject(lambda: observed.service.approve(identity), "STALE_CONTEXT")


@pytest.mark.parametrize("role", ["observer", "approval", "app"])
def test_signing_roots_cannot_be_reused_between_roles(observed, role):
    custody = observed.custody
    if role == "observer":
        custody = replace(custody, observer_keys=custody.oidc_keys)
    elif role == "approval":
        custody = replace(custody, approval_keys=custody.observer_keys)
    else:
        custody = replace(custody, app_spki_sha256=(custody.observer_keys.pins[0].spki_sha256,))
    reject(custody.validate, "INVALID_POLICY")


@pytest.mark.parametrize(
    "principal",
    [ProviderPrincipal("analysis-worker"), ProviderPrincipal("simulated-verifier", "analysis")],
)
def test_worker_principal_cannot_obtain_provider_boundary(observed, principal):
    reject(
        lambda: TrustedObserverApproval(
            approvals=observed.approvals,
            evidence_provider=observed.evidence_provider,
            audit=observed.audit,
            principal=principal,
            clock=observed.clock.wall,
            monotonic=observed.clock.monotonic,
        ),
        "INVALID_SCOPE",
    )


def test_evidence_approval_expose_no_signing_or_admin_capability(observed, caplog):
    identity, grant, provider = observed.approve()
    for handle in (identity, grant, provider, observed.service, observed.contract):
        for operation in (json.dumps, pickle.dumps, copy.copy, copy.deepcopy, asdict):
            with pytest.raises(TypeError):
                operation(handle)
        assert not any(
            hasattr(handle, name)
            for name in ("backend", "private_bytes", "sign", "delete", "reset")
        )
    batch = EvidenceBatch((observed.evidence_provider.statement(),))
    assert "statements" not in repr(batch)
    for operation in (json.dumps, pickle.dumps, asdict):
        with pytest.raises(TypeError):
            operation(batch)
    assert observed.token._authorization_value() not in caplog.text + repr(observed.audit.events)


def test_app_token_or_self_declared_metadata_cannot_substitute_provenance(observed):
    app = signed_token(
        observed.keys[2],
        {"iss": "456", "iat": 1800000000, "exp": 1800000300},
        kid="observer-synthetic",
    )
    reject(lambda: observed.identities.verify(app))
    identity = observed.identities.verify(observed.token)
    observed.evidence_provider.response = EvidenceBatch((app,))
    reject(lambda: observed.service.approve(identity))
    observed.evidence_provider.response = dict(observed.evidence_claims)
    reject(lambda: observed.service.approve(identity), "INVALID_PROVIDER_EVIDENCE")


def test_safe_rotation_accepts_new_pinned_key_and_revokes_grant(observed):
    pin_policy, _new_provider, new_key = key_configuration(
        observed.keys[4],
        observed.observer_key_policy.issuer,
        "observer-next",
        int(observed.clock.wall()),
    )
    keys = replace(
        observed.observer_key_policy, pins=observed.observer_key_policy.pins + pin_policy.pins
    )
    custody = replace(observed.custody, observer_keys=keys)
    policy = replace(observed.observer_policy, custody=custody)
    contract = ObserverContract(
        policy=policy,
        states=observed.states,
        principal=observed.principal,
        clock=observed.clock.wall,
        monotonic=observed.clock.monotonic,
    )
    observed.observer_signatures.policy = keys
    from helm_valuetrace.github_pr.producer_identity import PinnedKeyProvider

    observed.observer_signatures.keys = PinnedKeyProvider((observed.observer_key, new_key))
    observed.provenance = SignedProvenanceVerifier(
        policy=replace(observed.provenance_policy, keys=keys),
        identities=observed.identities,
        signatures=observed.observer_signatures,
        replay=observed.store,
        clock=observed.clock.wall,
        observer_contract=contract,
    )
    observed.approvals = TrustedApprovalVerifier(
        identities=observed.identities,
        provenance=observed.provenance,
        contexts=observed.contexts,
        replay=observed.store,
        clock=observed.clock.wall,
    )
    observed.service = TrustedObserverApproval(
        approvals=observed.approvals,
        evidence_provider=observed.evidence_provider,
        audit=observed.audit,
        principal=observed.principal,
        clock=observed.clock.wall,
        monotonic=observed.clock.monotonic,
    )
    observed.states.snapshot = replace(observed.states.snapshot, active_key_ids=("observer-next",))
    observed.evidence_provider.private, observed.evidence_provider.kid = (
        observed.keys[4],
        "observer-next",
    )
    _identity, _grant, provider = observed.approve()
    assert provider.approve_producer(observed.request)
    observed.states.snapshot = replace(observed.states.snapshot, epoch=2, active_key_ids=())
    reject(lambda: provider.approve_producer(observed.request), "POLICY_REVOKED")


@pytest.mark.parametrize(
    "attack", ["archive-digest", "report-digest", "replacement", "missing-approval"]
)
def test_acquisition_rejects_digest_substitution_and_missing_provenance(observer_chain, attack):
    trust, transfer, data = observer_chain
    if attack == "archive-digest":
        trust.evidence_claims.update(archive_sha256="f" * 64, api_metadata_sha256="f" * 64)
    elif attack == "report-digest":
        trust.evidence_claims["report_sha256"] = "f" * 64
    elif attack == "replacement":
        replace_download(data, transfer.archive + b"replaced")
    if attack != "missing-approval":
        _identity, _grant, provider = trust.approve()
        data[2].producers = provider
    with pytest.raises(ArtifactAcquisitionError):
        data[2].acquire(data[0], data[1])
    assert not any(call.method != "GET" for call in data[3].calls)


def test_provenance_acquisition_real_issuer_and_disabled_publisher(
    observer_chain, local_certificate
):
    trust, _transfer, data = observer_chain
    _identity, grant, provider = trust.approve()
    data[2].producers = provider
    artifact = data[2].acquire(data[0], data[1])
    issuer, request, api, _signers, key, dialer = real_issuer_fixture(
        trust, grant, artifact, trust.keys[2], local_certificate
    )
    try:
        lease = issuer.issue(request)
        credentials = lease.for_publisher(request, trust.clock.wall())
        assert lease.expires_at <= trust.clock.wall() + 60
        client = GitHubRESTClient(
            http=RESTHTTP(issuer.transport, credentials, clock=trust.clock.wall),
            policy=request.publication,
            approvals=artifact.approval_provider(
                producer_provider=provider, clock=trust.clock.wall
            ),
        )
        before = len(api.calls)
        outcome = publish_report(
            artifact.artifact,
            expected_context=request.publication.context,
            bot=BOT,
            artifact_id=51,
            client=client,
            enabled=True,
            now=trust.clock.wall(),
        )
        assert outcome.diagnostic == "LIVE_PUBLICATION_DISABLED" and len(api.calls) == before
        assert (
            not api.comments and not request.publication.writes_enabled and api.verified_jwts == 5
        )
        lease.close()
    finally:
        key.close()
        dialer.join()


@pytest.mark.parametrize("attack", ["revocation", "permission", "head", "scope"])
def test_issuer_cannot_bypass_revocation_or_scope(observer_chain, local_certificate, attack):
    trust, _transfer, data = observer_chain
    _identity, grant, provider = trust.approve()
    data[2].producers = provider
    artifact = data[2].acquire(data[0], data[1])
    issuer, request, api, _signers, key, dialer = real_issuer_fixture(
        trust, grant, artifact, trust.keys[2], local_certificate
    )
    try:
        if attack == "revocation":
            trust.states.snapshot = replace(trust.states.snapshot, epoch=2)
        elif attack == "permission":
            api.issuance_response["permissions"]["administration"] = "write"
        elif attack == "head":
            api.documents[api.root + "/pulls/7"]["head"]["sha"] = "f" * 40
        else:
            request = replace(request, repository_ids=(99,))
        with pytest.raises(CredentialIssuanceError):
            issuer.issue(request)
        assert not api.comments
    finally:
        key.close()
        dialer.join()
