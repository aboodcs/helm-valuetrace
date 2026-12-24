"""`helm valuetrace tui` opens the terminal app from the Helm plugin, like k9s."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_extreme_ops import executable, installer_env, run_script

ROOT = Path(__file__).resolve().parents[1]

# CI installs the terminal app, so there these tests must run, never skip.
if os.environ.get("GITHUB_ACTIONS") != "true":
    pytest.importorskip("valuetrace_tui", reason="the terminal app is not installed")


def helm(env, *args, timeout=60):
    return subprocess.run(
        [str(Path(env["PATH"].split(":")[0]) / "helm"), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def test_helm_valuetrace_tui_opens_the_terminal_app_of_the_plugin(tmp_path):
    import valuetrace_tui

    import helm_valuetrace

    env, _, target = installer_env(tmp_path)
    installed = run_script("install-local.sh", env)
    assert installed.returncode == 0, installed.stderr
    assert (target / "src" / "valuetrace_tui" / "cli.py").is_file()
    assert (target / "requirements-tui.txt").is_file()

    version = helm(env, "valuetrace", "tui", "--version")
    assert version.returncode == 0, version.stderr
    assert f"valuetrace-tui {valuetrace_tui.__version__}" in version.stdout

    check = helm(env, "valuetrace", "tui", "--check")
    assert check.returncode == 0, check.stderr
    assert f"engine: helm-valuetrace {helm_valuetrace.__version__}" in check.stdout


def test_the_engine_commands_of_the_plugin_still_work(tmp_path):
    env, _, _ = installer_env(tmp_path)
    assert run_script("install-local.sh", env).returncode == 0
    chart = ROOT / "tui" / "src" / "valuetrace_tui" / "demo" / "shop"
    traced = helm(env, "valuetrace", str(chart), "-f", str(chart / "prod.yaml"))
    assert traced.returncode == 0, traced.stderr
    assert "prod.yaml:7" in traced.stdout


def repository_plugin(tmp_path):
    """The layout `helm plugin install <git URL>` gives: a full clone of the repository."""
    plugin = tmp_path / "plugin from a clone"
    (plugin / "bin").mkdir(parents=True)
    shutil.copy(ROOT / "bin" / "valuetrace", plugin / "bin" / "valuetrace")
    shutil.copytree(ROOT / "src" / "helm_valuetrace", plugin / "src" / "helm_valuetrace")
    tui = plugin / "tui" / "src" / "valuetrace_tui"
    shutil.copytree(ROOT / "tui" / "src" / "valuetrace_tui", tui)
    # Mark this copy, to prove the launcher runs the plugin's own terminal app.
    init = tui / "__init__.py"
    init.write_text(init.read_text().replace("__version__ = ", '__version__ = "plugin-copy" or '))
    (plugin / ".venv" / "bin").mkdir(parents=True)
    executable(plugin / ".venv" / "bin" / "python", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    return plugin


def launch(plugin, *args):
    return subprocess.run(
        ["sh", str(plugin / "bin" / "valuetrace"), *args],
        env=dict(os.environ, HELM_PLUGIN_DIR=str(plugin)),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_a_plugin_installed_from_the_git_repository_opens_its_terminal_app(tmp_path):
    plugin = repository_plugin(tmp_path)
    version = launch(plugin, "tui", "--version")
    assert version.returncode == 0, version.stderr
    assert version.stdout.strip() == "valuetrace-tui plugin-copy"
    engine = launch(plugin, "--version")
    assert engine.returncode == 0, engine.stderr


@pytest.mark.parametrize("variable", ["HELM3_BIN", "HELM4_BIN"])
def test_a_pipe_reaches_the_plugin_through_the_real_helm(tmp_path, variable):
    binary = os.environ.get(variable)
    if not binary:
        pytest.skip(f"{variable} is not set to a Helm binary")
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    plugin = repository_plugin(tmp_path).rename(plugins / "helm-valuetrace")
    shutil.copy(ROOT / "plugin.yaml", plugin / "plugin.yaml")
    chart = ROOT / "tui" / "src" / "valuetrace_tui" / "demo" / "shop"
    command = (
        f"{shlex.quote(binary)} valuetrace {shlex.quote(str(chart))}"
        " -f <(echo 'image: {tag: one}') -f <(echo 'image: {tag: two}')"
    )
    done = subprocess.run(
        ["bash", "-c", command],
        env={**os.environ, "HOME": str(tmp_path), "HELM_PLUGINS": str(plugins)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert re.search(r"^image\.tag +two +<pipe 2>:1 ", done.stdout, re.MULTILINE), done.stdout


def test_a_plugin_without_the_terminal_app_says_how_to_get_it(tmp_path):
    plugin = tmp_path / "plugin"
    (plugin / "bin").mkdir(parents=True)
    (plugin / "src").mkdir()
    shutil.copy(ROOT / "bin" / "valuetrace", plugin / "bin" / "valuetrace")
    shutil.copytree(ROOT / "src" / "helm_valuetrace", plugin / "src" / "helm_valuetrace")
    done = subprocess.run(
        ["sh", str(plugin / "bin" / "valuetrace"), "tui"],
        env=dict(os.environ, HELM_PLUGIN_DIR=str(plugin)),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 1
    assert "terminal app is not part of this plugin installation" in done.stderr
    assert "install-local.sh" in done.stderr


def test_the_dependency_hook_installs_the_terminal_app_requirements(tmp_path):
    log = tmp_path / "pip.log"
    fake_python = executable(
        tmp_path / "fake-python",
        f"#!{sys.executable}\n"
        "import os, pathlib, sys\n"
        'if sys.argv[1:3] == ["-m", "venv"]:\n'
        ' p = pathlib.Path(sys.argv[3]) / "bin" / "python"\n'
        " p.parent.mkdir(parents=True)\n"
        ' p.write_text("#!/bin/sh\\nif [ \\"$1\\" = -m ] && [ \\"$2\\" = pip ]; '
        f'then echo \\"$@\\" >> {shlex.quote(str(log))}; exit 0; fi\\nexec " + '
        f'{shlex.quote(sys.executable)!r} + " \\"$@\\"\\n")\n'
        " p.chmod(0o755)\n"
        "else: os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n",
    )
    plugin = tmp_path / "plugin"
    (plugin / "bin").mkdir(parents=True)
    (plugin / "bin" / "valuetrace").write_text("synthetic")
    (plugin / "requirements.txt").write_text("PyYAML\n")
    (plugin / "requirements-tui.txt").write_text("textual\n")
    done = run_script(
        "scripts/install.sh",
        dict(os.environ, HELM_PLUGIN_DIR=str(plugin), PYTHON_BIN=str(fake_python)),
    )
    assert done.returncode == 0, done.stderr
    calls = log.read_text().splitlines()
    assert any(call.endswith(f"-r {plugin}/requirements.txt") for call in calls), calls
    assert any(call.endswith(f"-r {plugin}/requirements-tui.txt") for call in calls), calls


def test_terminal_app_requirements_match_its_package():
    listed = [
        line.strip()
        for line in (ROOT / "requirements-tui.txt").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert listed
    package = (ROOT / "pyproject.toml").read_text()
    for requirement in listed:
        assert f'"{requirement}"' in package, requirement


def test_engine_help_lists_the_tui_command():
    done = subprocess.run(
        [sys.executable, "-m", "helm_valuetrace.cli", "--help"],
        env=dict(os.environ, PYTHONPATH=str(ROOT / "src")),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert re.search(r"^\s+tui \[CHART\]\s+\S", done.stdout, re.M), done.stdout
    assert "./tui" in done.stdout


def test_missing_terminal_app_dependencies_give_an_actionable_error(tmp_path):
    plugin = repository_plugin(tmp_path)
    # A Python without site-packages: textual cannot be imported, as with no plugin .venv.
    executable(plugin / ".venv" / "bin" / "python", f'#!/bin/sh\nexec "{sys.executable}" -S "$@"\n')
    done = launch(plugin, "tui", ".")
    assert done.returncode == 1
    assert "Traceback" not in done.stderr
    assert "ModuleNotFoundError" not in done.stderr
    assert "needs the Python package 'textual'" in done.stderr
    assert "install-local.sh" in done.stderr
    assert "helm plugin update valuetrace" in done.stderr


def test_git_install_documents_the_helm_4_verify_flag():
    readme = (ROOT / "README.md").read_text()
    command = "helm plugin install https://github.com/aboodcs/helm-valuetrace --verify=false"
    assert command in readme
    assert "Helm 3" in readme[readme.index(command) - 400 : readme.index(command) + 400]


MARKER = "# managed-by: helm-valuetrace"


def vt_env(tmp_path):
    env, bins, target = installer_env(tmp_path)
    folder = tmp_path / "user bin"
    env["VALUETRACE_BIN_DIR"] = str(folder)
    # No `vt` from this machine (a pip install, VirusTotal) may decide these tests.
    env["PATH"] = ":".join(p for p in env["PATH"].split(":") if p and not Path(p, "vt").exists())
    return env, bins, target, folder / "vt"


def run_vt(env, *args, cwd):
    return subprocess.run(
        [str(Path(env["VALUETRACE_BIN_DIR"]) / "vt"), *args],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_plugin_install_puts_a_vt_launcher_on_the_users_path(tmp_path):
    import valuetrace_tui

    env, _, _, vt = vt_env(tmp_path)
    installed = run_script("install-local.sh", env)
    assert installed.returncode == 0, installed.stderr
    assert vt.is_file() and os.access(vt, os.X_OK)
    assert MARKER in vt.read_text()
    elsewhere = tmp_path / "somewhere else"
    elsewhere.mkdir()
    version = run_vt(env, "--version", cwd=elsewhere)
    assert version.returncode == 0, version.stderr
    assert version.stdout.strip() == f"valuetrace-tui {valuetrace_tui.__version__}"


def test_vt_passes_every_argument_to_the_terminal_app(tmp_path):
    env, _, _, _ = vt_env(tmp_path)
    assert run_script("install-local.sh", env).returncode == 0
    chart = ROOT / "tui" / "src" / "valuetrace_tui" / "demo" / "shop"
    args = [str(chart), "-f", str(chart / "prod.yaml"), "--usage", "--no-session"]
    shortcut = run_vt(env, *args, cwd=tmp_path)
    full = helm(env, "valuetrace", "tui", *args)
    assert shortcut.returncode == full.returncode == 0, shortcut.stderr
    assert shortcut.stdout == full.stdout
    assert "used" in shortcut.stdout


def test_an_unrelated_vt_is_never_replaced_or_removed(tmp_path):
    env, _, _, vt = vt_env(tmp_path)
    vt.parent.mkdir()
    vt.write_text("#!/bin/sh\necho mine\n")
    installed = run_script("install-local.sh", env)
    assert installed.returncode == 0, installed.stderr
    assert vt.read_text() == "#!/bin/sh\necho mine\n"
    assert "not replacing" in installed.stdout + installed.stderr
    assert run_script("uninstall-local.sh", env).returncode == 0
    assert vt.read_text() == "#!/bin/sh\necho mine\n"


def test_reinstall_refreshes_the_launcher_and_uninstall_removes_it(tmp_path):
    env, _, _, vt = vt_env(tmp_path)
    assert run_script("install-local.sh", env).returncode == 0
    vt.write_text(f"#!/bin/sh\n{MARKER}\nexit 9\n")
    assert run_script("install-local.sh", env).returncode == 0
    assert "exit 9" not in vt.read_text()
    removed = run_script("uninstall-local.sh", env)
    assert removed.returncode == 0, removed.stderr
    assert not vt.exists()


def test_vt_left_behind_by_helm_plugin_uninstall_says_how_to_remove_it(tmp_path):
    import yaml

    # Helm deletes the plugin folder before a delete hook runs, so none is declared.
    assert "delete" not in yaml.safe_load((ROOT / "plugin.yaml").read_text())["platformHooks"]
    env, bins, _, vt = vt_env(tmp_path)
    assert run_script("install-local.sh", env).returncode == 0
    # As after `helm plugin uninstall valuetrace`: Helm no longer lists the plugin.
    executable(bins / "helm", '#!/bin/sh\nprintf "NAME VERSION\\n"\n')
    done = run_vt(env, cwd=tmp_path)
    assert done.returncode == 1
    assert "plugin is not installed" in done.stderr
    assert f'rm "{vt}"' in done.stderr


def test_pip_and_pipx_installs_get_vt_too():
    package = (ROOT / "pyproject.toml").read_text()
    assert 'vt = "valuetrace_tui.cli:main"' in package


def test_a_different_vt_on_path_is_left_alone_and_the_plugin_still_installs(tmp_path):
    env, _, _, vt = vt_env(tmp_path)
    elsewhere = tmp_path / "virustotal"
    elsewhere.mkdir()
    executable(elsewhere / "vt", "#!/bin/sh\necho virustotal\n")
    env["PATH"] = f"{env['PATH']}:{elsewhere}"  # anywhere on PATH counts
    installed = run_script("install-local.sh", env)
    assert installed.returncode == 0, installed.stderr
    assert not vt.exists()
    assert "perhaps VirusTotal" in installed.stderr
    assert (elsewhere / "vt").read_text() == "#!/bin/sh\necho virustotal\n"
    check = helm(env, "valuetrace", "tui", "--check")
    assert check.returncode == 0, check.stderr
    assert run_script("uninstall-local.sh", env).returncode == 0
    assert (elsewhere / "vt").read_text() == "#!/bin/sh\necho virustotal\n"


def test_a_vt_from_pip_install_of_the_terminal_app_is_named_correctly(tmp_path):
    env, _, _, vt = vt_env(tmp_path)
    pip_bin = tmp_path / "venv bin"
    pip_bin.mkdir()
    executable(pip_bin / "vt", "#!/usr/bin/python3\nfrom valuetrace_tui.cli import main\nmain()\n")
    env["PATH"] = f"{env['PATH']}:{pip_bin}"
    installed = run_script("install-local.sh", env)
    assert installed.returncode == 0, installed.stderr
    assert not vt.exists()
    assert "already opens the terminal app" in installed.stderr
    assert "VirusTotal" not in installed.stderr


def test_a_folder_not_on_path_gets_the_line_to_add_it(tmp_path):
    env, _, _, vt = vt_env(tmp_path)
    installed = run_script("install-local.sh", env)
    assert installed.returncode == 0, installed.stderr
    assert f'export PATH="{vt.parent}:$PATH"' in installed.stderr
    env["PATH"] = f"{vt.parent}:{env['PATH']}"
    again = run_script("install-local.sh", env)
    assert again.returncode == 0, again.stderr
    assert "not on your PATH" not in again.stderr
