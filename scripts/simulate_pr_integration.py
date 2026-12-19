"""Offline simulation only; creates disposable Git commits, never HTTP requests."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.git_fixtures import LocalGitFixture

from helm_valuetrace.git_analysis import (
    GitComparisonConfig,
    GitSnapshotConfig,
    compare_git_revisions,
)
from helm_valuetrace.git_analysis.report import failure
from helm_valuetrace.github_pr import (
    BotIdentity,
    PRAnalysisConfig,
    PRContext,
    analyze_pull_request,
    publish_report,
)
from helm_valuetrace.github_pr.artifact import bundle_result
from helm_valuetrace.github_pr.offline import OfflineGitHubClient
from helm_valuetrace.snapshot_analysis import (
    AnalysisOutcome,
    AnalysisPolicy,
    SetterInputs,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--isolated", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="valuetrace-pr-simulation-") as private:
        repo = LocalGitFixture(Path(private) / "repository")
        canaries = ("SIMULATION_SECRET_BEFORE_91cc", "SIMULATION_SECRET_AFTER_234b")
        repo.chart(values="replicas: 1\npassword: " + canaries[0] + "\n")
        base = repo.commit()
        repo.write("charts/app/values.yaml", "replicas: 3\npassword: " + canaries[1] + "\n")
        head = repo.commit()
        original = repo.fingerprint()
        context = PRContext(101, "approved-owner", "app", 7, base, head, 202, 301, 401, 1)
        comparison = GitComparisonConfig(
            repo.root, GitSnapshotConfig(base, "charts/app"), GitSnapshotConfig(head, "charts/app")
        )
        config = PRAnalysisConfig(context, comparison, helm_major_version=4)
        if args.isolated:
            bundle = analyze_pull_request(config)
            (args.output / "isolated-artifact.json").write_text(bundle.artifact)
            (args.output / "isolated-report.md").write_text(bundle.markdown)
            print(
                json.dumps({"isolated_status": bundle.status, "exit_code": bundle.native_exit_code})
            )
            return bundle.native_exit_code
        # Fixture simulation is explicitly labeled and can never authorize live publishing.
        bundle = bundle_result(
            compare_git_revisions(comparison, helm_major_version=4),
            context,
            profile="offline-fixture-v1",
        )
        bot = BotIdentity(501, 601)
        client = OfflineGitHubClient(context=context, bot=bot)
        outcomes = {}

        def publish(name, value, current):
            client.register_artifact(value.artifact)
            result = publish_report(
                value.artifact,
                expected_context=current,
                bot=bot,
                artifact_id=1,
                client=client,
                enabled=True,
                now=client.now,
            )
            outcomes[name] = {
                "status": result.status,
                "diagnostic": result.diagnostic,
                "comment_id": result.comment_id,
                "comments": len(client.comments),
            }
            return result

        assert publish("first_fork_comment", bundle, context).status == "created"
        assert publish("identical_retry", bundle, context).status == "unchanged"
        repo.write("charts/app/values.yaml", "replicas: 5\npassword: " + canaries[1] + "\n")
        next_head = repo.commit()
        current = replace(context, head_sha=next_head, run_id=402)
        next_comparison = replace(comparison, head=replace(comparison.head, revision=next_head))
        next_bundle = bundle_result(
            compare_git_revisions(next_comparison, helm_major_version=4),
            current,
            profile="offline-fixture-v1",
        )
        client.context = current
        client.run = replace(client.run, context=current)
        assert publish("superseded_head", bundle, context).status == "rejected"
        assert publish("new_head_update", next_bundle, current).status == "updated"
        policy_comparison = replace(
            next_comparison,
            head=replace(next_comparison.head, setters=SetterInputs(set=("replicas=9",))),
        )
        policy_bundle = bundle_result(
            compare_git_revisions(
                policy_comparison, policy=AnalysisPolicy(deny_cli_overrides=True)
            ),
            current,
            profile="offline-fixture-v1",
        )
        assert publish("policy_failure", policy_bundle, current).status == "updated"
        failed = bundle_result(
            failure(AnalysisOutcome.RESOURCE_LIMIT, "INPUT_BYTES_LIMIT"),
            current,
            profile="offline-fixture-v1",
        )
        assert publish("analysis_failure", failed, current).diagnostic == "INCOMPLETE_ANALYSIS"
        client.write_permission = False
        assert (
            publish("missing_write_permission", next_bundle, current).diagnostic
            == "MISSING_WRITE_PERMISSION"
        )
        assert len(client.comments) == 1 and repo.fingerprint() != original
        # The only repository mutations above are explicit fixture commits.
        data = {
            "scenarios": outcomes,
            "artifact_bytes": len(bundle.artifact.encode()),
            "markdown_bytes": len(bundle.markdown.encode()),
            "publication": "offline fake only",
        }
        text = json.dumps(data, indent=2)
        for secret in canaries:
            assert secret not in text + bundle.artifact + bundle.markdown + repr(client.comments)
        (args.output / "simulation.json").write_text(text)
        (args.output / "example-artifact.json").write_text(bundle.artifact)
        (args.output / "example-report.md").write_text(bundle.markdown)
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
