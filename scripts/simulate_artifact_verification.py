"""Offline artifact verification simulation; no comment mutations or real HTTP."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.artifact_fixtures import (
    READ_TOKEN,
    SIGNED_URL,
    build_acquisition,
    replace_archive,
    zip_payload,
)
from tests.git_fixtures import LocalGitFixture
from tests.rest_fixtures import build_client
from tests.test_github_pr import BOT

from helm_valuetrace.git_analysis import (
    GitComparisonConfig,
    GitSnapshotConfig,
    compare_git_revisions,
)
from helm_valuetrace.github_pr import PRContext, publish_report
from helm_valuetrace.github_pr.artifact import bundle_result
from helm_valuetrace.github_pr.artifact_acquisition import ArtifactAcquisitionError, ArtifactLimits


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    scenarios = {}
    with tempfile.TemporaryDirectory(prefix="valuetrace-artifact-simulation-") as private:
        repo = LocalGitFixture(Path(private) / "repository")
        secrets = ("ARTIFACT_BASE_CANARY_079b", "ARTIFACT_HEAD_CANARY_a18f")
        repo.chart(values="replicas: 1\npassword: " + secrets[0] + "\n")
        repo.write("env/same.yaml", "replicas: 1\n")
        base = repo.commit()
        repo.write("charts/app/values.yaml", "replicas: 3\npassword: " + secrets[1] + "\n")
        head = repo.commit()
        before = repo.fingerprint()
        ctx = PRContext(1, "approved-owner", "app", 7, base, head, 1, 22, 33, 1)
        result = compare_git_revisions(
            GitComparisonConfig(
                repo.root,
                GitSnapshotConfig(base, "charts/app"),
                GitSnapshotConfig(head, "charts/app"),
            )
        )

        def scenario(name, *, context=ctx, comparison=result, setup=None):
            bundle = bundle_result(comparison, context, profile="bubblewrap-v1")
            data = build_acquisition(context, bundle.artifact, bundle.markdown)
            request, credentials, acquirer, api, streaming, producers, clock, *_ = data
            if setup is not None:
                setup(data)
            started, verified, diagnostic = perf_counter(), None, None
            try:
                verified = acquirer.acquire(request, credentials)
            except ArtifactAcquisitionError as error:
                diagnostic = error.code
            publisher_status = None
            if verified is not None:
                provider = verified.approval_provider(producer_provider=producers, clock=clock.wall)
                assert provider.verified_analysis(context, 51) == producers.receipt.analysis
                client, publisher_api, *_ = build_client(context, verified.artifact)
                client.policy = replace(client.policy, writes_enabled=False)
                client.approvals, client.coordinator = provider, None
                publisher_status = publish_report(
                    verified.artifact,
                    expected_context=context,
                    bot=BOT,
                    artifact_id=51,
                    client=client,
                    enabled=True,
                    now=clock.wall(),
                ).diagnostic
                assert publisher_status == "LIVE_PUBLICATION_DISABLED" and not publisher_api.calls
            scenarios[name] = {
                "verified": verified is not None,
                "diagnostic": diagnostic,
                "publisher_boundary": publisher_status,
                "http_reads": sum(r.method == "GET" for r in api.calls),
                "download_requests": len(streaming.calls),
                "comments": len(api.comments),
                "archive_bytes": verified.archive_bytes if verified else None,
                "uncompressed_bytes": verified.uncompressed_bytes if verified else None,
                "elapsed_ms": round((perf_counter() - started) * 1000, 3),
            }
            assert not api.comments and all(s.closed for s in streaming.streams)
            exposed = (
                repr(verified) + repr(streaming.calls) + repr(api.calls) + json.dumps(scenarios)
            )
            if verified:
                exposed += verified.artifact + verified.markdown
            for secret in (*secrets, READ_TOKEN, SIGNED_URL, str(repo.root)):
                assert secret not in exposed
            credentials.close()
            return verified

        example = scenario("changed")
        scenario("fork", context=replace(ctx, head_repository_id=99))
        clean_ctx = replace(ctx, head_sha=base)
        clean = compare_git_revisions(
            GitComparisonConfig(
                repo.root,
                GitSnapshotConfig(base, "charts/app"),
                GitSnapshotConfig(base, "charts/app"),
            )
        )
        scenario("clean", context=clean_ctx, comparison=clean)
        source = compare_git_revisions(
            GitComparisonConfig(
                repo.root,
                GitSnapshotConfig(base, "charts/app"),
                GitSnapshotConfig(base, "charts/app", values=("env/same.yaml",)),
            )
        )
        scenario("source_only", context=clean_ctx, comparison=source)
        scenario("missing_producer", setup=lambda d: setattr(d[2], "producers", None))
        scenario(
            "stale_head",
            setup=lambda d: d[3].documents[d[3].root + "/pulls/7"]["head"].update(sha="a" * 40),
        )
        scenario(
            "expired_artifact",
            setup=lambda d: (
                d[3].documents[d[3].root + "/actions/artifacts/51"].update(expired=True)
            ),
        )
        scenario(
            "wrong_repository",
            setup=lambda d: (
                d[3]
                .documents[d[3].root + "/actions/artifacts/51"]["workflow_run"]
                .update(repository_id=99)
            ),
        )
        scenario(
            "wrong_attempt",
            setup=lambda d: d[3].documents[d[3].root + "/actions/runs/33"].update(run_attempt=2),
        )
        scenario(
            "missing_job",
            setup=lambda d: (
                d[3].documents[d[3].root + "/actions/runs/33/attempts/1/jobs"]["jobs"].clear()
            ),
        )
        scenario(
            "wrong_digest",
            setup=lambda d: (
                d[3]
                .documents[d[3].root + "/actions/artifacts/51"]
                .update(digest="sha256:" + "f" * 64)
            ),
        )
        scenario(
            "malicious_redirect",
            setup=lambda d: setattr(
                d[4].responses[0], "headers", (("Location", "https://evil.test/"),)
            ),
        )
        scenario(
            "interrupted",
            setup=lambda d: setattr(d[4].responses[1], "error", TimeoutError(SIGNED_URL)),
        )
        scenario(
            "byte_limit",
            setup=lambda d: setattr(
                d[2], "limits", replace(ArtifactLimits(), max_archive_bytes=1024)
            ),
        )
        scenario(
            "zip_traversal",
            setup=lambda d: replace_archive(d, zip_payload([("../analysis.json", d[9])])),
        )
        scenario(
            "zip_bomb",
            setup=lambda d: replace_archive(
                d, zip_payload([("analysis.json", "x" * (512 * 1024 + 1))])
            ),
        )
        assert all(
            value["verified"]
            for name, value in scenarios.items()
            if name in ("changed", "fork", "clean", "source_only")
        )
        assert all(
            not value["verified"]
            for name, value in scenarios.items()
            if name not in ("changed", "fork", "clean", "source_only")
        )
        assert repo.fingerprint() == before
        (args.output / "example-report.json").write_text(example.artifact)
        (args.output / "example-report.md").write_text(example.markdown)
    document = (
        json.dumps({"all_authorization_and_http_mocked": True, "scenarios": scenarios}, indent=2)
        + "\n"
    )
    (args.output / "simulation.json").write_text(document)
    print(document, end="")


if __name__ == "__main__":
    main()
