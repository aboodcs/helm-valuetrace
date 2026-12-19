"""Bounded Git preparation and analysis worker, joined descendants, parent-owned scratch."""

from __future__ import annotations

import errno
import json
import os
import socket
import sys
import tempfile
import time
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

from helm_valuetrace.exceptions import ValueTraceError
from helm_valuetrace.snapshot_analysis import (
    AnalysisLimits,
    AnalysisOutcome,
    AnalysisPolicy,
    analyze_snapshots,
)
from helm_valuetrace.snapshot_analysis.runner import _NEW_PROCESS_SESSION
from helm_valuetrace.snapshot_analysis.worker import RESOURCE_EXIT, _deny_network, enforcement

from .models import GitAnalysisError, GitBudget, GitPreparationLimits, limit
from .plumbing import ObjectReader, commit_tree
from .prepare import SnapshotPreparer
from .report import attach_git, failure
from .repository import LocalRepository


def resolve_revisions(repository, reader, configs):
    commits, trees = [], []
    for config in configs:
        commit = repository.resolve(config["revision"])
        try:
            kind, _size = reader.info(commit)
        except GitAnalysisError as error:
            if error.code == "MISSING_GIT_OBJECT":
                raise GitAnalysisError("MISSING_GIT_REVISION") from None
            raise
        if kind != "commit":
            raise GitAnalysisError("GIT_REVISION_NOT_COMMIT")
        trees.append(commit_tree(reader, commit))
        commits.append(commit)
    return commits, trees


def process(request, control, private_root, flags):
    limits = AnalysisLimits(**control["analysis"])
    preparation = GitPreparationLimits(**control["git"])
    budget = GitBudget(limits, preparation)
    budget.temporary()
    started = time.monotonic()
    deadline = started + limits.execution_seconds
    preparation_deadline = min(deadline, started + preparation.preparation_seconds)
    budget.deadline = preparation_deadline
    metadata = None
    with ExitStack() as stack:
        # Register cleanup before initialization, including partial-open failures.
        repository = LocalRepository.__new__(LocalRepository)
        repository.descriptors = []
        stack.callback(repository.close)
        repository.__init__(
            request["repository"], Path(private_root), budget, request["object_format"]
        )
        reader = ObjectReader(repository, control["binary"], budget, preparation_deadline)
        stack.callback(reader.close)
        commits, trees = resolve_revisions(repository, reader, [request["base"], request["head"]])
        snapshots = []
        for side, tree in zip(("base", "head"), trees, strict=True):
            snapshots.append(
                SnapshotPreparer(reader, tree, Path(private_root) / side).prepare(
                    request[side], request["experimental_subcharts"]
                )
            )
        repository.verify()
        reader.close()  # Git is finished before starting the analyzer.
        # ExitStack callback remains harmless through idempotent close.
        metadata = {
            "base_commit": commits[0],
            "head_commit": commits[1],
            "object_format": request["object_format"],
            "objects_inspected": budget.objects,
            "tree_entries": budget.entries,
            "selected_files": budget.files,
            "extracted_bytes": budget.bytes,
            "temporary_payload_bound_bytes": budget.temporary_payload_bound,
            "git_process_memory_limited": flags["memory"],
        }
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        limit("GIT_TOTAL_TIME_LIMIT")
    token = _NEW_PROCESS_SESSION.set(False)
    try:
        result = analyze_snapshots(
            *snapshots,
            paths=tuple(request["paths"]),
            redact_patterns=tuple(request["redact_patterns"]),
            redact_paths=tuple(request["redact_paths"]),
            redact_literals=(
                request["repository"],
                os.path.realpath(request["repository"]),
                private_root,
            ),
            policy=AnalysisPolicy(**request["policy"]),
            limits=replace(limits, execution_seconds=remaining),
            experimental_subcharts=request["experimental_subcharts"],
        )
    finally:
        _NEW_PROCESS_SESSION.reset(token)
    return attach_git(result.report, metadata, limits.max_report_bytes)


def main(control, private_root):
    maximum = 2048
    try:
        limits = AnalysisLimits(**control["analysis"])
        limits.validate()
        preparation = GitPreparationLimits(**control["git"])
        preparation.validate()
        maximum = limits.max_report_bytes
        flags = enforcement(limits)
        if not flags["memory"]:
            raise GitAnalysisError(
                "GIT_MEMORY_ENFORCEMENT_UNAVAILABLE", AnalysisOutcome.INTERNAL_ERROR
            )
        tempfile.tempdir = private_root
        socket.socket = socket.getaddrinfo = socket.create_connection = _deny_network
        request = json.load(sys.stdin)
        if request["control"] != control:
            raise GitAnalysisError("INVALID_GIT_CONFIGURATION")
        result = process(request, control, private_root, flags)
    except MemoryError:
        os._exit(RESOURCE_EXIT)
    except GitAnalysisError as error:
        result = failure(error.outcome, error.code, maximum)
    except OSError as error:
        resource_failure = error.errno in (
            errno.ENOMEM,
            errno.EMFILE,
            errno.ENFILE,
            errno.ENOSPC,
            errno.EFBIG,
        )
        result = failure(
            AnalysisOutcome.RESOURCE_LIMIT if resource_failure else AnalysisOutcome.INVALID_INPUT,
            "GIT_OS_RESOURCE_LIMIT" if resource_failure else "INVALID_LOCAL_GIT_REPOSITORY",
            maximum,
        )
    except ValueTraceError:
        result = failure(AnalysisOutcome.INVALID_INPUT, "INVALID_GIT_INPUT", maximum)
    except Exception:
        result = failure(AnalysisOutcome.INTERNAL_ERROR, "GIT_ANALYSIS_FAILED", maximum)
    sys.stdout.write(result.report.to_json())
    sys.stdout.flush()
