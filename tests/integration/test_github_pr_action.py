"""Action adapter contract, without HTTP, credentials, or namespace fallback."""

from __future__ import annotations

import contextlib
import io
import json
import os
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from github_action import pr, run

from helm_valuetrace.git_analysis import compare_git_revisions
from helm_valuetrace.git_analysis.report import failure
from helm_valuetrace.github_pr.artifact import bundle_result
from helm_valuetrace.snapshot_analysis import AnalysisOutcome
from tests.test_github_pr import CANARY, TOKEN
from tests.test_github_pr import fixture as fixture


def config_file(tmp_path, config):
    document = {
        "context": asdict(config.context),
        "base": asdict(config.comparison.base),
        "head": asdict(config.comparison.head),
        "helm_major_version": 4,
    }
    for side in ("base", "head"):
        document[side]["values"] = list(document[side]["values"])
    path = tmp_path / "trusted-config.json"
    path.write_text(json.dumps(document))
    return path


def environment(repo, tmp_path, path):
    return {
        "INPUT_MODE": "pr-analysis",
        "INPUT_ANALYSIS_CONFIG": str(path),
        "INPUT_GENERATE_REPORT": "true",
        "INPUT_POST_COMMENT": "false",
        "INPUT_FAIL_ON_VIOLATION": "false",
        "GITHUB_WORKSPACE": str(repo.root),
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "INPUT_GITHUB_TOKEN": TOKEN,
        "GITHUB_TOKEN": TOKEN,
    }


@pytest.mark.parametrize("outcome", list(AnalysisOutcome))
def test_pr_action_preserves_native_status_and_only_advises_violations(fixture, tmp_path, outcome):
    repo, config, result, _bundle = fixture
    if outcome is AnalysisOutcome.CLEAN:
        context = replace(config.context, head_sha=config.context.base_sha)
        comparison = replace(config.comparison, head=config.comparison.base)
        result = compare_git_revisions(comparison)
    elif outcome is AnalysisOutcome.CHANGED:
        context = config.context
    elif outcome is AnalysisOutcome.VIOLATIONS:
        # Use a real policy result rather than forging a successful failure envelope.
        from helm_valuetrace.snapshot_analysis import AnalysisPolicy, SetterInputs

        comparison = replace(
            config.comparison,
            head=replace(config.comparison.head, setters=SetterInputs(set=("replicas=9",))),
        )
        context = config.context
        result = compare_git_revisions(comparison, policy=AnalysisPolicy(deny_cli_overrides=True))
    else:
        context = config.context
        result = failure(outcome, "FAILED")
    bundle = bundle_result(result, context, profile="offline-fixture-v1", fail_on_changes=True)
    path = config_file(tmp_path, config)
    stdout, stderr = io.StringIO(), io.StringIO()
    with (
        patch.dict(os.environ, environment(repo, tmp_path, path)),
        patch.object(pr, "analyze_pull_request", return_value=bundle),
        contextlib.redirect_stdout(stdout),
        contextlib.redirect_stderr(stderr),
    ):
        action_code = run.main()
    assert action_code == (0 if outcome is AnalysisOutcome.VIOLATIONS else bundle.native_exit_code)
    outputs = dict(line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines())
    assert outputs["exit-code"] == str(bundle.native_exit_code)
    assert outputs["analysis-status"] == outcome.value
    assert outputs["publication-status"] == "disabled"
    assert Path(outputs["report-path"]).stat().st_mode & 0o777 == 0o600
    for secret in (CANARY, TOKEN):
        assert secret not in Path(outputs["report-path"]).read_text()
        assert secret not in Path(outputs["markdown-path"]).read_text()
        assert secret not in stdout.getvalue() + stderr.getvalue()


