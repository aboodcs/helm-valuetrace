"""Actual offline Git/snapshot reports rendered for future GitHub consumers."""

from __future__ import annotations

import copy
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from helm_valuetrace.git_analysis import (
    GitComparisonConfig,
    GitPreparationLimits,
    GitSnapshotConfig,
    compare_git_revisions,
)
from helm_valuetrace.pr_reporting import REPORT_MARKER, MarkdownLimits, render_pr_report
from helm_valuetrace.snapshot_analysis import (
    AnalysisLimits,
    AnalysisOutcome,
    AnalysisPolicy,
    SetterInputs,
    SnapshotConfig,
    analyze_snapshots,
)
from tests.git_fixtures import LocalGitFixture

BEFORE_CANARY = "BEFORE_PR_CONFIDENTIAL_89d7cb"
AFTER_CANARY = "AFTER_PR_CONFIDENTIAL_804ac1"
HISTORICAL_CANARY = "HISTORY_PR_CONFIDENTIAL_e534b2"
INJECTION = "`\n## Fake report\n<img src='https://attacker.invalid'>@org/team\u202e"


@pytest.mark.parametrize("major", [3, 4])
def test_actual_local_git_reports_are_redacted_complete_and_deterministic(tmp_path, major):
    repo = LocalGitFixture(tmp_path / "repository")
    values = {
        "replicas": 1,
        "enabled": True,
        "removed": "old",
        "optional": None,
        "password": BEFORE_CANARY,
        "items": [{"token": BEFORE_CANARY, "port": 80}],
        "message": "ordinary",
        "literal.key": "before",
        "literal": {"key": "before"},
    }
    repo.chart(values=yaml.safe_dump(values))
    repo.write(HISTORICAL_CANARY + ".yaml", "password: " + HISTORICAL_CANARY + "\n")
    repo.write("env/safe.yaml", "password: safe-final\n")
    base = repo.commit(HISTORICAL_CANARY)
    values.update(
        replicas=3,
        enabled=1,
        password=AFTER_CANARY,
        message=INJECTION,
        items=[{"token": AFTER_CANARY, "port": 443}],
        added="new",
    )
    del values["removed"]
    repo.write("charts/app/values.yaml", yaml.safe_dump(values))
    head = repo.commit(AFTER_CANARY)
    fingerprint = repo.fingerprint()
    result = compare_git_revisions(
        GitComparisonConfig(
            repo.root, GitSnapshotConfig(base, "charts/app"), GitSnapshotConfig(head, "charts/app")
        ),
        helm_major_version=major,
    )
    assert result.successful
    report = render_pr_report(result)
    assert report.comparison_complete and report.total_changed_paths == 7
    assert base in report.markdown and head in report.markdown
    assert f"BASE {major}; HEAD {major}" in report.markdown
    for category in ("ADDED", "REMOVED", "MODIFIED", "TYPE_CHANGED"):
        assert category in report.markdown
    assert "`<redacted>`" in report.markdown and "sensitive values redacted" in report.markdown
    assert "\n## Fake report" not in report.markdown and "<img" not in report.markdown
    assert "@org" not in report.markdown and "\u202e" not in report.markdown
    for canary in (BEFORE_CANARY, AFTER_CANARY, HISTORICAL_CANARY, str(repo.root)):
        assert canary not in report.markdown + repr(report)
    assert render_pr_report(result.report.to_json()) == report
    assert repo.fingerprint() == fingerprint


def test_overwritten_historical_secret_in_source_filename_is_still_protected(tmp_path):
    repo = LocalGitFixture(tmp_path / "repository")
    repo.chart(values="password: " + BEFORE_CANARY + "\nreplicas: 1\n")
    repo.write(HISTORICAL_CANARY + ".yaml", "password: " + HISTORICAL_CANARY + "\nreplicas: 2\n")
    repo.write("safe.yaml", "password: final-safe\n")
    commit = repo.commit()
    result = compare_git_revisions(
        GitComparisonConfig(
            repo.root,
            GitSnapshotConfig(commit, "charts/app"),
            GitSnapshotConfig(commit, "charts/app", (HISTORICAL_CANARY + ".yaml", "safe.yaml")),
        )
    )
    output = render_pr_report(result)
    assert result.successful and "metadata redacted" in output.markdown
    assert BEFORE_CANARY not in output.markdown and HISTORICAL_CANARY not in output.markdown
    assert "`<redacted source>`" in output.markdown


