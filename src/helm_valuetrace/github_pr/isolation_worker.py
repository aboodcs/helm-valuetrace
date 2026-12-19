"""Trusted launcher only; raw repository data is first read inside bubblewrap."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

from helm_valuetrace.snapshot_analysis import AnalysisLimits
from helm_valuetrace.snapshot_analysis.worker import enforcement


def _interpreter_links(options):
    """Symlinks met while resolving the runtime interpreter outside bound trees.

    A venv's ``bin/python`` names the base interpreter by the path it was
    created with. Managed Pythons (uv, pyenv-style aliases) reach the base
    through a symlinked directory, while only the resolved ``base_runtime`` is
    bound, so the interpreter was missing inside the sandbox. Recreating just
    those links exposes no file content beyond the existing binds.
    """
    bound = [Path(options["runtime"]), Path(options["base_runtime"]), Path("/usr")]
    bound += [Path(library) for library in ("/lib", "/lib64")]
    pending = list((Path(options["runtime"]) / "bin" / "python").parts[1:])
    current, links = Path("/"), []
    for _hop in range(64):
        if not pending:
            return links
        name = pending.pop(0)
        if name in ("", "."):
            continue
        if name == "..":
            current = current.parent
            continue
        candidate = current / name
        if not candidate.is_symlink():
            current = candidate
            continue
        target_path = candidate.readlink()
        if not any(candidate.is_relative_to(root) for root in bound):
            links.extend(["--symlink", str(target_path), str(candidate)])
        if target_path.is_absolute():
            current, pending = Path("/"), [*target_path.parts[1:], *pending]
        else:
            pending = [*target_path.parts, *pending]
    raise ValueError("RUNTIME_SYMLINK_LOOP")


def command(options):
    app_profile = options["control"].get("profile") == "app-synthetic-bubblewrap-v1"
    args = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--setenv",
        "LC_ALL",
        "C.UTF-8",
        "--setenv",
        "PATH",
        "/usr/bin:/bin",
        "--ro-bind",
        "/usr",
        "/usr",
    ]
    for library in ("/lib", "/lib64"):
        if Path(library).exists():
            args.extend(["--ro-bind", library, library])
    base = options["base_runtime"]
    if base != "/usr" and not Path(base).is_relative_to("/usr"):
        args.extend(["--ro-bind", base, base])
    args.extend(
        [
            "--ro-bind",
            options["runtime"],
            "/runtime",
            "--ro-bind",
            options["package"],
            "/sdk",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--size",
            str(options["temporary_bytes"]),
            "--tmpfs",
            "/tmp",
            *_interpreter_links(options),
            "--chdir",
            "/sdk",
        ]
    )
    if not app_profile:
        args.extend(["--ro-bind", options["repository"], "/repo"])
    module = "app_analysis_worker" if app_profile else "isolation_worker"
    bootstrap = (
        "import os,sys; sys.path.insert(0,'/sdk'); os.mkdir('/tmp/work'); "
        "from helm_valuetrace.github_pr."
        + module
        + " import inside; inside("
        + repr(options["control"])
        + ", '/tmp/work')"
    )
    return [*args, "/runtime/bin/python", "-I", "-B", "-c", bootstrap]


def main(options, _private):
    enforcement(AnalysisLimits(**options["control"]["analysis"]))
    os.execve("/usr/bin/bwrap", command(options), {"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"})


def inside(control, private):
    """Call the public Git API inside the OS boundary, with joined descendants."""
    from helm_valuetrace.git_analysis import (
        GitComparisonConfig,
        GitPreparationLimits,
        GitSnapshotConfig,
        compare_git_revisions,
    )
    from helm_valuetrace.git_analysis.report import failure
    from helm_valuetrace.snapshot_analysis import AnalysisOutcome, AnalysisPolicy, SetterInputs
    from helm_valuetrace.snapshot_analysis.runner import _NEW_PROCESS_SESSION

    limits = AnalysisLimits(**control["analysis"])
    tempfile.tempdir = private
    token = _NEW_PROCESS_SESSION.set(False)
    try:
        raw = sys.stdin.buffer.read(limits.max_total_input_bytes + 65537)
        if len(raw) > limits.max_total_input_bytes + 65536:
            result = failure(AnalysisOutcome.RESOURCE_LIMIT, "PR_REQUEST_BYTES_LIMIT")
        else:
            data = json.loads(raw)
            if data["control"] != control or data["repository"] != "/repo":
                raise ValueError
            sides = []
            for name in ("base", "head"):
                side = data[name]
                sides.append(
                    GitSnapshotConfig(
                        side["revision"],
                        side["chart"],
                        tuple(side["values"]),
                        SetterInputs(**{k: tuple(v) for k, v in side["setters"].items()}),
                        side["helm_major_version"],
                        side["reference_values"],
                    )
                )
            result = compare_git_revisions(
                GitComparisonConfig(Path("/repo"), *sides),
                paths=tuple(data["paths"]),
                redact_patterns=tuple(data["redact_patterns"]),
                redact_paths=tuple(data["redact_paths"]),
                policy=AnalysisPolicy(**data["policy"]),
                limits=limits,
                git_limits=GitPreparationLimits(**control["git"]),
            )
    except Exception:
        result = failure(AnalysisOutcome.INTERNAL_ERROR, "PR_ANALYSIS_FAILED")
    finally:
        _NEW_PROCESS_SESSION.reset(token)
    sys.stdout.write(result.report.to_json())
