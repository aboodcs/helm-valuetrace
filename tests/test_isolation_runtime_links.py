"""The bubblewrap launcher must reach a venv interpreter behind a symlinked base.

uv (and pyenv-style installs) create a venv whose ``bin/python`` names the base
interpreter through an alias directory, e.g. ``cpython-3.14-linux-x86_64-gnu``
-> ``cpython-3.14.3-linux-x86_64-gnu``. Only the resolved base is bound, so the
interpreter was absent inside the sandbox and every App/isolated analysis
failed closed with APP_ISOLATION_UNAVAILABLE on such a Python.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from helm_valuetrace.github_pr.app_preparation import PROFILE
from helm_valuetrace.github_pr.isolation_worker import _interpreter_links, command

BWRAP = Path("/usr/bin/bwrap")


def _venv_behind_alias(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A venv created through ``tmp/alias`` -> the real base prefix."""
    base = Path(sys.base_prefix).resolve()
    alias = tmp_path / "managed" / "cpython-alias"
    alias.parent.mkdir()
    alias.symlink_to(base, target_is_directory=True)
    interpreter = alias / Path(sys.executable).resolve().relative_to(base)
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").symlink_to(interpreter)
    version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    (venv / "pyvenv.cfg").write_text(
        f"home = {interpreter.parent}\ninclude-system-site-packages = false\nversion = {version}\n"
    )
    return base, alias, venv


def _options(runtime: Path, base: Path) -> dict:
    return {
        "control": {"profile": PROFILE},
        "runtime": str(runtime),
        "base_runtime": str(base),
        "package": str(Path(__file__).resolve().parents[1] / "src"),
        "temporary_bytes": 16 * 1024 * 1024,
    }


def test_alias_link_outside_bound_trees_is_recreated(tmp_path: Path) -> None:
    base, alias, venv = _venv_behind_alias(tmp_path)

    links = _interpreter_links(_options(venv, base))

    # The venv's own bin/python is inside the bound runtime: not repeated.
    assert links == ["--symlink", str(base), str(alias)]


def test_plain_runtime_adds_nothing_and_keeps_argv_unchanged() -> None:
    options = _options(Path("/approved/runtime"), Path("/usr")) | {"package": "/approved/sdk"}

    assert _interpreter_links(options) == []
    argv = command(options)
    assert "--symlink" not in argv
    assert not any("/home" in arg for arg in argv)


def test_symlink_loop_is_refused(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    (runtime / "bin").mkdir(parents=True)
    (tmp_path / "a").symlink_to(tmp_path / "b")
    (tmp_path / "b").symlink_to(tmp_path / "a")
    (runtime / "bin" / "python").symlink_to(tmp_path / "a")

    with pytest.raises(ValueError, match="RUNTIME_SYMLINK_LOOP"):
        _interpreter_links(_options(runtime, Path("/usr")))


@pytest.mark.skipif(not BWRAP.exists(), reason="bubblewrap is not installed")
def test_interpreter_behind_alias_runs_inside_the_sandbox(tmp_path: Path) -> None:
    base, _alias, venv = _venv_behind_alias(tmp_path)
    argv = command(_options(venv, base))
    expected = tuple(sys.version_info[:2])
    probe = f"import sys; print(sys.version_info[:2] == {expected!r}, sys.prefix)"

    result = subprocess.run(
        [*argv[:-1], probe], capture_output=True, text=True, timeout=30, check=False
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["True", "/runtime"]
    # Same sandbox flags as always: no network share, no host home bind added.
    assert "--unshare-all" in argv and "--share-net" not in argv
    assert not any(arg == str(Path.home()) for arg in argv)