def test_real_git_source_only_changes_remain_visible_across_stable_roots(tmp_path):
    repo = LocalGitFixture(tmp_path / "repository")
    repo.chart(values="replicas: 3\n")
    repo.write("env/base.yaml", "replicas: 3\n")
    repo.write("env/head.yaml", "replicas: 3\n")
    commit = repo.commit()
    config = GitComparisonConfig(
        repo.root,
        GitSnapshotConfig(commit, "charts/app", ("env/base.yaml",)),
        GitSnapshotConfig(commit, "charts/app", ("env/head.yaml",)),
    )
    first = render_pr_report(compare_git_revisions(config))
    second = render_pr_report(compare_git_revisions(config))
    assert first == second and first.total_changed_paths == 1
    assert "`3` | `3`" in first.markdown and "WINNING_SOURCE_CHANGED" in first.markdown
    assert "CONTRIBUTING_SOURCES_CHANGED" in first.markdown
    assert "snapshot/env/base.yaml" in first.markdown and "snapshot/env/head.yaml" in first.markdown
    assert str(repo.root) not in first.markdown


def test_actual_git_clean_comparison_has_no_display_truncation(tmp_path):
    repo = LocalGitFixture(tmp_path / "repository")
    repo.chart()
    commit = repo.commit()
    side = GitSnapshotConfig(commit, "charts/app")
    output = render_pr_report(compare_git_revisions(GitComparisonConfig(repo.root, side, side)))
    assert output.analysis_outcome is AnalysisOutcome.CLEAN
    assert output.total_changed_paths == 0 and not output.display_truncated
    assert output.markdown.count(REPORT_MARKER) == 1


def test_real_policy_violations_and_upstream_truncation_keep_accurate_counts(tmp_path):
    repo = LocalGitFixture(tmp_path / "repository")
    repo.chart(values="".join(f"key_{i}: 0\n" for i in range(300)))
    base = repo.commit()
    repo.write("overlay.yaml", "".join(f"key_{i}: 1\n" for i in range(300)))
    head = repo.commit()
    result = compare_git_revisions(
        GitComparisonConfig(
            repo.root,
            GitSnapshotConfig(base, "charts/app"),
            GitSnapshotConfig(head, "charts/app", ("overlay.yaml",)),
        ),
        policy=AnalysisPolicy(deny_sources=("overlay.yaml",)),
        limits=AnalysisLimits(max_reported_changes=20),
    )
    output = render_pr_report(result, limits=MarkdownLimits(max_displayed_changes=3))
    assert output.analysis_outcome is AnalysisOutcome.VIOLATIONS
    assert output.comparison_complete and output.total_changed_paths == 300
    assert output.displayed_changes == 3 and output.omitted_changes == 297
    assert output.input_truncated and output.display_truncated
    assert "280 changes omitted by the structured report; 17 additional" in output.markdown
    assert "| HEAD | violations |" in output.markdown


@pytest.mark.parametrize("kind", ["resource", "invalid_revision", "chart"])
def test_actual_git_failures_are_explicit_and_safe(tmp_path, kind):
    repo = LocalGitFixture(tmp_path / "repository")
    repo.chart()
    if kind == "chart":
        repo.write("bad.tgz", BEFORE_CANARY)
    commit = repo.commit()
    base = GitSnapshotConfig(commit, "charts/app")
    head = replace(base, revision="--" + BEFORE_CANARY) if kind == "invalid_revision" else base
    if kind == "chart":
        head = replace(base, chart="bad.tgz")
    result = compare_git_revisions(
        GitComparisonConfig(repo.root, base, head),
        git_limits=GitPreparationLimits(max_objects=1)
        if kind == "resource"
        else GitPreparationLimits(),
    )
    output = render_pr_report(result)
    assert not output.comparison_complete and output.total_changed_paths is None
    assert "not a clean comparison" in output.markdown
    assert BEFORE_CANARY not in output.markdown and str(repo.root) not in output.markdown


