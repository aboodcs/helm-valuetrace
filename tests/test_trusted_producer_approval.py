"""Independent observer signatures and existing acquisition/credential approval boundaries."""

from __future__ import annotations

import hashlib
import json
import pickle
from dataclasses import replace
from unittest.mock import patch

import pytest

from helm_valuetrace.github_pr import publish_report
from helm_valuetrace.github_pr.artifact import bundle_result
from helm_valuetrace.github_pr.artifact_acquisition import ArtifactAcquisitionError
from helm_valuetrace.github_pr.issuer import CredentialIssuanceError
from helm_valuetrace.github_pr.producer_identity import (
    CredentialScopePolicy,
    GitHubOIDCVerifier,
    SignedProvenanceVerifier,
    TrustedApprovalVerifier,
    VerifiedArtifactEvidence,
)
from tests.artifact_fixtures import build_acquisition
from tests.credential_fixtures import build_issuer
from tests.identity_fixtures import (
    ATTESTATION_CANARY,
    SyntheticTrust,
    signed_token,
)
from tests.rest_fixtures import build_client
from tests.test_github_pr import BOT
from tests.test_github_pr import fixture as fixture
from tests.test_producer_identity import rejection
from tests.test_producer_identity import synthetic_keys as synthetic_keys
from tests.test_producer_identity import trust as trust


@pytest.mark.parametrize(
    "field,value",
    [
        ("producer_token_sha256", "a" * 64),
        ("repository_owner_id", 99),
        ("artifact_id", 52),
        ("artifact_id", True),
        ("workflow_sha", "f" * 40),
        ("workflow_ref", "evil/repo/.github/workflows/evil.yml@refs/heads/main"),
        ("job_workflow_ref", "evil/repo/.github/workflows/evil.yml@" + "f" * 40),
        ("job_workflow_sha", "f" * 40),
        ("job_id", 0),
        ("job_name", "unsafe\njob"),
        ("trigger_sha", "a" * 40),
        ("report_complete", False),
        ("report_complete", 1),
        ("runner_id", "unapproved-runner"),
        ("runner_environment", "github-hosted"),
        ("isolation_profile", "offline-fixture-v1"),
        ("isolation_controls", {}),
        ("schema_version", True),
        ("archive_sha256", "not-a-digest"),
        ("report_sha256", 123),
        ("iss", "urn:attacker"),
        ("aud", "wrong-service"),
        ("exp", 1800000601),
        ("jti", {}),
    ],
)
def test_independently_signed_but_unapproved_provenance(trust, field, value):
    identity = trust.identities.verify(trust.token)
    claims = dict(trust.evidence_claims, **{field: value})
    rejection(lambda: trust.provenance.verify(trust.attestation(claims), identity))
    rejection(lambda: trust.approvals.producer_provider(None), "APPROVAL_REQUIRED")


@pytest.mark.parametrize(
    "field,value",
    [
        ("repository_id", 99),
        ("head_repository_id", 99),
        ("pull_request", 8),
        ("base_sha", "f" * 40),
        ("head_sha", "f" * 40),
        ("run_id", 34),
        ("run_attempt", 2),
        ("workflow_id", 23),
        ("event", "pull_request_target"),
    ],
)
def test_provenance_context_substitution_including_fork_and_head(trust, field, value):
    identity = trust.identities.verify(trust.token)
    claims = dict(trust.evidence_claims)
    claims["context"] = dict(claims["context"], **{field: value})
    rejection(lambda: trust.provenance.verify(trust.attestation(claims), identity))


@pytest.mark.parametrize(
    "field",
    [
        "producer_token_sha256",
        "archive_sha256",
        "report_sha256",
        "context",
        "job_id",
        "runner_id",
        "isolation_controls",
        "report_complete",
    ],
)
def test_missing_independent_evidence_fields(trust, field):
    identity = trust.identities.verify(trust.token)
    claims = dict(trust.evidence_claims)
    del claims[field]
    rejection(
        lambda: trust.provenance.verify(trust.attestation(claims), identity),
        "UNVERIFIED_PROVENANCE",
    )


@pytest.mark.parametrize(
    "control",
    [
        "network_denied",
        "credential_separation",
        "read_only_mounts",
        "ephemeral_storage",
        "aggregate_cgroups",
        "seccomp",
        "host_isolation",
        "artifact_retention",
    ],
)
def test_runner_controls_must_be_independently_approved(trust, control):
    identity = trust.identities.verify(trust.token)
    claims = dict(trust.evidence_claims)
    claims["isolation_controls"] = dict(claims["isolation_controls"], **{control: False})
    rejection(
        lambda: trust.provenance.verify(trust.attestation(claims), identity),
        "UNVERIFIED_PROVENANCE",
    )


