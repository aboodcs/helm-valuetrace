"""SIMULATED TRUST: real RSA, bounded in-memory downloads; no sockets or token issuance."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cryptography.hazmat.primitives.asymmetric import rsa
from tests.credential_fixtures import build_issuer
from tests.git_fixtures import LocalGitFixture
from tests.identity_fixtures import generate_keys
from tests.observer_provider_fixtures import ObserverFoundation, acquisition, replace_download
from tests.rest_fixtures import build_client
from tests.test_github_pr import BOT

from helm_valuetrace.git_analysis import (
    GitComparisonConfig,
    GitSnapshotConfig,
    compare_git_revisions,
)
from helm_valuetrace.github_pr import PRContext, publish_report
from helm_valuetrace.github_pr.artifact import bundle_result
from helm_valuetrace.github_pr.artifact_acquisition import ArtifactAcquisitionError
from helm_valuetrace.github_pr.artifact_acquisition.producer import build_canonical_archive
from helm_valuetrace.github_pr.producer_identity import (
    CredentialScopePolicy,
    EvidenceBatch,
    IdentityVerificationError,
)


def scenario(name, directory, keys, transfer, context):
    data = acquisition(context, transfer)
    request, read_credentials, acquirer, metadata, _stream, clock = data
    trust = ObserverFoundation(directory / name, keys, request=request, clock=clock)
    trust.evidence_claims.update(
        archive_sha256=transfer.archive_sha256,
        report_sha256=transfer.report_sha256,
        api_metadata_sha256=transfer.archive_sha256,
    )
    result = {
        "producer_approved": False,
        "artifact_verified": False,
        "credential_authorized": False,
        "publisher_boundary": None,
        "diagnostic": None,
        "credential_issuances": 0,
        "publisher_signatures": 0,
        "github_calls": 0,
        "github_comments": 0,
    }
    if name == "forged_signature":
        trust.evidence_provider.private = keys[2]
    elif name == "unknown_root":
        trust.evidence_provider.kid = "unknown-root"
    elif name in ("wrong_observer", "wrong_job", "wrong_artifact", "unfinished_producer"):
        field, value = {
            "wrong_observer": ("observer_id", "attacker"),
            "wrong_job": ("job_id", 62),
            "wrong_artifact": ("artifact_id", 52),
            "unfinished_producer": ("producer_status", "in_progress"),
        }[name]
        trust.evidence_claims[field] = value
    elif name == "wrong_attempt":
        trust.evidence_claims["context"]["run_attempt"] = 2
    elif name in ("archive_digest", "report_digest"):
        field = "archive_sha256" if name == "archive_digest" else "report_sha256"
        trust.evidence_claims[field] = "f" * 64
        if name == "archive_digest":
            trust.evidence_claims["api_metadata_sha256"] = "f" * 64
    elif name == "artifact_replacement":
        replace_download(data, transfer.archive + b"replacement")
    elif name == "duplicate_evidence":
        statement = trust.evidence_provider.statement()
        trust.evidence_provider.response = EvidenceBatch((statement, statement))
    elif name == "provider_outage":
        trust.evidence_provider.error = RuntimeError("synthetic unavailable provider")
    elif name == "provider_timeout":
        trust.evidence_provider.error = TimeoutError("synthetic provider timeout")
    try:
        identity = trust.identities.verify(trust.token)
        if name == "oidc_replay":
            trust.identities.verify(trust.token)
        grant = trust.service.approve(identity)
        result["producer_approved"] = True
        if name == "evidence_replay":
            trust.service.approve(identity)
        if name == "revoked_policy":
            trust.states.snapshot = replace(trust.states.snapshot, epoch=2, enabled=False)
        if name == "force_push":
            trust.contexts.context = replace(context, head_sha="f" * 40)
        provider = trust.approvals.producer_provider(grant)
        if name != "missing_approval":
            acquirer.producers = provider
        artifact = acquirer.acquire(request, read_credentials)
        result["artifact_verified"] = True
        issuer, credential_request, api, signers, *_ = build_issuer(
            context, artifact.artifact, clock=clock
        )
        scope = CredentialScopePolicy(credential_request, issuer.identity)
        if name == "privilege_escalation":
            scope = replace(scope, request=replace(credential_request, repository_ids=(99,)))
        issuer.approvals = trust.approvals.credential_provider(
            grant, artifact=artifact, scope=scope
        )
        budget = type("Budget", (), {"deadline": clock.monotonic() + 30})()
        issuer._approval(credential_request, budget)
        result["credential_authorized"] = True
        client, publisher_api, *_ = build_client(context, artifact.artifact, enabled=False)
        client.approvals = artifact.approval_provider(producer_provider=provider, clock=clock.wall)
        result["publisher_boundary"] = publish_report(
            artifact.artifact,
            expected_context=context,
            bot=BOT,
            artifact_id=51,
            client=client,
            enabled=True,
            now=clock.wall(),
        ).diagnostic
        assert result["publisher_boundary"] == "LIVE_PUBLICATION_DISABLED"
        assert not api.calls and not publisher_api.calls and signers.calls == 0
    except (IdentityVerificationError, ArtifactAcquisitionError) as error:
        result["diagnostic"] = error.code
    finally:
        read_credentials.close()
    assert not metadata.comments and all(call.method == "GET" for call in metadata.calls)
    result["fictional_read_requests"] = len(metadata.calls)
    result["audit_events"] = len(trust.audit.events)
    assert (name == "authorized") == (result["publisher_boundary"] is not None)
    assert name == "authorized" or result["diagnostic"] is not None
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="valuetrace-observer-simulation-") as private:
        directory = Path(private)
        repo = LocalGitFixture(directory / "repository")
        repo.chart(values="replicas: 1\n")
        base = repo.commit()
        repo.write("charts/app/values.yaml", "replicas: 3\npassword: PRIVATE_REPORT_CANARY\n")
        head = repo.commit()
        fingerprint = repo.fingerprint()
        context = PRContext(1, "approved-owner", "app", 7, base, head, 1, 22, 33, 1)
        comparison = compare_git_revisions(
            GitComparisonConfig(
                repo.root,
                GitSnapshotConfig(base, "charts/app"),
                GitSnapshotConfig(head, "charts/app"),
            )
        )
        # This profile is a synthetic policy assertion, not a demonstration of isolation.
        bundle = bundle_result(comparison, context, profile="bubblewrap-v1")
        transfer = build_canonical_archive(bundle.artifact)
        assert "PRIVATE_REPORT_CANARY" not in transfer.artifact + transfer.markdown
        keys = (
            *generate_keys(),
            *(rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2)),
        )
        names = (
            "authorized",
            "forged_signature",
            "unknown_root",
            "wrong_observer",
            "wrong_job",
            "wrong_artifact",
            "unfinished_producer",
            "wrong_attempt",
            "archive_digest",
            "report_digest",
            "artifact_replacement",
            "duplicate_evidence",
            "provider_outage",
            "provider_timeout",
            "oidc_replay",
            "evidence_replay",
            "revoked_policy",
            "force_push",
            "missing_approval",
            "privilege_escalation",
        )
        results = {name: scenario(name, directory, keys, transfer, context) for name in names}
        assert repo.fingerprint() == fingerprint
    document = {
        "scope": "OFFLINE SYNTHETIC OBSERVER TRUST ONLY",
        "real_signature_verification": "RS256 with disposable RSA keys",
        "authentic_github_fixture": False,
        "analysis_isolation_demonstrated": False,
        "deployed_key_custody_verified": False,
        "live_publication_enabled": False,
        "real_credential_issuances": 0,
        "external_network_calls": 0,
        "github_calls": 0,
        "github_comments": 0,
        "authorized_cases": 1,
        "rejected_cases": len(results) - 1,
        "scenarios": results,
    }
    (args.output / "simulation.json").write_text(json.dumps(document, indent=2) + "\n")
    print(json.dumps(document, indent=2))


if __name__ == "__main__":
    main()