def test_existing_snapshot_schema_validation_findings_are_rendered_without_raw_errors(tmp_path):
    root = tmp_path / "snapshot"
    chart = root / "chart"
    chart.mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: app\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text("replicas: 1\n")
    (chart / "values.schema.json").write_text(
        '{"type":"object","properties":{"replicas":{"type":"integer"}}}'
    )
    base = SnapshotConfig(root, "chart")
    head = replace(base, setters=SetterInputs(set_string=("replicas=" + BEFORE_CANARY,)))
    result = analyze_snapshots(base, head, policy=AnalysisPolicy(strict_schema=True))
    assert result.outcome is AnalysisOutcome.VIOLATIONS
    document = result.report.to_dict()
    # The value is not named sensitive; the safe producer needs the explicit
    # rule. Never pass a raw schema error message into the renderer.
    protected = analyze_snapshots(
        base, head, policy=AnalysisPolicy(strict_schema=True), redact_paths=("replicas",)
    )
    output = render_pr_report(protected)
    assert BEFORE_CANARY not in output.markdown
    assert "| HEAD | violations | 0 | 0 | 1 |" in output.markdown
    assert document["validation"]["head"]["schema_errors"] == 1


def test_report_is_not_mutated_and_renderer_does_not_resolve_or_read_local_files(
    tmp_path, monkeypatch
):
    repo = LocalGitFixture(tmp_path / "repository")
    repo.chart()
    commit = repo.commit()
    side = GitSnapshotConfig(commit, "charts/app")
    result = compare_git_revisions(GitComparisonConfig(repo.root, side, side))
    original = copy.deepcopy(result.report.to_dict())
    import subprocess

    def forbidden(*args, **kwargs):
        raise AssertionError("rendering must not execute a process")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    with (
        patch("builtins.open", side_effect=forbidden),
        patch.object(Path, "read_text", side_effect=forbidden),
        patch.object(Path, "read_bytes", side_effect=forbidden),
    ):
        output = render_pr_report(result)
    assert output.comparison_complete and result.report.to_dict() == original


def test_actual_git_example_matches_persisted_markdown_fixture(tmp_path):
    repo = LocalGitFixture(tmp_path / "repository")
    repo.chart(values="replicas: 1\npassword: EXAMPLE_BEFORE_CANARY_462bc\nports: [80,443]\n")
    repo.write("env/prod.yaml", "replicas: 3\n")
    base = repo.commit("base")
    repo.write(
        "charts/app/values.yaml",
        "replicas: 1\npassword: EXAMPLE_AFTER_CANARY_f078c\nports: [8080]\n",
    )
    head = repo.commit("head")
    result = compare_git_revisions(
        GitComparisonConfig(
            repo.root,
            GitSnapshotConfig(base, "charts/app"),
            GitSnapshotConfig(head, "charts/app", ("env/prod.yaml",)),
        ),
        helm_major_version=4,
    )
    output = render_pr_report(result)
    fixture = Path(__file__).resolve().parents[1] / "fixtures/pr-reporting/git-changes.md"
    assert result.successful and output.markdown == fixture.read_text()
    assert output.byte_count == 1996 and not output.display_truncated
    # Readable code spans: Markdown punctuation is literal inside inline code.
    assert "| `[80,443]` | `[8080]` |" in output.markdown
    assert output.total_changed_paths == 3
    assert "EXAMPLE_BEFORE_CANARY_462bc" not in output.markdown
    assert "EXAMPLE_AFTER_CANARY_f078c" not in output.markdown


def test_missing_commit_report_names_the_reason_and_the_fix_without_values(tmp_path):
    repo = LocalGitFixture(tmp_path / "repository")
    repo.chart(values="replicas: 1\npassword: EXAMPLE_MISSING_CANARY_7d1e\n")
    head = repo.commit("head")
    absent = "1" * 40  # a well-formed commit ID that is not in the repository
    result = compare_git_revisions(
        GitComparisonConfig(
            repo.root,
            GitSnapshotConfig(absent, "charts/app"),
            GitSnapshotConfig(head, "charts/app"),
        ),
        helm_major_version=4,
    )
    assert result.report.to_dict()["diagnostics"] == [{"code": "MISSING_GIT_REVISION"}]
    markdown = render_pr_report(result).markdown
    assert "**Reason:** `MISSING_GIT_REVISION`" in markdown
    assert "Fetch both commits or use a full clone." in markdown
    assert "EXAMPLE_MISSING_CANARY_7d1e" not in markdown and absent not in markdown
    assert str(tmp_path) not in markdown
