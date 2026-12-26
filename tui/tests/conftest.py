from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from valuetrace_tui.core import engine_api, history, usage
from valuetrace_tui.core.config import AnalysisRequest, RedactionPolicy, SetOption
from valuetrace_tui.core.helm import HelmInfo, detect_helm

DEMO = Path(__file__).resolve().parent.parent / "examples" / "demo"

# Strings that appear as *secret* values in the demo chart and files. They must never
# be rendered anywhere in the UI or exposed through any display-facing API.
SECRETS = [
    "change-me",
    "staging-password-123",
    "production-password-XYZ",
    "default-token-value",
    "prod-token-value-987",
]


def pytest_configure(config):
    status = engine_api.check_engine()
    if not status.ok:
        pytest.exit(f"ValueTrace engine unavailable: {status.message}", returncode=2)


def helm_binary() -> str | None:
    return os.environ.get("HELM_BIN") or shutil.which("helm")


HELM_BIN = helm_binary()


def pytest_collection_modifyitems(config, items):
    if HELM_BIN:
        return
    skip = pytest.mark.skip(reason="helm binary not available (set HELM_BIN or add helm to PATH)")
    for item in items:
        if "helm" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def nothing_is_stopped():
    """A test that closes the app ends all checks of the process. That must not end the checks
    of the next test, whichever that is: tests run in parallel, so their order changes."""
    usage._STOP.clear()
    history._STOP.clear()


@pytest.fixture(scope="session")
def helm_info() -> HelmInfo:
    return detect_helm()


@pytest.fixture
def demo() -> Path:
    return DEMO


@pytest.fixture
def request_factory():
    def make(files=("staging.yaml", "production.yaml"), sets=(), **kw) -> AnalysisRequest:
        return AnalysisRequest(
            DEMO / "chart",
            tuple(DEMO / f for f in files),
            tuple(SetOption(k, v) for k, v in sets),
            **kw,
        )

    return make


@pytest.fixture
def analyze(helm_info):
    from valuetrace_tui.core.analysis import run_analysis

    def go(request, redaction=None):
        return run_analysis(request, redaction or RedactionPolicy(), HelmInfo(4, "v4.test", None))

    return go


def helm_render_values(chart: Path, args: list[str]) -> dict:
    """Ask the real Helm what ``.Values`` resolves to (chart ships a dump template)."""
    import json

    import yaml

    proc = subprocess.run(
        [HELM_BIN, "template", "t", str(chart), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    for doc in yaml.safe_load_all(proc.stdout):
        if doc and doc.get("kind") == "ConfigMap" and doc["metadata"]["name"] == "values-dump":
            return json.loads(doc["data"]["values"])
    raise AssertionError("values-dump ConfigMap not rendered")
