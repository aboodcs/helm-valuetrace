"""SIMULATED TRUST: real local RSA verification; no GitHub auth, sockets or publisher minting."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.artifact_fixtures import build_acquisition
from tests.credential_fixtures import build_issuer
from tests.git_fixtures import LocalGitFixture
from tests.identity_fixtures import SyntheticTrust, generate_keys, signed_token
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
from helm_valuetrace.github_pr.producer_identity import (
    CredentialScopePolicy,
    IdentityVerificationError,
)


def scenario(name, directory, keys, bundle, context):
    data = build_acquisition(context, bundle.artifact, bundle.markdown)
    trust = SyntheticTrust(directory / name, keys, request=data[0], clock=data[6])
    trust.evidence_claims.update(
        archive_sha256=hashlib.sha256(data[10]).hexdigest(),
        report_sha256=hashlib.sha256(data[9].encode()).hexdigest(),
    )
    status = {
        "job_identity_verified": False,
        "independent_evidence_verified": False,
        "producer_approval": False,
        "artifact_verified": False,
        "credential_authorization": False,
        "publisher_boundary": None,
        "diagnostic": None,
        "publisher_signer_calls": 0,
        "publisher_http_calls": 0,
        "comments": 0,
    }
    if name == "wrong_signature":
        trust.token = signed_token(keys[2], trust.claims)
    elif name in ("wrong_repository", "wrong_workflow_revision", "wrong_attempt"):
        field, value = {
            "wrong_repository": ("repository_id", "99"),
            "wrong_workflow_revision": ("workflow_sha", "f" * 40),
            "wrong_attempt": ("run_attempt", "2"),
        }[name]
        trust.token = signed_token(keys[0], dict(trust.claims, **{field: value}))
    elif name == "wrong_runner":
        trust.evidence_claims["runner_id"] = "unapproved-runner"
    elif name in ("archive_substitution", "report_substitution"):
        field = "archive_sha256" if name == "archive_substitution" else "report_sha256"
        trust.evidence_claims[field] = "f" * 64
        data[3].documents[data[3].root + "/actions/artifacts/51"].pop("digest")
    try:
        identity = trust.identities.verify(trust.token)
        status["job_identity_verified"] = True
        if name == "replayed_identity":
            trust.identities.verify(trust.token)
        evidence = (
            None
            if name == "missing_evidence"
            else trust.provenance.verify(trust.attestation(), identity)
        )
        status["independent_evidence_verified"] = evidence is not None
        grant = trust.approvals.verify(identity, evidence)
        status["producer_approval"] = True
        if name == "replayed_attestation":
            trust.provenance.verify(trust.attestation(), identity)
        if name == "stale_head":
            trust.contexts.context = replace(context, head_sha="f" * 40)
        producer = trust.approvals.producer_provider(grant)
        data[2].producers = producer
        artifact = data[2].acquire(data[0], data[1])
        status["artifact_verified"] = True
        issuer, request, api, signers, *_ = build_issuer(context, artifact.artifact, clock=data[6])
        scope = CredentialScopePolicy(request, issuer.identity)
        if name == "wrong_credential_scope":
            scope = replace(scope, request=replace(request, installation_id=42))
        issuer.approvals = trust.approvals.credential_provider(
            grant, artifact=artifact, scope=scope
        )
        budget = type("Budget", (), {"deadline": data[6].monotonic() + 30})()
        issuer._approval(request, budget)
        status["credential_authorization"] = True
        # Do not call issue()/App signer/token minting. Exercise disabled publisher only.
        client, publishing_api, *_ = build_client(context, artifact.artifact, enabled=False)
        client.approvals = artifact.approval_provider(
            producer_provider=producer, clock=data[6].wall
        )
        status["publisher_boundary"] = publish_report(
            artifact.artifact,
            expected_context=context,
            bot=BOT,
            artifact_id=51,
            client=client,
            enabled=True,
            now=data[6].wall(),
        ).diagnostic
        status.update(publisher_signer_calls=signers.calls, publisher_http_calls=len(api.calls))
        assert not publishing_api.calls and not api.calls and signers.calls == 0
        assert status["publisher_boundary"] == "LIVE_PUBLICATION_DISABLED"
    except (IdentityVerificationError, ArtifactAcquisitionError) as error:
        status["diagnostic"] = error.code
    finally:
        data[1].close()
    assert not data[3].comments
    status["download_requests"] = len(data[4].calls)
    return status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="valuetrace-producer-simulation-") as private:
        directory = Path(private)
        repo = LocalGitFixture(directory / "repository")
        repo.chart(values="replicas: 1\n")
        base = repo.commit()
        repo.write("charts/app/values.yaml", "replicas: 3\n")
        head = repo.commit()
        before = repo.fingerprint()
        context = PRContext(1, "approved-owner", "app", 7, base, head, 1, 22, 33, 1)
        comparison = compare_git_revisions(
            GitComparisonConfig(
                repo.root,
                GitSnapshotConfig(base, "charts/app"),
                GitSnapshotConfig(head, "charts/app"),
            )
        )
        bundle = bundle_result(comparison, context, profile="bubblewrap-v1")
        keys = generate_keys()
        names = (
            "valid",
            "wrong_signature",
            "wrong_repository",
            "wrong_workflow_revision",
            "wrong_attempt",
            "wrong_runner",
            "missing_evidence",
            "stale_head",
            "archive_substitution",
            "report_substitution",
            "replayed_identity",
            "replayed_attestation",
            "wrong_credential_scope",
        )
        scenarios = {name: scenario(name, directory, keys, bundle, context) for name in names}
        assert scenarios["valid"]["credential_authorization"]
        assert all(
            not value["credential_authorization"]
            for name, value in scenarios.items()
            if name != "valid"
        )
        assert repo.fingerprint() == before
    result = {
        "trust": "SIMULATED TRUST ONLY; not real GitHub authentication or production approval",
        "cryptography": "Real RS256 / RSA PKCS1v15 SHA256; separate generated 2048-bit keys",
        "independent_observer": "Fictional trusted fixture; production evidence origin unverified",
        "transport": "Offline synthetic REST and streaming fixtures",
        "publisher_credentials_created": 0,
        "github_comments": 0,
        "successful_cases": 1,
        "rejected_cases": 12,
        "scenarios": scenarios,
    }
    output = json.dumps(result, indent=2) + "\n"
    (args.output / "simulation.json").write_text(output)
    print(output, end="")


if __name__ == "__main__":
    main()