def test_producer_key_cannot_sign_independent_observer_evidence(trust):
    identity = trust.identities.verify(trust.token)
    rejection(
        lambda: trust.provenance.verify(trust.attestation(private=trust.keys[0]), identity),
        "INVALID_SIGNATURE",
    )
    policy = replace(
        trust.provenance_policy,
        keys=replace(trust.observer_key_policy, pins=trust.oidc_key_policy.pins),
    )
    signatures = replace_signature_policy(trust, policy.keys)
    rejection(
        lambda: SignedProvenanceVerifier(
            policy=policy,
            identities=trust.identities,
            signatures=signatures,
            replay=trust.store,
            clock=trust.clock.wall,
        ),
        "INVALID_POLICY",
    )


def replace_signature_policy(trust, policy):
    from helm_valuetrace.github_pr.producer_identity import JWTSignatureVerifier

    return JWTSignatureVerifier(policy=policy, keys=trust.observer_keys, clock=trust.clock.wall)


def test_replayed_attestation_and_duplicate_approval_fail_closed(trust):
    identity, evidence, grant, provider = trust.verify()
    rejection(lambda: trust.provenance.verify(trust.attestation(), identity), "REPLAY")
    rejection(lambda: trust.approvals.verify(identity, evidence), "REPLAY")
    other = TrustedApprovalVerifier(
        identities=trust.identities,
        provenance=trust.provenance,
        contexts=trust.contexts,
        replay=trust.store,
        clock=trust.clock.wall,
    )
    rejection(lambda: other.verify(identity, evidence), "REPLAY")
    assert provider.approve_producer(trust.request).expires_at == int(trust.clock.wall()) + 120
    assert grant is not None


def test_only_self_declared_report_metadata_cannot_approve(trust):
    identity = trust.identities.verify(trust.token)
    rejection(
        lambda: trust.approvals.verify(identity, trust.evidence_claims), "UNVERIFIED_PROVENANCE"
    )
    rejection(
        lambda: trust.provenance.verify(json.dumps(trust.evidence_claims), identity),
        "INVALID_TOKEN",
    )
    rejection(
        lambda: trust.approvals.verify(identity, VerifiedArtifactEvidence()),
        "UNVERIFIED_PROVENANCE",
    )


def test_oidc_supplemental_report_fields_do_not_establish_provenance(trust):
    claims = dict(
        trust.claims,
        archive_sha256="d" * 64,
        report_sha256="e" * 64,
        report_complete=True,
        job_id="61",
    )
    identity = trust.identities.verify(signed_token(trust.keys[0], claims))
    rejection(lambda: trust.approvals.verify(identity, None), "UNVERIFIED_PROVENANCE")


@pytest.mark.parametrize(
    "field,value",
    [
        ("head_sha", "f" * 40),
        ("base_sha", "f" * 40),
        ("head_repository_id", 99),
        ("run_attempt", 2),
    ],
)
def test_current_context_is_revalidated_after_approval(trust, field, value):
    _identity, _evidence, _grant, provider = trust.verify()
    trust.contexts.context = replace(trust.contexts.context, **{field: value})
    rejection(lambda: provider.approve_producer(trust.request), "STALE_CONTEXT")


def test_missing_current_context_or_replay_provider_never_approves(trust):
    identity = trust.identities.verify(trust.token)
    evidence = trust.provenance.verify(trust.attestation(), identity)
    trust.approvals.contexts = None
    rejection(lambda: trust.approvals.verify(identity, evidence), "STALE_CONTEXT")
    trust.approvals.contexts = trust.contexts
    trust.approvals.replay = None
    rejection(lambda: trust.approvals.verify(identity, evidence), "REPLAY_UNAVAILABLE")


def test_unavailable_provider_after_approval_revokes_use(trust):
    _identity, _evidence, _grant, provider = trust.verify()
    with patch.object(trust.store, "active", side_effect=RuntimeError(ATTESTATION_CANARY)):
        rejection(lambda: provider.approve_producer(trust.request), "REPLAY_UNAVAILABLE")
    with patch.object(trust.observer_keys, "lookup", side_effect=RuntimeError(ATTESTATION_CANARY)):
        rejection(lambda: provider.approve_producer(trust.request), "KEY_UNAVAILABLE")


def test_approval_expiry_is_bounded_and_not_renewed_by_revalidation(trust):
    _identity, _evidence, _grant, provider = trust.verify()
    receipt = provider.approve_producer(trust.request)
    trust.clock.elapsed = 119
    assert provider.approve_producer(trust.request) == receipt
    trust.clock.elapsed = 120
    rejection(lambda: provider.approve_producer(trust.request))


