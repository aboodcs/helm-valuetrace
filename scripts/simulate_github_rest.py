"""Offline REST simulation with synthetic credentials, HTTP replies and runner receipts."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.git_fixtures import LocalGitFixture
from tests.rest_fixtures import APP_JWT, INSTALL_TOKEN, build_client, reply
from tests.test_github_pr import BOT, TOKEN

from helm_valuetrace.git_analysis import (
    GitComparisonConfig,
    GitSnapshotConfig,
    compare_git_revisions,
)
from helm_valuetrace.git_analysis.report import failure
from helm_valuetrace.github_pr import PRContext, publish_report
from helm_valuetrace.github_pr.artifact import bundle_result
from helm_valuetrace.snapshot_analysis import AnalysisOutcome


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="valuetrace-rest-fixture-") as private:
        repo = LocalGitFixture(Path(private) / "repository")
        secrets = ("REST_BEFORE_CANARY_44", "REST_AFTER_CANARY_87")
        repo.chart(values="replicas: 1\npassword: " + secrets[0] + "\n")
        base = repo.commit()
        repo.write("charts/app/values.yaml", "replicas: 3\npassword: " + secrets[1] + "\n")
        head = repo.commit()
        context = PRContext(1, "approved-owner", "app", 7, base, head, 1, 22, 33, 1)
        comparison = GitComparisonConfig(
            repo.root, GitSnapshotConfig(base, "charts/app"), GitSnapshotConfig(head, "charts/app")
        )
        fingerprint = repo.fingerprint()
        resolved = compare_git_revisions(comparison, helm_major_version=4)
        scenarios = {}

        def run(name, ctx=context, setup=None, result=resolved, repeat=False):
            # Isolation/provenance are MOCK receipts, not claims of actual deployment verification.
            bundle = bundle_result(result, ctx, profile="bubblewrap-v1")
            client, api, provider, coord, clock = build_client(ctx, bundle.artifact)
            if setup is not None:
                setup(client, api, provider, coord, clock)
            published = publish_report(
                bundle.artifact,
                expected_context=ctx,
                bot=BOT,
                artifact_id=51,
                client=client,
                enabled=True,
                now=clock.wall(),
            )
            outcomes = [published.status]
            if repeat:
                outcomes.append(
                    publish_report(
                        bundle.artifact,
                        expected_context=ctx,
                        bot=BOT,
                        artifact_id=51,
                        client=client,
                        enabled=True,
                        now=clock.wall(),
                    ).status
                )
            scenarios[name] = {
                "outcomes": outcomes,
                "diagnostic": published.diagnostic,
                "comments": len(api.comments),
                "http_calls": len(api.calls),
                "mutations": sum(r.method != "GET" for r in api.calls),
            }
            for secret in (*secrets, INSTALL_TOKEN, APP_JWT, TOKEN, str(repo.root)):
                assert secret not in bundle.artifact + bundle.markdown + repr(api.calls) + repr(
                    published
                )
            return bundle

        example = run("internal_create_retry", repeat=True)
        run("fork_create_retry", replace(context, head_repository_id=99), repeat=True)
        run(
            "wrong_bot",
            setup=lambda c, a, p, k, t: a.documents["/users/valuetrace%5Bbot%5D"].update(id=999),
        )
        run(
            "force_push",
            setup=lambda c, a, p, k, t: a.documents[a.root + "/pulls/7"]["head"].update(
                sha="d" * 40
            ),
        )
        run(
            "stale_run",
            setup=lambda c, a, p, k, t: a.documents[a.root + "/actions/runs/33"].update(
                run_attempt=2
            ),
        )
        run(
            "cross_pr",
            setup=lambda c, a, p, k, t: setattr(
                p, "approval", replace(p.approval, context=replace(context, pull_request=8))
            ),
        )
        run(
            "expired_artifact",
            setup=lambda c, a, p, k, t: a.documents[a.root + "/actions/artifacts/51"].update(
                expired=True
            ),
        )
        run(
            "missing_permission",
            setup=lambda c, a, p, k, t: a.documents["/app/installations/41"]["permissions"].update(
                pull_requests="read"
            ),
        )
        run(
            "rate_limit",
            setup=lambda c, a, p, k, t: a.faults.update(
                {("GET", "/app"): [reply({"message": TOKEN}, 429, (("Retry-After", "60"),))]}
            ),
        )
        run(
            "ambiguous_create",
            setup=lambda c, a, p, k, t: setattr(a, "after_create", TimeoutError(TOKEN)),
            repeat=True,
        )
        run("resource_failure", result=failure(AnalysisOutcome.RESOURCE_LIMIT, "INPUT_BYTES_LIMIT"))
        run(
            "missing_isolation_control",
            setup=lambda c, a, p, k, t: setattr(p, "approval", replace(p.approval, seccomp=False)),
        )
        assert repo.fingerprint() == fingerprint
        document = {
            "simulation": "mock HTTP and trusted-service evidence only",
            "scenarios": scenarios,
            "artifact_bytes": len(example.artifact.encode()),
            "markdown_bytes": len(example.markdown.encode()),
        }
        (args.output / "results.json").write_text(json.dumps(document, indent=2))
        (args.output / "example-report.md").write_text(example.markdown)
        (args.output / "example-artifact.json").write_text(example.artifact)
        print(json.dumps(document, indent=2))


if __name__ == "__main__":
    main()
