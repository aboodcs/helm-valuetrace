"""Shared synthetic App demo data; no tests, transport or real signing material."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timezone

from helm_valuetrace.github_pr.app_ingress import READ_PERMISSIONS, AppPRObservation, RequestedPR
from helm_valuetrace.github_pr.app_preparation import SyntheticGitSource

SECRET = "SYNTHETIC_WEBHOOK_SECRET_28cab35bf9919b7d"
DELIVERY = "11111111-2222-4333-8444-555555555555"
OTHER_DELIVERY = "11111111-2222-4333-8444-666666666666"
NOW = 1_800_000_000


def payload(*, now=NOW, base="a" * 40, head="b" * 40):
    repo = {"id": 1, "owner": {"id": 2}, "private": False}
    return {
        "action": "synchronize",
        "number": 7,
        "installation": {"id": 3},
        "repository": repo,
        "pull_request": {
            "id": 77,
            "number": 7,
            "state": "open",
            "updated_at": datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "base": {"sha": base, "repo": repo},
            "head": {"sha": head, "repo": repo},
        },
    }


def raw(document):
    return json.dumps(document).encode("utf-8")


def signature(body):
    return "sha256=" + hmac.new(SECRET.encode("ascii"), body, hashlib.sha256).hexdigest()


class Provider:
    def __init__(self, document):
        pr = document["pull_request"]
        now = int(datetime.fromisoformat(pr["updated_at"].replace("Z", "+00:00")).timestamp())
        self.observation = AppPRObservation(
            4,
            3,
            1,
            2,
            RequestedPR(
                pr["number"],
                pr["id"],
                pr["base"]["sha"],
                pr["head"]["sha"],
                1,
                2,
                False,
                False,
                now,
            ),
            now,
            True,
            False,
            True,
            READ_PERMISSIONS,
        )
        self.calls = []

    def current(self, **kwargs):
        self.calls.append(kwargs)
        return self.observation


def synthetic_objects(*, base_values=b"replicaCount: 1\n", head_values=b"replicaCount: 2\n"):
    """Build raw Git objects in memory, without Git commands, hooks or scripts."""
    objects = {}

    def add(kind, data):
        oid = hashlib.sha1(
            f"{kind} {len(data)}\0".encode("ascii") + data, usedforsecurity=False
        ).hexdigest()
        objects[oid] = (oid, kind, data)
        return oid

    def commit(values):
        chart = add("blob", b"apiVersion: v2\nname: synthetic\nversion: 0.1.0\n")
        values = add("blob", values)
        tree = add(
            "tree",
            b"100644 Chart.yaml\0"
            + bytes.fromhex(chart)
            + b"100644 values.yaml\0"
            + bytes.fromhex(values),
        )
        root = add("tree", b"40000 chart\0" + bytes.fromhex(tree))
        return add(
            "commit",
            (
                f"tree {root}\n" + "author Offline <offline@example.invalid> 1 +0000\n"
                "committer Offline <offline@example.invalid> 1 +0000\n\nsynthetic\n"
            ).encode("ascii"),
        )

    base, head = commit(base_values), commit(head_values)
    return base, head, tuple(objects.values())


class Source:
    def __init__(self, context, objects):
        self.snapshot = SyntheticGitSource(4, 3, 1, 2, context, objects)
        self.calls = []

    def read(self, **kwargs):
        self.calls.append(kwargs)
        return self.snapshot