def test_reusable_workflow_claims_require_both_exact_pinned_ref_and_sha(trust):
    revision = "d" * 40
    reference = "trusted-org/workflows/.github/workflows/producer.yml@" + revision
    policy = replace(trust.identity_policy, job_workflow_ref=reference, job_workflow_sha=revision)
    verifier = GitHubOIDCVerifier(
        policy=policy, signatures=trust.oidc_signatures, replay=trust.store, clock=trust.clock.wall
    )
    rejection(lambda: verifier.verify(trust.token), "IDENTITY_MISMATCH")
    claims = dict(trust.claims, job_workflow_ref=reference, job_workflow_sha=revision)
    assert verifier.revalidate(verifier.verify(signed_token(trust.keys[0], claims)))
    rejection(
        lambda: replace(
            policy, job_workflow_ref=reference.split("@")[0] + "@refs/heads/main"
        ).validate(),
        "INVALID_POLICY",
    )


def test_verified_evidence_and_approval_never_serialize(trust, caplog):
    identity, evidence, grant, provider = trust.verify()
    for handle in (identity, evidence, grant, provider):
        for operation in (lambda h=handle: json.dumps(h), lambda h=handle: pickle.dumps(h)):
            with pytest.raises(TypeError):
                operation()
        assert ATTESTATION_CANARY not in repr(handle)
    assert not caplog.text


@pytest.fixture
def end_to_end(fixture, tmp_path, synthetic_keys):
    _repo, config, result, _bundle = fixture
    bundle = bundle_result(result, config.context, profile="bubblewrap-v1")
    acquisition = build_acquisition(config.context, bundle.artifact, bundle.markdown)
    request, _credentials, acquirer, _api, _stream, _producers, clock, *_ = acquisition
    foundation = SyntheticTrust(
        tmp_path / "independent-trust", synthetic_keys, request=request, clock=clock
    )
    foundation.evidence_claims.update(
        archive_sha256=hashlib.sha256(acquisition[10]).hexdigest(),
        report_sha256=hashlib.sha256(acquisition[9].encode()).hexdigest(),
    )
    _identity, _evidence, grant, provider = foundation.verify()
    acquirer.producers = provider
    return foundation, grant, provider, acquisition


def test_offline_e2e_real_crypto_independent_evidence_acquisition_and_issuer_contract(end_to_end):
    foundation, grant, provider, data = end_to_end
    artifact = data[2].acquire(data[0], data[1])
    issuer, request, api, signers, _mock_approval, clock = build_issuer(
        artifact.request.publication.context, artifact.artifact, clock=data[6]
    )
    approval = foundation.approvals.credential_provider(
        grant, artifact=artifact, scope=CredentialScopePolicy(request, issuer.identity)
    )
    # The existing issuer's authorization boundary consumes this real verifier adapter.
    # Step 10B signing/HTTP/minting are deliberately not invoked, even in this test.
    issuer.approvals = approval
    receipt = issuer._approval(request, type("Budget", (), {"deadline": clock.monotonic() + 30})())
    assert receipt.comparison_complete is True
    assert receipt.analysis == provider.approve_producer(data[0]).analysis
    assert not api.calls and signers.calls == 0
    client, publishing_api, *_ = build_client(
        request.publication.context, artifact.artifact, enabled=False
    )
    client.approvals = artifact.approval_provider(producer_provider=provider, clock=clock.wall)
    outcome = publish_report(
        artifact.artifact,
        expected_context=request.publication.context,
        bot=BOT,
        artifact_id=51,
        client=client,
        enabled=True,
        now=clock.wall(),
    )
    assert outcome.diagnostic == "LIVE_PUBLICATION_DISABLED" and not publishing_api.calls
    assert not foundation.request.publication.writes_enabled
    assert not any(
        call.method in ("POST", "PATCH") and "/issues/" in call.url for call in data[3].calls
    )


@pytest.mark.parametrize("kind", ["archive", "report", "metadata", "producer"])
def test_substituted_artifact_bindings_never_reach_credential_approval(end_to_end, kind):
    foundation, grant, _provider, data = end_to_end
    artifact = data[2].acquire(data[0], data[1])
    issuer, request, api, signers, *_ = build_issuer(
        artifact.request.publication.context, artifact.artifact, clock=data[6]
    )
    if kind == "archive":
        artifact = replace(artifact, archive_sha256="f" * 64)
    elif kind == "report":
        artifact = replace(artifact, artifact=artifact.artifact + " ")
    elif kind == "metadata":
        artifact = replace(artifact, metadata=replace(artifact.metadata, job_id=62))
    else:
        artifact = replace(artifact, producer=replace(artifact.producer, attestation_id="forged"))
    rejection(
        lambda: foundation.approvals.credential_provider(
            grant, artifact=artifact, scope=CredentialScopePolicy(request, issuer.identity)
        )
    )
    assert not api.calls and signers.calls == 0