def test_report_generation_is_independent_of_publication(fixture, tmp_path):
    repo, config, _result, bundle = fixture
    path = config_file(tmp_path, config)
    with (
        patch.dict(
            os.environ, environment(repo, tmp_path, path) | {"INPUT_GENERATE_REPORT": "false"}
        ),
        patch.object(pr, "analyze_pull_request", return_value=bundle),
    ):
        assert run.main() == 0
    assert "report-path" not in (tmp_path / "output").read_text()
    assert not list(tmp_path.glob("valuetrace-pr-*"))


@pytest.mark.parametrize("mode", ["trace", "pr-analysis"])
def test_posting_is_rejected_before_analysis_in_all_modes(mode):
    stderr = io.StringIO()
    with (
        patch.dict(
            os.environ,
            {
                "INPUT_MODE": mode,
                "INPUT_POST_COMMENT": "true",
                "INPUT_FAIL_ON_VIOLATION": "false",
                "INPUT_GITHUB_TOKEN": TOKEN,
            },
        ),
        patch.object(run.subprocess, "run") as execute,
        contextlib.redirect_stderr(stderr),
    ):
        assert run.main() == 1
    execute.assert_not_called()
    assert "Live publication is disabled" in stderr.getvalue()
    assert TOKEN not in stderr.getvalue()


def test_legacy_http_entry_point_is_disabled():
    with pytest.raises(ValueError, match="Live publication is disabled"):
        run._post_or_update_comment(TOKEN)


@pytest.mark.parametrize(
    "invalid", ["missing", "malformed", "oversized", "unknown", "context", "setters"]
)
def test_invalid_action_configuration_fails_safely(fixture, tmp_path, invalid):
    repo, config, _result, _bundle = fixture
    path = config_file(tmp_path, config)
    if invalid == "missing":
        path = tmp_path / TOKEN
    elif invalid == "malformed":
        path.write_text(TOKEN)
    elif invalid == "oversized":
        path.write_text(" " * 65537)
    else:
        document = json.loads(path.read_text())
        if invalid == "unknown":
            document[TOKEN] = TOKEN
        elif invalid == "context":
            document["context"]["owner"] = TOKEN + "\n"
        else:
            document["head"]["setters"] = {"set": TOKEN}
        path.write_text(json.dumps(document))
    stderr = io.StringIO()
    with (
        patch.dict(os.environ, environment(repo, tmp_path, path)),
        patch.object(pr, "analyze_pull_request") as analyze,
        contextlib.redirect_stderr(stderr),
    ):
        assert run.main() == 1
    analyze.assert_not_called()
    assert TOKEN not in stderr.getvalue()


def test_action_metadata_never_forwards_a_github_token_or_installs_in_pr_mode():
    action = yaml.safe_load((Path(__file__).resolve().parents[2] / "action.yml").read_text())
    assert action["inputs"]["github-token"]["default"] == ""
    step = action["runs"]["steps"][0]
    assert "INPUT_GITHUB_TOKEN" not in step["env"]
    assert 'if [[ "$INPUT_MODE" == "trace" ]]' in step["run"]
    assert action["inputs"]["post-comment"]["default"] == "false"
    assert action["inputs"]["mode"]["default"] == "trace"


def test_all_setter_families_and_options_roundtrip_through_trusted_config(fixture, tmp_path):
    repo, config, _result, _bundle = fixture
    path = config_file(tmp_path, config)
    document = json.loads(path.read_text())
    document["base"]["values"] = ["env/common.yaml"]
    document["head"]["setters"] = {
        "set": ["x=1"],
        "set_string": ["s=2"],
        "set_file": ["secret=env/common.yaml"],
        "set_json": ["items=[1,true]"],
        "set_literal": ["text=a,b"],
    }
    document.update(
        paths=[r"literal\.key"],
        redact_paths=["text"],
        policy={"strict_unknown": True},
        fail_on_changes=True,
    )
    path.write_text(json.dumps(document))
    actual = pr.load_config(path, repo.root)
    assert actual.paths == (r"literal\.key",)
    assert actual.policy.strict_unknown and actual.fail_on_changes
    assert actual.comparison.base.values == ("env/common.yaml",)
    assert actual.comparison.head.setters.set_literal == ("text=a,b",)
