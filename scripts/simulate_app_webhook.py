"""Checkout-only synthetic App ingress/handoff simulation; no executor or network."""

from __future__ import annotations

import argparse
import json
import tempfile
from dataclasses import asdict, replace
from pathlib import Path

from scripts.simulate_app_fixture import (
    DELIVERY,
    NOW,
    OTHER_DELIVERY,
    SECRET,
    Provider,
    payload,
    raw,
    signature,
)

from helm_valuetrace.github_pr.app_ingress import AppIngressPolicy, GitHubAppIngress
from helm_valuetrace.github_pr.producer_identity.errors import IdentityVerificationError
from helm_valuetrace.github_pr.producer_identity.provider_contracts import ProviderPrincipal
from helm_valuetrace.github_pr.producer_identity.replay import SQLiteReplayStore
from helm_valuetrace.github_pr.publisher import publish_report
from helm_valuetrace.github_pr.secrets import Secret


def simulate():
    with tempfile.TemporaryDirectory(prefix="valuetrace-app-webhook-") as temporary:
        parent = Path(temporary)
        parent.chmod(0o700)
        document = payload()
        provider = Provider(document)
        service = GitHubAppIngress(
            policy=AppIngressPolicy(4, 3, 1, 2, "app-analysis-v1"),
            secret=Secret(SECRET),
            contexts=provider,
            replay=SQLiteReplayStore(parent / "replay.sqlite3"),
            principal=ProviderPrincipal("app-ingress"),
            clock=lambda: NOW,
            monotonic=lambda: 0.0,
        )
        body = raw(document)

        def receive(**changes):
            return service.receive(
                body,
                **{"signature": signature(body), "event": "pull_request", "delivery_id": DELIVERY}
                | changes,
            )

        request = receive()
        attacks = {}
        for name, changes in (
            ("forged_signature", {"signature": "sha256:" + "a" * 64}),
            ("duplicate_delivery", {}),
            ("unsigned_delivery_header_substitution", {"delivery_id": OTHER_DELIVERY}),
            ("unsupported_event", {"event": "pull_request_target"}),
        ):
            try:
                receive(**changes)
                raise AssertionError("ATTACK_ACCEPTED")
            except IdentityVerificationError as error:
                attacks[name] = error.code
        provider.observation = replace(
            provider.observation, context=replace(provider.observation.context, head_sha="c" * 40)
        )
        try:
            receive(delivery_id=OTHER_DELIVERY)
            raise AssertionError("STALE_HEAD_ACCEPTED")
        except IdentityVerificationError as error:
            attacks["force_pushed_head"] = error.code

        class ForbiddenClient:
            def authenticated_bot(self):
                raise AssertionError("CLIENT_CALLED")

        publication = publish_report(
            json.dumps(asdict(request)),
            expected_context=None,
            bot=None,
            artifact_id=0,
            client=ForbiddenClient(),
            enabled=True,
        )
        assert publication.diagnostic == "LIVE_PUBLICATION_DISABLED"
        return {
            "evidence_classification": "SYNTHETIC",
            "ingress": "AUTHENTICATED_WITH_SYNTHETIC_SECRET",
            "current_context": "MOCK_PROVIDER_VERIFIED",
            "handoff": "REQUEST_HANDOFF_ONLY",
            "producer_profile": request.producer_profile,
            "requires_api_revalidation": request.requires_api_revalidation,
            "workers_started": 0,
            "tokens_issued": 0,
            "app_report_verified": False,
            "missing_boundary": "App source preparation/execution/evidence adapter",
            "rejected_attacks": attacks,
            "publication": publication.diagnostic,
            "real_network_calls": 0,
            "real_comments": 0,
            "production": "NO-GO",
            "pilot": "NO-GO",
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = simulate()
    encoded = json.dumps(result, indent=2) + "\n"
    if args.output is not None:
        with args.output.open("x") as target:
            target.write(encoded)
    print(encoded, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
