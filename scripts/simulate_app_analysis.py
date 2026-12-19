"""Synthetic webhook to isolated App analysis; local evidence, publication disabled."""

from __future__ import annotations

import argparse
import json
import tempfile
import time
from pathlib import Path

from scripts.simulate_app_fixture import (
    DELIVERY,
    SECRET,
    Provider,
    Source,
    payload,
    raw,
    signature,
    synthetic_objects,
)

from helm_valuetrace.github_pr.app_execution import (
    AppExecutionProfile,
    execute_prepared,
    verify_local_result,
)
from helm_valuetrace.github_pr.app_ingress import AppIngressPolicy, GitHubAppIngress
from helm_valuetrace.github_pr.app_preparation import AppSourcePreparer, PreparedInputStore
from helm_valuetrace.github_pr.producer_identity.provider_contracts import ProviderPrincipal
from helm_valuetrace.github_pr.producer_identity.replay import SQLiteReplayStore
from helm_valuetrace.github_pr.publisher import publish_report
from helm_valuetrace.github_pr.secrets import Secret


def simulate(*, helm_major=3):
    now = int(time.time())
    base, head, objects = synthetic_objects()
    document = payload(now=now, base=base, head=head)
    provider = Provider(document)
    policy = AppIngressPolicy(4, 3, 1, 2, "app-analysis-v1")
    principal = ProviderPrincipal("app-analysis-controller")
    with tempfile.TemporaryDirectory(prefix="valuetrace-app-offline-") as temporary:
        parent = Path(temporary)
        parent.chmod(0o700)
        ingress = GitHubAppIngress(
            policy=policy,
            secret=Secret(SECRET),
            contexts=provider,
            replay=SQLiteReplayStore(parent / "replay.sqlite3"),
            principal=principal,
        )
        body = raw(document)
        request = ingress.receive(
            body, signature=signature(body), event="pull_request", delivery_id=DELIVERY
        )
        store = PreparedInputStore()
        try:
            preparer = AppSourcePreparer(
                policy=policy,
                contexts=provider,
                source=Source(request.context, objects),
                store=store,
                principal=principal,
            )
            worker = preparer.prepare(request)
            profile = AppExecutionProfile(policy, helm_major_version=helm_major)
            result = execute_prepared(worker, store=store, profile=profile)
            verified = verify_local_result(result, worker, profile)

            class ForbiddenClient:
                def authenticated_bot(self):
                    raise AssertionError("CLIENT_CALLED")

            publication = publish_report(
                result.analysis_json,
                expected_context=None,
                bot=None,
                artifact_id=0,
                client=ForbiddenClient(),
                enabled=True,
            )
            assert publication.diagnostic == "LIVE_PUBLICATION_DISABLED"
            evidence = {
                "evidence_classification": "SYNTHETIC",
                "webhook": "SYNTHETIC_HMAC_VERIFIED",
                "context": "INDEPENDENT_MOCK_REVALIDATED",
                "source": "IMMUTABLE_SYNTHETIC_GIT_OBJECTS",
                "execution": result.isolation_profile,
                "analysis_completed": result.analysis_completed,
                "local_report_integrity_verified": verified,
                "json_sha256": result.json_sha256,
                "markdown_sha256": result.markdown_sha256,
                "prepared_content_sha256": worker.content_sha256,
                "worker_request_sha256": result.request_sha256,
                "diagnostic": result.diagnostic,
                "publication": publication.diagnostic,
                "publication_approved": result.publication_approved,
                "tokens_issued": 0,
                "real_network_calls": 0,
                "real_comments": 0,
                "missing_boundary": None
                if result.analysis_completed
                else "ISOLATED_EXECUTION_BLOCKED",
                "authentic_github_integration": "BLOCKED",
                "pilot": "NO-GO",
                "production": "NO-GO",
            }
            return evidence, result
        finally:
            store.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-directory", type=Path)
    parser.add_argument("--helm-major", choices=(3, 4), type=int, default=3)
    args = parser.parse_args()
    evidence, result = simulate(helm_major=args.helm_major)
    encoded = json.dumps(evidence, indent=2) + "\n"
    if args.output_directory is not None:
        args.output_directory.mkdir(mode=0o700)
        for name, content in (
            ("evidence.json", encoded),
            ("analysis.json", result.analysis_json),
            ("report.md", result.markdown),
        ):
            with (args.output_directory / name).open("x") as target:
                target.write(content)
    print(encoded, end="")
    return (
        0 if evidence["analysis_completed"] and evidence["local_report_integrity_verified"] else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
