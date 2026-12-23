"""
Integration tests for packaging, wheel/sdist artifacts, and clean installation (Phase 3).

Verifies:
1. python -m build succeeds and generates wheel + sdist
2. Wheel contains all package modules and none of the Helm plugin's own files
3. Sdist contains all source files and metadata
4. Clean wheel installation into a virtualenv works
5. Clean sdist installation into a virtualenv works
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

import pytest

from helm_valuetrace import __version__

REPO_ROOT = Path(__file__).resolve().parents[2]


def _network_available() -> bool:
    """Return True if PyPI is reachable (needed for pip install tests)."""
    try:
        socket.setdefaulttimeout(3)
        socket.getaddrinfo("pypi.org", 443)
        return True
    except OSError:
        return False


_NEEDS_NETWORK = pytest.mark.skipif(
    not os.environ.get("PIP_FIND_LINKS") and not _network_available(),
    reason="PyPI not reachable in this environment (offline/sandboxed) — "
    "pip install tests require network access",
)


def clean_runtime_env() -> dict[str, str]:
    """Artifact checks must not fall back to source or caller Python settings."""
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env["PYTHONNOUSERSITE"] = "1"
    return env


class TestPackagingArtifacts(unittest.TestCase):
    """Builds the package and verifies artifact contents and installation."""

    build_dir: tempfile.TemporaryDirectory  # type: ignore[type-arg]
    dist_dir: Path
    whl_path: Path
    sdist_path: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls.build_dir = tempfile.TemporaryDirectory(prefix="valuetrace-build-test-")
        cls.dist_dir = Path(cls.build_dir.name) / "dist"
        cls.dist_dir.mkdir(parents=True, exist_ok=True)

        env = dict(
            os.environ,
            PYTHONPATH=os.environ.get("PYTHONPATH", str(REPO_ROOT / "src")),
        )
        cmd = [
            sys.executable,
            "-m",
            "build",
            "--no-isolation",
            "--outdir",
            str(cls.dist_dir),
            str(REPO_ROOT),
        ]
        proc = subprocess.run(
            cmd, capture_output=True, text=True, check=False, env=env, timeout=180
        )
        if proc.returncode != 0:
            raise RuntimeError(f"python -m build failed ({proc.returncode}): {proc.stderr}")

        wheels = list(cls.dist_dir.glob("*.whl"))
        sdists = list(cls.dist_dir.glob("*.tar.gz"))
        if not wheels or not sdists:
            raise RuntimeError("Build did not produce both wheel and sdist")
        cls.whl_path = wheels[0]
        cls.sdist_path = sdists[0]

    @classmethod
    def tearDownClass(cls) -> None:
        cls.build_dir.cleanup()

    def test_build_succeeds(self) -> None:
        self.assertTrue(self.whl_path.is_file())
        self.assertTrue(self.sdist_path.is_file())
        self.assertGreater(self.whl_path.stat().st_size, 1000)
        self.assertGreater(self.sdist_path.stat().st_size, 1000)

    def test_all_current_modules_preserved_in_both_artifacts(self) -> None:
        """The working tree, including uncommitted engines, is the product input."""
        source = REPO_ROOT / "src"
        modules = sorted((source / "helm_valuetrace").rglob("*.py"))
        with zipfile.ZipFile(self.whl_path) as wheel, tarfile.open(self.sdist_path) as sdist:
            prefix = sdist.getnames()[0].split("/")[0]
            for module in modules:
                relative = module.relative_to(source).as_posix()
                self.assertEqual(wheel.read(relative), module.read_bytes(), relative)
                member = sdist.extractfile(f"{prefix}/src/{relative}")
                self.assertIsNotNone(member, relative)
                self.assertEqual(member.read(), module.read_bytes(), relative)

    def test_the_whole_terminal_app_is_in_both_artifacts(self) -> None:
        """Its modules, style sheet and demo chart: without them `vt` does not start."""
        source = REPO_ROOT / "tui" / "src"
        files = [
            path
            for path in sorted((source / "valuetrace_tui").rglob("*"))
            if path.is_file() and path.suffix in {".py", ".tcss", ".yaml"}
        ]
        self.assertTrue({".py", ".tcss", ".yaml"} <= {path.suffix for path in files})
        with zipfile.ZipFile(self.whl_path) as wheel, tarfile.open(self.sdist_path) as sdist:
            prefix = sdist.getnames()[0].split("/")[0]
            for path in files:
                relative = path.relative_to(source).as_posix()
                self.assertEqual(wheel.read(relative), path.read_bytes(), relative)
                member = sdist.extractfile(f"{prefix}/tui/src/{relative}")
                self.assertIsNotNone(member, relative)
                self.assertEqual(member.read(), path.read_bytes(), relative)

    def test_example_fixture_and_guides_in_wheel(self) -> None:
        with zipfile.ZipFile(self.whl_path) as wheel:
            prefix = f"helm_valuetrace-{__version__}.data/data/share/helm-valuetrace/"
            for path in sorted((REPO_ROOT / "examples/investigation").rglob("*")):
                if path.is_file():
                    relative = path.relative_to(REPO_ROOT).as_posix()
                    self.assertEqual(wheel.read(prefix + relative), path.read_bytes())
            for guide in ("commands.md", "render-check.md"):
                self.assertEqual(
                    wheel.read(prefix + "docs/" + guide),
                    (REPO_ROOT / "docs" / guide).read_bytes(),
                )
            # D5: the old pilot kit (never released) is not installed any more.
            names = wheel.namelist()
            self.assertFalse([n for n in names if "/docs/pilot" in n], names)

    def test_sdist_preserves_test_inputs_and_executable_installers(self) -> None:
        with tarfile.open(self.sdist_path) as sdist:
            prefix = sdist.getnames()[0].split("/")[0]
            for path in sorted((REPO_ROOT / "tests").rglob("*")):
                if path.is_file() and path.suffix in {".py", ".yaml", ".json"}:
                    relative = path.relative_to(REPO_ROOT).as_posix()
                    member = sdist.extractfile(f"{prefix}/{relative}")
                    self.assertIsNotNone(member, relative)
                    self.assertEqual(member.read(), path.read_bytes(), relative)
            for relative in (
                "install-local.sh",
                "uninstall-local.sh",
                "scripts/install.sh",
                "scripts/vt-launcher.sh",
                "bin/valuetrace",
            ):
                self.assertTrue(sdist.getmember(f"{prefix}/{relative}").mode & 0o111, relative)

    def test_no_private_or_generated_artifact_payloads(self) -> None:
        with zipfile.ZipFile(self.whl_path) as wheel, tarfile.open(self.sdist_path) as sdist:
            names = wheel.namelist() + sdist.getnames()
        forbidden = {".git", ".venv", ".devdeps", ".audit-evidence", "__pycache__", ".env"}
        for name in names:
            path = Path(name)
            self.assertFalse(forbidden.intersection(path.parts), name)
            self.assertNotIn(path.suffix, {".pyc", ".log", ".tmp", ".bak"}, name)
            self.assertFalse(path.name.startswith("task") and "verification" in path.name, name)

    def test_no_typing_marker_while_mypy_reports_errors(self) -> None:
        # D8: py.typed tells type checkers the annotations are complete; they are not yet
        # (mypy reports errors in the engine). Add it back with mypy in CI.
        with zipfile.ZipFile(self.whl_path) as wheel, tarfile.open(self.sdist_path) as sdist:
            self.assertFalse([n for n in wheel.namelist() if n.endswith("py.typed")])
            self.assertFalse([n for n in sdist.getnames() if n.endswith("py.typed")])

    def test_wheel_contains_required_package_modules(self) -> None:
        with zipfile.ZipFile(self.whl_path) as z:
            names = set(z.namelist())

        required_modules = [
            "helm_valuetrace/__init__.py",
            "helm_valuetrace/cli.py",
            "helm_valuetrace/core.py",
            "helm_valuetrace/models.py",
            "helm_valuetrace/subcharts.py",
            "helm_valuetrace/parsers/__init__.py",
            "helm_valuetrace/parsers/chart_loader.py",
            "helm_valuetrace/parsers/set_parser.py",
            "helm_valuetrace/analysis/__init__.py",
            "helm_valuetrace/analysis/schema.py",
            "helm_valuetrace/analysis/secrets.py",
            "helm_valuetrace/analysis/templates.py",
            "helm_valuetrace/output/__init__.py",
            "helm_valuetrace/output/explain.py",
        ]
        for mod in required_modules:
            self.assertIn(mod, names, f"Missing {mod} in wheel")

        # The Helm plugin files work only next to the source tree, so pip must not install them.
        data = f"helm_valuetrace-{__version__}.data/data/"
        outside_share = [
            n for n in names if n.startswith(data) and not n.startswith(data + "share/")
        ]
        self.assertEqual(outside_share, [])

    def test_sdist_contains_required_source_files(self) -> None:
        with tarfile.open(self.sdist_path, "r:gz") as tar:
            names = set(tar.getnames())

        required_suffixes = [
            "plugin.yaml",
            "pyproject.toml",
            "requirements.txt",
            "README.md",
            "LICENSE",
            "bin/valuetrace",
            "scripts/install.sh",
            "scripts/vt-launcher.sh",
            "scripts/install_state.py",
            "install-local.sh",
            "uninstall-local.sh",
            "src/helm_valuetrace/__init__.py",
            "src/helm_valuetrace/parsers/set_parser.py",
            "src/helm_valuetrace/parsers/chart_loader.py",
            "src/helm_valuetrace/analysis/schema.py",
            "src/helm_valuetrace/output/explain.py",
        ]
        for req in required_suffixes:
            found = any(name.endswith(req) for name in names)
            self.assertTrue(found, f"Missing {req} in sdist")

    def run_app(self, venv_dir: Path, command: list[str], cwd: str) -> str:
        done = subprocess.run(
            [str(venv_dir / "bin" / command[0]), *command[1:]],
            capture_output=True,
            text=True,
            check=False,
            timeout=180,
            env=clean_runtime_env(),
            cwd=cwd,
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout

    @_NEEDS_NETWORK
    def test_clean_wheel_installation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="valuetrace-venv-") as tmpdir:
            venv_dir = Path(tmpdir)
            subprocess.run(
                [sys.executable, "-m", "venv", str(venv_dir)],
                check=True,
                timeout=60,
            )

            pip_bin = venv_dir / "bin" / "pip"
            py_bin = venv_dir / "bin" / "python"
            install_res = subprocess.run(
                [
                    str(pip_bin),
                    "install",
                    "--force-reinstall",
                    str(self.whl_path),
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=180,
                env=clean_runtime_env(),
                cwd=tmpdir,
            )
            self.assertEqual(install_res.returncode, 0, install_res.stderr)

            import_res = subprocess.run(
                [
                    str(py_bin),
                    "-c",
                    "import helm_valuetrace; print(helm_valuetrace.__version__); "
                    "print(helm_valuetrace.__file__)",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=180,
                env=clean_runtime_env(),
                cwd=tmpdir,
            )
            self.assertEqual(import_res.returncode, 0)
            version, installed_path = import_res.stdout.strip().splitlines()
            self.assertEqual(version, __version__)
            self.assertTrue(Path(installed_path).resolve().is_relative_to(venv_dir.resolve()))

            cli_bin = venv_dir / "bin" / "helm-valuetrace"
            cli_res = subprocess.run(
                [str(cli_bin), "--version"],
                capture_output=True,
                text=True,
                check=False,
                timeout=180,
                env=clean_runtime_env(),
                cwd=tmpdir,
            )
            self.assertEqual(cli_res.returncode, 0, cli_res.stderr)
            self.assertIn(__version__, cli_res.stdout)

            # The same install opens the terminal app: `vt` finds its engine and its demo.
            demo = next(venv_dir.glob("lib/python*/site-packages/valuetrace_tui/demo/shop"))
            for command in (["vt", "--check"], ["valuetrace-tui", "--check"]):
                self.run_app(venv_dir, command, tmpdir)
            report = ["vt", str(demo), "-f", str(demo / "prod.yaml"), "--report", "--no-session"]
            self.assertIn("image.tag", self.run_app(venv_dir, report, tmpdir))

            installed_example = venv_dir / "share/helm-valuetrace/examples/investigation"
            self.assertTrue((installed_example / "chart/Chart.yaml").is_file())
            trace = subprocess.run(
                [
                    str(cli_bin),
                    "./chart",
                    "-f",
                    "before.yaml",
                    "--output",
                    "json",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
                env=clean_runtime_env(),
                cwd=installed_example,
            )
            self.assertEqual(trace.returncode, 0, trace.stderr)
            self.assertIn("values", json.loads(trace.stdout))
            if shutil.which("helm"):
                render = subprocess.run(
                    [str(cli_bin), "render-check", "./chart", "-f", "before.yaml", "-o", "json"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=60,
                    env=clean_runtime_env(),
                    cwd=installed_example,
                )
                self.assertEqual(render.returncode, 0, render.stderr)
                self.assertIn("NO_DIFFERENCES_OBSERVED", render.stdout)

    @_NEEDS_NETWORK
    def test_clean_sdist_installation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="valuetrace-venv-") as tmpdir:
            venv_dir = Path(tmpdir)
            subprocess.run(
                [sys.executable, "-m", "venv", str(venv_dir)],
                check=True,
                timeout=60,
            )

            pip_bin = venv_dir / "bin" / "pip"
            py_bin = venv_dir / "bin" / "python"
            install_res = subprocess.run(
                [
                    str(pip_bin),
                    "install",
                    str(self.sdist_path),
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=180,
                env=clean_runtime_env(),
                cwd=tmpdir,
            )
            self.assertEqual(install_res.returncode, 0, install_res.stderr)

            import_res = subprocess.run(
                [
                    str(py_bin),
                    "-c",
                    "import helm_valuetrace; print(helm_valuetrace.__version__); "
                    "print(helm_valuetrace.__file__)",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=180,
                env=clean_runtime_env(),
                cwd=tmpdir,
            )
            self.assertEqual(import_res.returncode, 0)
            version, installed_path = import_res.stdout.strip().splitlines()
            self.assertEqual(version, __version__)
            self.assertTrue(Path(installed_path).resolve().is_relative_to(venv_dir.resolve()))

    @_NEEDS_NETWORK
    def test_helm_plugin_runtime_from_sdist(self) -> None:
        """Verify the Helm plugin installs and runs from the built sdist artifact."""
        helm_check = subprocess.run(
            ["helm", "version", "--short"],
            capture_output=True,
            timeout=5,
            check=False,
        )
        if helm_check.returncode != 0:
            self.skipTest("helm binary not available")

        with tempfile.TemporaryDirectory(prefix="valuetrace-helm-") as tmpdir:
            tmp = Path(tmpdir)
            with tarfile.open(self.sdist_path, "r:gz") as t:
                if hasattr(tarfile, "data_filter"):
                    t.extractall(tmp, filter="data")
                else:
                    t.extractall(tmp)

            extracted = next(
                p for p in tmp.iterdir() if p.is_dir() and (p / "plugin.yaml").is_file()
            )
            helm_home = tmp / "helm"
            helm_home.mkdir()

            env = dict(
                clean_runtime_env(),
                HELM_DATA_HOME=str(helm_home),
                HELM_CONFIG_HOME=str(helm_home),
                HELM_CACHE_HOME=str(helm_home),
                HELM_PLUGINS=str(helm_home / "plugins"),
                PYTHON_BIN=sys.executable,
            )

            p_inst = subprocess.run(
                ["helm", "plugin", "install", str(extracted)],
                capture_output=True,
                text=True,
                check=False,
                timeout=180,
                env=env,
            )
            self.assertEqual(p_inst.returncode, 0, f"helm plugin install failed: {p_inst.stderr}")

            discovery = subprocess.run(
                ["helm", "plugin", "list"],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
                env=env,
                cwd=tmpdir,
            )
            self.assertEqual(discovery.returncode, 0, discovery.stderr)
            self.assertIn("valuetrace", discovery.stdout)

            p_ver = subprocess.run(
                ["helm", "valuetrace", "--version"],
                capture_output=True,
                text=True,
                check=False,
                timeout=180,
                env=env,
            )
            self.assertEqual(p_ver.returncode, 0)
            self.assertIn(__version__, p_ver.stdout)

            basic_chart = REPO_ROOT / "tests" / "fixtures" / "_explain_test_chart"
            p_trace = subprocess.run(
                ["helm", "valuetrace", str(basic_chart), "-o", "json", "--no-redact"],
                capture_output=True,
                text=True,
                check=False,
                timeout=180,
                env=env,
            )
            self.assertEqual(p_trace.returncode, 0)
            import json

            doc = json.loads(p_trace.stdout)
            self.assertIn("values", doc)
            keys = {r["key"] for r in doc["values"]}
            self.assertIn("replicaCount", keys)

            packaged_example = extracted / "examples/investigation"
            rendered = subprocess.run(
                [
                    "helm",
                    "valuetrace",
                    "render-check",
                    "./chart",
                    "-f",
                    "before.yaml",
                    "-o",
                    "json",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
                env=env,
                cwd=packaged_example,
            )
            self.assertEqual(rendered.returncode, 0, rendered.stderr)
            self.assertIn("NO_DIFFERENCES_OBSERVED", rendered.stdout)
            uninstall = subprocess.run(
                ["helm", "plugin", "uninstall", "valuetrace"],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
                env=env,
                cwd=tmpdir,
            )
            self.assertEqual(uninstall.returncode, 0, uninstall.stderr)
            discovery = subprocess.run(
                ["helm", "plugin", "list"],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
                env=env,
                cwd=tmpdir,
            )
            self.assertEqual(discovery.returncode, 0, discovery.stderr)
            self.assertNotIn("valuetrace", discovery.stdout)

    # Ported from Line A.
    def test_release_excludes_internal_evidence_and_includes_coordination(self) -> None:
        """Internal audit paths and checkout-only harnesses must not ship to users."""
        with tarfile.open(self.sdist_path, "r:gz") as tar:
            source_names = {name.split("/", 1)[1] for name in tar.getnames() if "/" in name}
        with zipfile.ZipFile(self.whl_path) as wheel:
            wheel_names = set(wheel.namelist())
        for names in (source_names, wheel_names):
            self.assertFalse(any(name.startswith("docs/development/") for name in names))
            self.assertNotIn("docs/release-v0.2.0.md", names)  # Internal local release audit.
            self.assertFalse(
                any(name.startswith(("scripts/benchmark_", "scripts/simulate_")) for name in names)
            )
            # The GitHub pull-request integration was removed; nothing of it may ship.
            self.assertNotIn("action.yml", names)
            for removed in ("github_pr", "pr_reporting", "snapshot_analysis", "git_analysis"):
                self.assertFalse(any(f"helm_valuetrace/{removed}/" in name for name in names))
            self.assertFalse(any(name.startswith("github_action/") for name in names))


if __name__ == "__main__":
    unittest.main()
