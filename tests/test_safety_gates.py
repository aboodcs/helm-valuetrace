"""Release safety gates, asserted in one place.

These must stay closed in this repository: there is no GitHub pull-request
integration (no App, Action, publisher or GitHub API client), no network listener
is shipped, and CI never gets write access or secrets.
"""

from __future__ import annotations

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


def _install_before_tests(job):
    """The pip install command(s) that run before the job's pytest step."""
    steps = [step.get("run", "") for step in job["steps"]]
    tests = next(i for i, command in enumerate(steps) if "python -m pytest" in command)
    return " ".join(command for command in steps[:tests] if "pip install" in command)


def test_ci_runs_every_test_on_every_supported_python_and_helm():
    import yaml

    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "test.yaml").read_text())
    supported = {"3.10", "3.11", "3.12", "3.13", "3.14"}
    for name in ("test", "tui"):
        matrix = workflow["jobs"][name]["strategy"]["matrix"]
        assert supported <= set(matrix["python"]), name
        assert matrix["helm"] == ["v3.21.4", "v4.3.0"], name
    engine = _install_before_tests(workflow["jobs"]["test"])
    # Without these, the property tests and tests/test_plugin_tui.py would skip silently.
    assert "hypothesis" in engine
    assert "pip install . " in engine  # the package holds both programs
    package = (ROOT / "pyproject.toml").read_text()
    assert "hypothesis" in package and "pyte" in package
    assert ".[dev]" in _install_before_tests(workflow["jobs"]["tui"])


def _workflow(name):
    import yaml

    document = yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text())
    return document, document.get("on", document.get(True))


def test_ci_runs_on_pull_requests_read_only():
    # D1: outside contributors' pull requests run the suite, with no secrets and no write.
    workflow, triggers = _workflow("test.yaml")
    assert "pull_request" in triggers and "pull_request_target" not in triggers
    assert workflow["permissions"] == {"contents": "read"}
    plugin = workflow["jobs"]["plugin-from-github"]
    env = next(
        s["env"] for s in plugin["steps"] if s.get("name") == "Install the plugin from GitHub"
    )
    assert "github.event.pull_request.head.sha" in env["COMMIT"]  # the PR's own commit


def test_publishing_waits_for_the_full_test_workflow():
    # D2: nothing reaches PyPI unless the whole CI workflow passed on that commit.
    publish, _ = _workflow("publish.yml")
    _, triggers = _workflow("test.yaml")
    assert "workflow_call" in triggers
    assert publish["jobs"]["tests"]["uses"] == "./.github/workflows/test.yaml"
    assert set(publish["jobs"]["publish"]["needs"]) == {"tests", "build"}


def test_one_ci_job_has_both_helm_versions_and_refuses_helm_skips():
    # D3: tests comparing with Helm 3 and Helm 4 used to skip in every CI job.
    workflow, _ = _workflow("test.yaml")
    job = workflow["jobs"]["both-helm-versions"]
    commands = "\n".join(step.get("run", "") for step in job["steps"])
    assert "HELM3_BIN=" in commands and "HELM4_BIN=" in commands
    assert "sha256sum --check" in commands
    assert "python -m pytest -rs" in commands and "cd tui" in commands
    assert "grep -i helm" in commands and "exit 1" in commands
