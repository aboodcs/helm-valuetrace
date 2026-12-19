"""SIMULATED TRUST: real RSA/native local TLS, fictional API; publication disabled."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.artifact_fixtures import build_acquisition
from tests.git_fixtures import LocalGitFixture
from tests.identity_fixtures import SyntheticTrust, generate_keys
from tests.rest_fixtures import timestamp
from tests.signing_transport_fixtures import certificate_fixture, real_issuer_fixture
from tests.test_github_pr import BOT

from helm_valuetrace.git_analysis import (
    GitComparisonConfig,
    GitSnapshotConfig,
    compare_git_revisions,
)
from helm_valuetrace.github_pr import RESTHTTP, GitHubRESTClient, PRContext, publish_report
from helm_valuetrace.github_pr.artifact import bundle_result
from helm_valuetrace.github_pr.issuer import CredentialIssuanceError
from helm_valuetrace.github_pr.producer_identity import IdentityVerificationError


def scenario(name, directory, keys, certificate, bundle, context):
    data = build_acquisition(context, bundle.artifact, bundle.markdown)
    trust = SyntheticTrust(directory / name, keys, request=data[0], clock=data[6])
    trust.evidence_claims.update(
        archive_sha256=hashlib.sha256(data[10]).hexdigest(),
        report_sha256=hashlib.sha256(data[9].encode()).hexdigest(),
    )
    _identity, _evidence, grant, producer = trust.verify()
    data[2].producers = producer
    artifact = data[2].acquire(data[0], data[1])
    issuer, request, api, signers, key, dialer = real_issuer_fixture(
        trust, grant, artifact, keys[2], certificate
    )
    result = {
        "producer_and_artifact_verified": True,
        "lease_issued": False,
        "publisher_boundary": None,
        "diagnostic": None,
    }
    lease = None
    if name == "wrong_app":
        api.documents["/app"]["id"] += 1
    elif name == "wrong_installation":
        api.documents["/app/installations/41"]["id"] = 42
    elif name == "escalated_permissions":
        api.issuance_response["permissions"]["contents"] = "write"
    elif name == "expired_token":
        api.issuance_response["expires_at"] = timestamp(trust.clock.wall() - 1)
    elif name == "retired_key":
        signers.retire(issuer.identity)
    elif name == "stale_head":
        api.documents[api.root + "/pulls/7"]["head"]["sha"] = "f" * 40
    elif name == "artifact_substitution":
        api.documents[api.root + "/actions/artifacts/51"]["digest"] = "sha256:" + "f" * 64
    elif name == "missing_approval":
        issuer.approvals = None
    elif name == "malicious_redirect":
        dialer.handler = lambda _r: (
            b"HTTP/1.1 302 Found\r\nLocation: https://evil.invalid/\r\nContent-Length: 0\r\n\r\n"
        )
    try:
        lease = issuer.issue(request)
        result["lease_issued"] = True
        credentials = lease.for_publisher(request, trust.clock.wall())
        client = GitHubRESTClient(
            http=RESTHTTP(issuer.transport, credentials, clock=trust.clock.wall),
            policy=request.publication,
            approvals=artifact.approval_provider(
                producer_provider=producer, clock=trust.clock.wall
            ),
        )
        before = len(api.calls)
        result["publisher_boundary"] = publish_report(
            artifact.artifact,
            expected_context=context,
            bot=BOT,
            artifact_id=51,
            client=client,
            enabled=True,
            now=trust.clock.wall(),
        ).diagnostic
        assert result["publisher_boundary"] == "LIVE_PUBLICATION_DISABLED"
        assert len(api.calls) == before and not request.publication.writes_enabled
    except (CredentialIssuanceError, IdentityVerificationError) as error:
        result["diagnostic"] = error.code
    finally:
        if lease is not None:
            lease.close()
        key.close()
        data[1].close()
        dialer.join()
    result.update(
        independently_verified_app_jwts=api.verified_jwts,
        fictional_api_requests=len(api.calls),
        native_tls_socket_pairs=len(dialer.calls),
        fictional_token_exchanges=len([r for r in api.calls if r.method == "POST"]),
        github_comments=len(api.comments),
    )
    assert not api.comments
    assert not any(r.method != "GET" and "/issues/" in r.url for r in api.calls)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="valuetrace-rsa-transport-") as temporary:
        directory = Path(temporary)
        certificate = certificate_fixture(directory / "synthetic-certificates")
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
            "wrong_app",
            "wrong_installation",
            "escalated_permissions",
            "expired_token",
            "retired_key",
            "stale_head",
            "artifact_substitution",
            "missing_approval",
            "malicious_redirect",
        )
        scenarios = {
            name: scenario(name, directory, keys, certificate, bundle, context) for name in names
        }
        assert scenarios["valid"]["lease_issued"]
        assert all(
            not result["lease_issued"] for name, result in scenarios.items() if name != "valid"
        )
        assert repo.fingerprint() == before
    result = {
        "trust": "SIMULATED TRUST ONLY; no real GitHub authentication, keys or credentials",
        "signing": "Actual RSA PKCS1v15 SHA256; independent public verification at fictional API",
        "transport": "Native certificate/hostname verified TLS over local AF_UNIX socket pairs",
        "real_credentials_created": 0,
        "external_network_calls": 0,
        "github_comments": 0,
        "successful_cases": 1,
        "rejected_cases": 9,
        "scenarios": scenarios,
    }
    rendered = json.dumps(result, indent=2) + "\n"
    (args.output / "simulation.json").write_text(rendered)
    print(rendered, end="")


if __name__ == "__main__":
    main()
