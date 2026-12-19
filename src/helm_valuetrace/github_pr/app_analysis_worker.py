"""App-specific input reader inside the existing mandatory bubblewrap boundary."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import time
import zlib
from dataclasses import asdict
from pathlib import Path

from helm_valuetrace.git_analysis import GitPreparationLimits, GitSnapshotConfig
from helm_valuetrace.git_analysis.models import GitAnalysisError, oid_valid
from helm_valuetrace.git_analysis.report import failure
from helm_valuetrace.git_analysis.runner import _side
from helm_valuetrace.git_analysis.worker import process
from helm_valuetrace.snapshot_analysis import AnalysisLimits, AnalysisOutcome
from helm_valuetrace.snapshot_analysis.report import encode_bounded
from helm_valuetrace.snapshot_analysis.runner import _NEW_PROCESS_SESSION
from helm_valuetrace.snapshot_analysis.worker import enforcement

from .app_preparation import PROFILE, AppWorkerRequest


def require(condition):
    if not condition:
        raise ValueError


def materialize(data, control, private, deadline):
    """Integrity checked before use, no paths in content; namespace-private repository."""
    require(type(data) is dict and set(data) == {"request", "content"})
    require(data["request"] == control["request"])
    request = AppWorkerRequest(**data["request"])
    request.validate()
    require(0 < request.expires_at - time.time() <= 120)
    require(type(data["content"]) is str)
    content = data["content"].encode("ascii")
    require(hashlib.sha256(content).hexdigest() == request.content_sha256)
    manifest = json.loads(content)
    require(set(manifest) == {"profile", "object_format", "binding", "objects"})
    expected = asdict(request)
    del expected["prepared_id"], expected["content_sha256"]
    manifest_request = AppWorkerRequest(
        **manifest["binding"],
        prepared_id=request.prepared_id,
        content_sha256=request.content_sha256,
    )
    manifest_request.validate()
    require(
        manifest["profile"] == PROFILE
        and manifest["object_format"] == "sha1"
        and manifest["binding"] == expected
    )
    limits, git_limits = (
        AnalysisLimits(**control["analysis"]),
        GitPreparationLimits(**control["git"]),
    )
    objects = manifest["objects"]
    require(type(objects) is list and 0 < len(objects) <= git_limits.max_objects)
    repository = Path(private) / "input"
    repository.mkdir(mode=0o700)
    (repository / "objects").mkdir()
    (repository / "HEAD").write_text("ref: refs/heads/unused\n")
    (repository / "HEAD").chmod(0o400)
    total, seen, commits = 0, set(), set()
    for item in objects:
        require(time.monotonic() < deadline)
        require(type(item) is list and len(item) == 3)
        oid, kind, encoded = item
        require(oid_valid(oid, "sha1") and oid not in seen)
        require(type(kind) is str and kind in ("blob", "tree", "commit") and type(encoded) is str)
        maximum = {
            "blob": limits.max_file_bytes,
            "tree": git_limits.max_tree_bytes,
            "commit": git_limits.max_commit_bytes,
        }[kind]
        require(len(encoded) % 2 == 0 and len(encoded) <= 2 * maximum)
        total += len(encoded) // 2
        require(total <= limits.max_total_input_bytes)
        raw = bytes.fromhex(encoded)
        require(len(raw) * 2 == len(encoded))
        framed = f"{kind} {len(raw)}\0".encode("ascii") + raw
        require(hashlib.sha1(framed, usedforsecurity=False).hexdigest() == oid)
        parent = repository / "objects" / oid[:2]
        parent.mkdir(exist_ok=True)
        with (parent / oid[2:]).open("xb") as target:
            target.write(zlib.compress(framed))
        (parent / oid[2:]).chmod(0o400)
        seen.add(oid)
        if kind == "commit":
            commits.add(oid)
    require(request.base_sha in commits and request.head_sha in commits)
    for directory in (repository / "objects").iterdir():
        directory.chmod(0o500)
    (repository / "objects").chmod(0o500)
    repository.chmod(0o500)
    return repository


def inside(control, private):
    limits = AnalysisLimits(**control["analysis"])
    flags = enforcement(limits)
    token = _NEW_PROCESS_SESSION.set(False)
    tempfile.tempdir = private
    try:
        require(control["profile"] == PROFILE)
        require(
            str(Path("/proc/self/ns/net").readlink()) != control["host_network_ns"]
            and str(Path("/proc/self/ns/mnt").readlink()) != control["host_mount_ns"]
        )
        require(set(os.environ) <= {"LANG", "LC_ALL", "PATH", "PWD"})
        require(os.environ.get("PWD") == "/sdk")
        # A trusted Python base runtime may need mount scaffolding under /home.
        # The launcher binds only its explicit runtime/SDK paths, never host home.
        flags.update(os_filesystem_sandbox=True, os_network_sandbox=True)
        maximum = 2 * limits.max_total_input_bytes + control["git"]["max_objects"] * 256 + 65536
        raw = sys.stdin.buffer.read(maximum + 1)
        require(len(raw) <= maximum)
        deadline = time.monotonic() + min(
            limits.execution_seconds, control["git"]["preparation_seconds"]
        )
        data = json.loads(raw)
        repository = materialize(data, control, private, deadline)
        request = AppWorkerRequest(**control["request"])
        require(time.time() < request.expires_at and time.monotonic() < deadline)
        analysis_request = {
            "repository": str(repository),
            "object_format": "sha1",
            "base": _side(
                GitSnapshotConfig(request.base_sha, control["chart"], tuple(control["values"])),
                control["helm_major_version"],
                "sha1",
                limits,
            ),
            "head": _side(
                GitSnapshotConfig(request.head_sha, control["chart"], tuple(control["values"])),
                control["helm_major_version"],
                "sha1",
                limits,
            ),
            "paths": [],
            "redact_patterns": [],
            "redact_paths": [],
            "policy": control["policy"],
            "experimental_subcharts": False,
        }
        git_control = {
            "analysis": control["analysis"],
            "git": control["git"],
            "binary": "/usr/bin/git",
        }
        result = process(analysis_request, git_control, private, flags)
        require(time.time() < request.expires_at)
        document = result.report.to_dict()
        document["metadata"]["enforcement"].update(
            os_filesystem_sandbox=True, os_network_sandbox=True
        )
        encoded = encode_bounded(document, limits.max_report_bytes)
        require(encoded is not None)
    except GitAnalysisError as error:
        encoded = failure(error.outcome, error.code, limits.max_report_bytes).report.to_json()
    except MemoryError:
        os._exit(75)
    except Exception:
        encoded = failure(
            AnalysisOutcome.INVALID_INPUT, "INVALID_APP_PREPARED_INPUT", limits.max_report_bytes
        ).report.to_json()
    finally:
        _NEW_PROCESS_SESSION.reset(token)
    sys.stdout.write(encoded)