@pytest.mark.parametrize("field", ["archive_sha256", "report_sha256"])
def test_signed_digest_substitution_rejected_by_actual_acquisition(
    fixture, tmp_path, synthetic_keys, field
):
    _repo, config, result, _bundle = fixture
    bundle = bundle_result(result, config.context, profile="bubblewrap-v1")
    data = build_acquisition(config.context, bundle.artifact, bundle.markdown)
    foundation = SyntheticTrust(tmp_path / "trust", synthetic_keys, request=data[0], clock=data[6])
    foundation.evidence_claims.update(
        archive_sha256=hashlib.sha256(data[10]).hexdigest(),
        report_sha256=hashlib.sha256(data[9].encode()).hexdigest(),
    )
    foundation.evidence_claims[field] = "f" * 64
    _identity, _evidence, _grant, provider = foundation.verify()
    data[2].producers = provider
    if field == "archive_sha256":
        # Remove optional REST digest to exercise verification of actual downloaded bytes.
        data[3].documents[data[3].root + "/actions/artifacts/51"].pop("digest")
    with pytest.raises(ArtifactAcquisitionError):
        data[2].acquire(data[0], data[1])


@pytest.mark.parametrize("field", ["installation_id", "repository_ids", "permissions", "issuer"])
def test_incorrect_credential_scope_never_accesses_signer_or_transport(end_to_end, field):
    foundation, grant, _provider, data = end_to_end
    artifact = data[2].acquire(data[0], data[1])
    issuer, request, api, signers, *_ = build_issuer(
        artifact.request.publication.context, artifact.artifact, clock=data[6]
    )
    issuer.approvals = foundation.approvals.credential_provider(
        grant, artifact=artifact, scope=CredentialScopePolicy(request, issuer.identity)
    )
    if field == "issuer":
        issuer.identity = replace(issuer.identity, signing_key_id="other-key")
    else:
        values = {
            "installation_id": 42,
            "repository_ids": (99,),
            "permissions": (("contents", "write"),),
        }
        request = replace(request, **{field: values[field]})
    with pytest.raises(CredentialIssuanceError):
        issuer.issue(request)
    assert not api.calls and signers.calls == 0


def test_stale_head_blocks_acquisition_before_download(end_to_end):
    foundation, _grant, _provider, data = end_to_end
    foundation.contexts.context = replace(foundation.contexts.context, head_sha="f" * 40)
    with pytest.raises(ArtifactAcquisitionError):
        data[2].acquire(data[0], data[1])
    assert not data[4].calls


def test_fork_context_uses_base_repository_identity_and_independent_fork_evidence(
    trust, tmp_path, synthetic_keys
):
    context = replace(trust.request.publication.context, head_repository_id=999)
    request = replace(
        trust.request, publication=replace(trust.request.publication, context=context)
    )
    fork = SyntheticTrust(tmp_path / "fork", synthetic_keys, request=request)
    _identity, _evidence, _grant, provider = fork.verify()
    assert provider.approve_producer(request).analysis.context.head_repository_id == 999
    claims = dict(fork.claims, repository_id="999", jti="new-fork-token")
    rejection(
        lambda: fork.identities.verify(signed_token(synthetic_keys[0], claims)), "IDENTITY_MISMATCH"
    )


def test_trigger_commit_is_not_inferred_to_be_pr_head(trust):
    merge_commit = "f" * 40
    trust.claims["sha"] = merge_commit
    trust.token = signed_token(trust.keys[0], trust.claims)
    trust.evidence_claims.update(
        trigger_sha=merge_commit,
        producer_token_sha256=hashlib.sha256(
            trust.token._authorization_value().encode()
        ).hexdigest(),
    )
    _identity, _evidence, _grant, provider = trust.verify()
    analysis = provider.approve_producer(trust.request).analysis
    assert analysis.trigger_sha == merge_commit and analysis.context.head_sha != merge_commit


def test_provenance_replay_outage_does_not_return_verified_evidence(trust):
    identity = trust.identities.verify(trust.token)
    trust.provenance.replay = None
    rejection(lambda: trust.provenance.verify(trust.attestation(), identity), "REPLAY_UNAVAILABLE")


def test_self_declared_evidence_fields_cannot_extend_signed_schema(trust):
    identity = trust.identities.verify(trust.token)
    claims = dict(trust.evidence_claims, publisher_authorized=True)
    rejection(
        lambda: trust.provenance.verify(trust.attestation(claims), identity),
        "UNVERIFIED_PROVENANCE",
    )
