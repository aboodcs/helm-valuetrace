"""Trusted Action wiring for credential-free analysis; never publishes or performs HTTP."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from helm_valuetrace.git_analysis import (
    GitComparisonConfig,
    GitPreparationLimits,
    GitSnapshotConfig,
)
from helm_valuetrace.github_pr import PRAnalysisConfig, PRContext, analyze_pull_request
from helm_valuetrace.github_pr.artifact import decode_artifact
from helm_valuetrace.github_pr.artifact_acquisition.producer import build_canonical_archive
from helm_valuetrace.pr_reporting import MarkdownLimits
from helm_valuetrace.pr_reporting.schema import _pairs, _preflight, keys
from helm_valuetrace.snapshot_analysis import AnalysisLimits, AnalysisPolicy, SetterInputs


def _side(data):
    keys(
        data, ("revision", "chart"), ("values", "setters", "helm_major_version", "reference_values")
    )
    setters = data.get("setters", {})
    keys(setters, (), SetterInputs.__dataclass_fields__)
    if any(type(v) is not list or any(type(s) is not str for s in v) for v in setters.values()):
        raise ValueError
    values = data.get("values", [])
    if type(values) is not list or any(type(s) is not str for s in values):
        raise ValueError
    return GitSnapshotConfig(
        data["revision"],
        data["chart"],
        tuple(values),
        SetterInputs(**{k: tuple(v) for k, v in setters.items()}),
        data.get("helm_major_version"),
        data.get("reference_values"),
    )


def load_config(path, repository):
    with Path(path).open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError
    text = raw.decode("utf-8")
    _preflight(text, 65536)
    data = json.loads(text, object_pairs_hook=_pairs)
    keys(
        data,
        ("context", "base", "head"),
        (
            "helm_major_version",
            "paths",
            "redact_patterns",
            "redact_paths",
            "policy",
            "limits",
            "git_limits",
            "markdown_limits",
            "fail_on_changes",
        ),
    )
    keys(data["context"], PRContext.__dataclass_fields__)
    context = PRContext(**data["context"])
    context.validate()
    options = {}
    for name, model in (
        ("policy", AnalysisPolicy),
        ("limits", AnalysisLimits),
        ("git_limits", GitPreparationLimits),
        ("markdown_limits", MarkdownLimits),
    ):
        value = data.get(name, {})
        keys(value, (), model.__dataclass_fields__)
        if name == "policy" and "deny_sources" in value:
            if type(value["deny_sources"]) is not list:
                raise ValueError
            value["deny_sources"] = tuple(value["deny_sources"])
        options[name] = model(**value)
    for name in ("paths", "redact_patterns", "redact_paths"):
        value = data.get(name, [])
        if type(value) is not list or any(type(s) is not str for s in value):
            raise ValueError
        options[name] = tuple(value)
    return PRAnalysisConfig(
        context,
        GitComparisonConfig(Path(repository), _side(data["base"]), _side(data["head"])),
        helm_major_version=data.get("helm_major_version", 3),
        fail_on_changes=data.get("fail_on_changes", False),
        **options,
    )


def run_analysis(*, fail_on_violation, generate_report):
    # No environment-derived GitHub metadata is used as publication authority.
    try:
        config = load_config(
            os.environ.get("INPUT_ANALYSIS_CONFIG", ""),
            os.environ.get("GITHUB_WORKSPACE", str(Path.cwd())),
        )
    except Exception:
        return 1
    try:
        bundle = analyze_pull_request(config)
        output_lines = [
            f"exit-code={bundle.native_exit_code}",
            f"analysis-status={bundle.status}",
            "publication-status=disabled",
        ]
        if generate_report:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                delete=False,
                prefix="valuetrace-pr-",
                suffix=".json",
                dir=os.environ.get("RUNNER_TEMP"),
            ) as stream:
                stream.write(bundle.artifact)
                report_path = Path(stream.name)
            markdown_path = report_path.with_suffix(".md")
            descriptor = os.open(markdown_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(bundle.markdown)
            if any(c in str(report_path) for c in "\r\n"):
                raise ValueError
            output_lines.extend([f"report-path={report_path}", f"markdown-path={markdown_path}"])
            # Diagnostic outputs retain their existing encoding/status contract.
            # Only complete isolated reports get the consumer-compatible transfer form.
            _context, report, profile, _code = decode_artifact(bundle.artifact)
            if profile == "bubblewrap-v1" and json.loads(report)["comparison_complete"] is True:
                transfer = build_canonical_archive(bundle.artifact)
                private = Path(
                    tempfile.mkdtemp(prefix="valuetrace-transfer-", dir=report_path.parent)
                )
                members = private / "members"
                members.mkdir(mode=0o700)
                for path, data in (
                    (members / "analysis.json", transfer.artifact.encode("ascii")),
                    (members / "report.md", transfer.markdown.encode("utf-8")),
                    (private / "report.zip", transfer.archive),
                ):
                    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(descriptor, "wb") as stream:
                        stream.write(data)
                output_lines.extend(
                    [f"artifact-directory={members}", f"archive-path={private / 'report.zip'}"]
                )
        output = os.environ.get("GITHUB_OUTPUT")
        if output:
            with Path(output).open("a", encoding="utf-8") as stream:
                stream.write("\n".join(output_lines) + "\n")
        return (
            0 if bundle.native_exit_code == 2 and not fail_on_violation else bundle.native_exit_code
        )
    except Exception:
        return 4
