"""``helm valuetrace render-check CHART -n foo`` renders in ``foo`` (A6).

Helm takes ``-n/--namespace`` for itself and gives a plugin only ``HELM_NAMESPACE``.
The plugin is installed from a copy of this checkout into temporary Helm folders, with
Helm 3 and Helm 4, and run on a chart that fails unless the namespace is ``foo``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from helm_valuetrace.rendering.cli import build_render_parser

from .test_packaging import _NEEDS_NETWORK, REPO_ROOT, clean_runtime_env

TEMPLATE = (
    '{{ if ne .Release.Namespace "foo" }}{{ fail "wrong namespace" }}{{ end }}\n'
    'apiVersion: v1\nkind: ConfigMap\nmetadata: {name: c}\ndata: {x: "{{ .Values.x }}"}\n'
)


def test_plugin_default_is_helm_namespace_and_an_option_wins(monkeypatch):
    monkeypatch.setenv("HELM_PLUGIN_DIR", "/plugin")
    monkeypatch.setenv("HELM_NAMESPACE", "foo")
    assert build_render_parser().parse_args(["c"]).namespace == "foo"
    assert build_render_parser().parse_args(["c", "-n", "bar"]).namespace == "bar"
    monkeypatch.delenv("HELM_PLUGIN_DIR")
    # Outside a plugin, HELM_NAMESPACE from the user's shell is not used.
    assert build_render_parser().parse_args(["c"]).namespace == "default"


def _source_copy(target: Path) -> Path:
    try:
        listed = subprocess.run(
            ["git", "ls-files", "-z", "-co", "--exclude-standard"],
            cwd=REPO_ROOT,
            capture_output=True,
            check=True,
        ).stdout.split(b"\0")
    except (OSError, subprocess.CalledProcessError):
        # Not a git checkout (an unpacked sdist or a copy): take every file except
        # local environments and caches.
        skip = {".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", "build", "dist"}
        listed = [
            str(path.relative_to(REPO_ROOT)).encode()
            for path in REPO_ROOT.rglob("*")
            if path.is_file()
            and not skip.intersection(path.relative_to(REPO_ROOT).parts)
            and not any(part.endswith(".egg-info") for part in path.parts)
        ]
    archive = target / "src.tar"
    with tarfile.open(archive, "w") as tar:
        for name in filter(None, listed):
            path = REPO_ROOT / name.decode()
            if path.is_file():
                tar.add(path, arcname=name.decode())
    source = target / "plugin-src"
    with tarfile.open(archive) as tar:
        tar.extractall(source, filter="data")
    return source


@_NEEDS_NETWORK
@pytest.mark.parametrize("variable", ["HELM3_BIN", "HELM4_BIN"])
def test_namespace_reaches_helm_through_the_installed_plugin(tmp_path, variable):
    helm = os.environ.get(variable)
    if not helm:
        pytest.skip(f"{variable} is not set")
    home = tmp_path / "helm"
    env = dict(
        clean_runtime_env(),
        HELM_DATA_HOME=str(home / "data"),
        HELM_CONFIG_HOME=str(home / "config"),
        HELM_CACHE_HOME=str(home / "cache"),
        HELM_PLUGINS=str(home / "data" / "plugins"),  # Helm 4 installs here
        HOME=str(home),
        PYTHON_BIN=sys.executable,
        HELM_BIN=helm,
    )
    install = subprocess.run(
        [helm, "plugin", "install", str(_source_copy(tmp_path))],
        capture_output=True,
        text=True,
        env=env,
        timeout=300,
        check=False,
    )
    assert install.returncode == 0, install.stderr
    chart = tmp_path / "c"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: nsc\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text("x: 1\n")
    (chart / "templates" / "cm.yaml").write_text(TEMPLATE)

    def check(*options: str) -> str:
        done = subprocess.run(
            [helm, "valuetrace", "render-check", str(chart), *options],
            capture_output=True,
            text=True,
            env=env,
            timeout=300,
            check=False,
        )
        return done.stdout + done.stderr

    assert "Samples completed: 3/3" in check("-n", "foo")
    assert "Samples completed: 3/3" in check("--namespace", "foo")
    assert "Samples completed: 0/3" in check()  # default namespace: the chart refuses it
