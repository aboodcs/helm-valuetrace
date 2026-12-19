"""Signed synthetic admission, actual controller crash, retry, isolated analysis.

Checkout-only offline evidence. No network, credentials, Actions identity or
publication approval. Installed-package verification copies this fixture outside
the checkout; it does not make scripts part of the runtime package.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import tempfile
import time
from dataclasses import replace
from pathlib import Path

from scripts.simulate_app_fixture import (
    DELIVERY,
    OTHER_DELIVERY,
    SECRET,
    Provider,
    Source,
    payload,
    raw,
    signature,
    synthetic_objects,
)

from helm_valuetrace.github_pr.app_dispatch import dispatch_once
from helm_valuetrace.github_pr.app_execution import AppExecutionProfile
from helm_valuetrace.github_pr.app_inbox import InboxLimits, SQLiteAppInbox, profile_digest
from helm_valuetrace.github_pr.app_ingress import AppIngressPolicy, GitHubAppIngress
from helm_valuetrace.github_pr.producer_identity.provider_contracts import ProviderPrincipal
from helm_valuetrace.github_pr.publisher import publish_report
from helm_valuetrace.github_pr.secrets import Secret


def _crash_after_admission(path, options, document):
    inbox = SQLiteAppInbox(path, **options)
    inbox._fault = lambda phase: os._exit(47) if phase == "admit:after_commit" else None
    ingress = GitHubAppIngress(
        policy=options["policy"],
        secret=Secret(SECRET),
        contexts=Provider(document),
        inbox=inbox,
        principal=ProviderPrincipal("app-analysis-controller"),
    )
    body = raw(document)
    ingress.receive_durable(
        body, signature=signature(body), event="pull_request", delivery_id=DELIVERY
    )
    os._exit(48)


class RecoverableProvider(Provider):
    fail_next = False

    def current(self, **kwargs):
        if self.fail_next:
            self.fail_next = False
            raise OSError("synthetic transient outage")
        self.observation = replace(self.observation, observed_at=int(time.time()))
        return super().current(**kwargs)


def simulate(*, helm_major=3):
    base, head, objects = synthetic_objects()
    document = payload(now=int(time.time()), base=base, head=head)
    policy = AppIngressPolicy(4, 3, 1, 2, "app-analysis-v1")
    profile = AppExecutionProfile(policy, helm_major_version=helm_major)
    options = {
        "policy": policy,
        "execution_profile_sha256": profile_digest(profile),
        "limits": InboxLimits(backoff_seconds=1),
    }
    principal = ProviderPrincipal("app-analysis-controller")
    with tempfile.TemporaryDirectory(prefix="valuetrace-app-recovery-") as temporary:
        parent = Path(temporary)
        parent.chmod(0o700)
        path = parent / "inbox.sqlite3"
        provisioned = SQLiteAppInbox.provision(path, **options)
        options["expected_database_id"] = provisioned.database_id
        process = multiprocessing.get_context("spawn").Process(
            target=_crash_after_admission,
            args=(path, options, document),
        )
        process.start()
        process.join(15)
        if process.is_alive():
            process.kill()
            process.join(5)
            raise RuntimeError("DEMO_CRASH_TIMEOUT")
        assert process.exitcode == 47, "DEMO_ADMISSION_FAILED"
        inbox = SQLiteAppInbox(path, **options)
        provider = RecoverableProvider(document)
        ingress = GitHubAppIngress(
            policy=policy,
            secret=Secret(SECRET),
            contexts=provider,
            inbox=inbox,
            principal=principal,
        )
        body = raw(document)
        duplicate = ingress.receive_durable(
            body,
            signature=signature(body),
            event="pull_request",
            delivery_id=DELIVERY,
        )
        alias = ingress.receive_durable(
            body,
            signature=signature(body),
            event="pull_request",
            delivery_id=OTHER_DELIVERY,
        )
        assert duplicate.status == alias.status == "duplicate"
        assert duplicate.work_id == alias.work_id
        pending = inbox.inspect(duplicate.work_id)
        assert pending.state == "PENDING"
        provider.fail_next = True
        args = {
            "inbox": inbox,
            "contexts": provider,
            "source": Source(pending.request.context, objects),
            "principal": principal,
            "profile": profile,
        }
        failure = dispatch_once(**args)
        assert failure.status == "pending" and failure.diagnostic == "PROVIDER_UNAVAILABLE"
        retry = inbox.inspect(duplicate.work_id)
        time.sleep(max(0, retry.available_at - time.time()) + 0.02)
        completed = dispatch_once(**args)
        assert completed.status == "completed", completed
        restarted = SQLiteAppInbox(path, **options)
        result = restarted.load_report(duplicate.work_id, profile=profile)
        view = restarted.inspect(duplicate.work_id)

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
            "classification": "SYNTHETIC_OFFLINE",
            "authenticated_webhook": True,
            "controller_crash_exit_code": process.exitcode,
            "crash_boundary": "AFTER_DURABLE_ADMISSION_COMMIT_BEFORE_RESPONSE",
            "pending_survived_restart": pending.state == "PENDING",
            "identical_redelivery": duplicate.status,
            "changed_guid_same_body": alias.status,
            "work_id": duplicate.work_id,
            "recoverable_failure": failure.diagnostic,
            "attempts": view.attempts,
            "result_state": view.state,
            "execution": result.isolation_profile,
            "analysis_completed": result.analysis_completed,
            "exact_report_bytes_verified_after_restart": result.integrity_verified,
            "json_sha256": result.json_sha256,
            "markdown_sha256": result.markdown_sha256,
            "publication": publication.diagnostic,
            "publication_approved": result.publication_approved,
            "tokens_issued": 0,
            "real_network_calls": 0,
            "github_writes": 0,
            "exactly_once_execution": False,
            "missing_offline_boundary": None,
            "authentic_github_integration": "BLOCKED",
            "pilot": "NO-GO",
            "production": "NO-GO",
        }
        return evidence, result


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
            (args.output_directory / name).chmod(0o600)
    print(encoded, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
