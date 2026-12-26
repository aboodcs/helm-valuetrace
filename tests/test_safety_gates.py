"""Release safety gates, asserted in one place.

These must stay closed in this repository: there is no GitHub pull-request
integration (no App, Action, publisher or GitHub API client), no network listener
is shipped, and CI never gets write access or secrets.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


REMOVED_INTEGRATION = ("github_pr", "pr_reporting", "snapshot_analysis", "git_analysis")
GITHUB_API = re.compile(r"api\.github\.com|GITHUB_TOKEN|X-GitHub-|installation[_ ]token", re.I)


def test_no_github_pull_request_integration_is_shipped():
    for path in ("action.yml", "action.yaml", "github_action"):
        assert not (ROOT / path).exists(), path
    for module in REMOVED_INTEGRATION:
        assert not (ROOT / "src" / "helm_valuetrace" / module).exists(), module
        found = subprocess.run(
            [sys.executable, "-c", f"import helm_valuetrace.{module}"],
            capture_output=True,
            text=True,
            env=dict(os.environ, PYTHONPATH=str(ROOT / "src")),
            timeout=60,
            check=False,
        )
        assert found.returncode != 0, module
    hits = []
    for base in ("src", "tui/src", "scripts", "bin"):
        for path in sorted((ROOT / base).rglob("*")):
            if path.suffix in {".py", ".sh", ""} and path.is_file():
                text = path.read_text(encoding="utf-8", errors="replace")
                if GITHUB_API.search(text):
                    hits.append(str(path.relative_to(ROOT)))
    assert hits == [], hits


LISTENER = re.compile(
    r"\buvicorn\b|\bhypercorn\b|serve_forever|asyncio\.start_server|HTTPServer\(|"
    r"\.listen\(|socketserver\.|\.bind\(\s*\("
)


def test_no_network_listener_code_is_shipped():
    hits = []
    for base in ("src", "tui/src", "scripts"):
        for path in sorted((ROOT / base).rglob("*.py")):
            lines = path.read_text(encoding="utf-8").splitlines()
            for number, line in enumerate(lines, 1):
                if LISTENER.search(line) and "no network listener" not in line:
                    hits.append(f"{path.relative_to(ROOT)}:{number}")
    assert hits == [], hits


AUTOMATIC_TRIGGERS = {"push", "pull_request", "pull_request_target", "schedule", "workflow_run"}


def _read_only(permissions) -> bool:
    if permissions in ("read-all", {}):
        return True
    return isinstance(permissions, dict) and all(
        v in ("read", "none") for v in permissions.values()
    )


def test_ci_workflows_never_get_write_permissions_secrets_or_a_persisted_token():
    import yaml

    workflows = sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
    assert workflows
    for path in workflows:
        text = path.read_text()
        document = yaml.safe_load(text)
        # PyYAML (YAML 1.1) reads the bare key `on` as True.
        triggers = document.get("on", document.get(True))
        names = {triggers} if isinstance(triggers, str) else set(triggers or ())
        assert "pull_request_target" not in names, path
        assert "secrets." not in text and "secrets[" not in text, path
        automatic = bool(names & AUTOMATIC_TRIGGERS)
        # Automatic runs need explicit read-only permissions; only a manual
        # (workflow_dispatch) workflow may differ, and none does today.
        assert not automatic or _read_only(document.get("permissions")), path
        for job in document["jobs"].values():
            assert not automatic or _read_only(job.get("permissions", {})), path
            for step in job.get("steps", ()):
                if str(step.get("uses", "")).startswith("actions/checkout@"):
                    assert step.get("with", {}).get("persist-credentials") is False, path


def _workflow(name):
    import yaml

    document = yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text())
    return document, document.get("on", document.get(True))


def test_ci_runs_on_pull_requests_read_only():
    # D1: outside contributors' pull requests run the suite, with no secrets and no write.
    workflow, triggers = _workflow("test.yaml")
    assert "pull_request" in triggers and "pull_request_target" not in triggers
    assert workflow["permissions"] == {"contents": "read"}
    plugin = workflow["jobs"]["plugin"]
    env = next(
        s["env"] for s in plugin["steps"] if s.get("name") == "Install the plugin from GitHub"
    )
    assert "github.event.pull_request.head.sha" in env["COMMIT"]  # the PR's own commit


def _supported_pythons() -> list[str]:
    text = (ROOT / "pyproject.toml").read_text()
    return re.findall(r'"Programming Language :: Python :: (3\.\d+)"', text)


def test_every_push_tests_both_suites_on_the_oldest_and_newest_python():
    # The full set took 15 minutes on every push. The short one finds what the versions in
    # between would, and the full one still has to pass before a release (next test).
    workflow, _ = _workflow("test.yaml")
    pythons = _supported_pythons()
    plan = workflow["jobs"]["plan"]["steps"][0]["run"]
    full, short = (json.loads(found) for found in re.findall(r"python=(\[[^\]]*\])", plan))
    assert full == pythons
    assert short == [pythons[0], pythons[-1]]
    matrix = workflow["jobs"]["test"]["strategy"]["matrix"]
    assert matrix["suite"] == ["engine", "app"] and matrix["helm"] == ["3", "4"]
    # Excluded from the short set only: one Helm for each of the two Pythons.
    assert [(e["helm"], "inputs.full && 'none'" in e["python"]) for e in matrix["exclude"]] == [
        ("4", True),
        ("3", True),
    ]
    steps = " ".join(step.get("run", "") for step in workflow["jobs"]["test"]["steps"])
    assert ".[dev]" in steps  # the property tests and the pseudo-terminal tests need it
    assert "skipped although both Helm versions" in steps
    setup = (ROOT / ".github/actions/setup/action.yml").read_text()
    assert "sha256sum --check" in setup
    assert "HELM${version:1:1}_BIN" in setup and "v3." in setup and "v4." in setup


def test_publishing_waits_for_the_full_test_workflow():
    # D2: nothing reaches PyPI unless the whole CI workflow passed on that commit.
    publish, _ = _workflow("publish.yml")
    _, triggers = _workflow("test.yaml")
    assert "workflow_call" in triggers
    assert publish["jobs"]["tests"]["uses"] == "./.github/workflows/test.yaml"
    assert publish["jobs"]["tests"]["with"] == {"full": True}
    assert set(publish["jobs"]["publish"]["needs"]) == {"tests", "build"}
