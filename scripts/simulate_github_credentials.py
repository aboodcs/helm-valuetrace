"""Actual local Git comparison + synthetic credential issuer + mocked REST publication.

Development checkout only. All approval/isolation/coordination receipts and
signatures are mocked; this is not authenticated production authorization.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.credential_fixtures import ISSUED_TOKEN, SIGNING_CANARY, build_issuer
from tests.git_fixtures import LocalGitFixture
from tests.rest_fixtures import Coordinator, reply
from tests.test_github_pr import BOT

from helm_valuetrace.git_analysis import (
    GitComparisonConfig,
    GitSnapshotConfig,
    compare_git_revisions,
)
from helm_valuetrace.github_pr import (
    RESTHTTP,
    CredentialIssuanceError,
    GitHubRESTClient,
    PRContext,
    publish_report,
)
from helm_valuetrace.github_pr.artifact import bundle_result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    outcomes = {}
    with tempfile.TemporaryDirectory(prefix="valuetrace-credential-simulation-") as private:
        repo = LocalGitFixture(Path(private) / "repository")
        canaries = ("APP_BASE_SECRET_CANARY_241", "APP_HEAD_SECRET_CANARY_283")
        repo.chart(values="replicas: 1\npassword: " + canaries[0] + "\n")
        base = repo.commit()
        repo.write("charts/app/values.yaml", "replicas: 3\npassword: " + canaries[1] + "\n")
        head = repo.commit()
        initial = repo.fingerprint()
        context = PRContext(1, "approved-owner", "app", 7, base, head, 1, 22, 33, 1)
        result = compare_git_revisions(
            GitComparisonConfig(
                repo.root,
                GitSnapshotConfig(base, "charts/app"),
                GitSnapshotConfig(head, "charts/app"),
            )
        )

        def scenario(name, *, ctx=context, setup=None, coordinator=True, retries=False):
            bundle = bundle_result(result, ctx, profile="bubblewrap-v1")
            issuer, request, api, _signers, approvals, clock = build_issuer(ctx, bundle.artifact)
            if setup is not None:
                setup(issuer, api, approvals, clock)
            statuses, diagnostic = [], None
            lease = None
            try:
                lease = issuer.issue(request)
            except CredentialIssuanceError as error:
                statuses.append("issuance_failed")
                diagnostic = error.code
            if lease is not None:
                credentials = lease.for_publisher(request, clock.wall())
                client = GitHubRESTClient(
                    http=RESTHTTP(
                        api,
                        credentials,
                        clock=clock.wall,
                        monotonic=clock.monotonic,
                        sleep=clock.sleep,
                    ),
                    policy=replace(request.publication, writes_enabled=True),
                    approvals=approvals,
                    coordinator=Coordinator(clock) if coordinator else None,
                )
                for step in range(3 if retries else 1):
                    if step == 2:
                        api.comments[1]["body"] = (
                            bundle.markdown.split("\n")[0] + "\nold safe report"
                        )
                    published = publish_report(
                        bundle.artifact,
                        expected_context=ctx,
                        bot=BOT,
                        artifact_id=51,
                        client=client,
                        enabled=True,
                        now=clock.wall(),
                    )
                    statuses.append(published.status)
                    diagnostic = published.diagnostic
                lease.close()
            outcomes[name] = {
                "outcomes": statuses,
                "diagnostic": diagnostic,
                "token_requests": sum(
                    r.method == "POST" and r.url.endswith("/access_tokens") for r in api.calls
                ),
                "comments": len(api.comments),
                "http_calls": len(api.calls),
            }
            exposed = bundle.artifact + bundle.markdown + repr(api.calls) + json.dumps(outcomes)
            for secret in (
                *canaries,
                ISSUED_TOKEN,
                SIGNING_CANARY.decode(),
                api.expected_app_jwt,
                str(repo.root),
            ):
                assert secret not in exposed
            return bundle

        example = scenario("internal_create_retry_update", retries=True)
        scenario(
            "fork_create_retry_update", ctx=replace(context, head_repository_id=99), retries=True
        )
        scenario("missing_approval", setup=lambda i, a, p, t: setattr(i, "approvals", None))
        scenario("missing_coordination", coordinator=False)
        scenario(
            "expired_grant",
            setup=lambda i, a, p, t: setattr(
                p, "receipt", replace(p.receipt, expires_at=t.now - 1)
            ),
        )
        scenario(
            "permission_escalation",
            setup=lambda i, a, p, t: a.issuance_response["permissions"].update(contents="write"),
        )
        scenario(
            "wrong_installation",
            setup=lambda i, a, p, t: a.documents["/app/installations/41"].update(id=99),
        )
        scenario(
            "stale_head",
            setup=lambda i, a, p, t: a.documents[a.root + "/pulls/7"]["head"].update(sha="d" * 40),
        )
        scenario(
            "incomplete_analysis",
            setup=lambda i, a, p, t: setattr(
                p, "receipt", replace(p.receipt, comparison_complete=False)
            ),
        )
        scenario(
            "revoked_installation",
            setup=lambda i, a, p, t: a.faults.update(
                {("GET", "/app/installations/41"): [reply({"message": ISSUED_TOKEN}, 403)]}
            ),
        )
        scenario(
            "ambiguous_mint_timeout",
            setup=lambda i, a, p, t: a.faults.update(
                {("POST", "/app/installations/41/access_tokens"): [TimeoutError(ISSUED_TOKEN)]}
            ),
        )
        assert outcomes["internal_create_retry_update"]["outcomes"] == [
            "created",
            "unchanged",
            "updated",
        ]
        assert outcomes["fork_create_retry_update"]["comments"] == 1
        assert outcomes["missing_coordination"]["diagnostic"] == "LIVE_PUBLICATION_DISABLED"
        assert outcomes["ambiguous_mint_timeout"]["token_requests"] == 1
        assert all(
            value["comments"] == 0 for name, value in outcomes.items() if "create_retry" not in name
        )
        assert repo.fingerprint() == initial
        (args.output / "example-report.json").write_text(example.artifact)
        (args.output / "example-report.md").write_text(example.markdown)
    text = json.dumps({"mock_authorization_only": True, "scenarios": outcomes}, indent=2) + "\n"
    (args.output / "simulation.json").write_text(text)
    print(text, end="")


if __name__ == "__main__":
    main()
