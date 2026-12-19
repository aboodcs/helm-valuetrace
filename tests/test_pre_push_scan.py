"""scripts/pre_push_scan.py stops pushes to other remotes and pushes that carry secrets."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCAN = ROOT / "scripts" / "pre_push_scan.py"
ALLOWED = "https://github.com/example/allowed-repo.git"
ZERO = "0" * 40
# Built at run time, so this file itself never contains a token-shaped text.
FAKE_TOKEN = "gh" + "p_" + "A1b2C3d4" * 4 + "EfGh"
# The allow-list comes from the test clone's own config only, never the user's.
HERMETIC = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def git(repo: Path, *args: str) -> str:
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@example.invalid",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@example.invalid",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
    )
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, env=env
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    (path / "README.md").write_text("hello\n")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "first")
    git(path, "config", "--add", "valuetrace.allowedRemote", "example/allowed-repo")
    git(path, "config", "--add", "valuetrace.allowedRemote", "Example/Second-Repo")
    return path


def commit(repo: Path, name: str, text: str) -> str:
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"add {name}")
    return git(repo, "rev-parse", "HEAD")


def scan(repo: Path, url: str, sha: str, **env: str):
    refs = f"refs/heads/main {sha} refs/heads/day2/x {ZERO}\n"
    return subprocess.run(
        [sys.executable, str(SCAN), "origin", url],
        input=refs,
        cwd=repo,
        capture_output=True,
        text=True,
        env={**os.environ, **HERMETIC, **env},
        check=False,
    )


def test_a_clean_push_to_an_allowed_remote_passes(repo):
    sha = commit(repo, "docs/a.md", "nothing secret here\n")
    done = scan(repo, ALLOWED, sha)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/example/other-repo.git",
        "git@github.com:example/other-repo.git",
        "https://gitlab.com/example/allowed-repo.git",
        "/some/local/folder",
    ],
)
def test_a_push_to_any_other_remote_is_stopped(repo, url):
    done = scan(repo, url, git(repo, "rev-parse", "HEAD"))
    assert done.returncode == 1
    assert "refused" in done.stderr


def test_a_second_allowed_remote_passes_in_ssh_form(repo):
    url = "git@github.com:example/second-repo.git"
    assert scan(repo, url, git(repo, "rev-parse", "HEAD")).returncode == 0


def test_with_no_allow_list_every_remote_is_stopped(repo):
    git(repo, "config", "--unset-all", "valuetrace.allowedRemote")
    done = scan(repo, ALLOWED, git(repo, "rev-parse", "HEAD"))
    assert done.returncode == 1
    assert "no remote is allowed yet" in done.stderr


def test_a_seeded_secret_is_found_and_never_printed(repo):
    sha = commit(repo, "config/settings.py", f"TOKEN = '{FAKE_TOKEN}'\n")
    done = scan(repo, ALLOWED, sha)
    assert done.returncode == 1
    assert "config/settings.py:1: looks like a GitHub token" in done.stderr
    assert FAKE_TOKEN not in done.stderr + done.stdout


@pytest.mark.parametrize("name", [".env", "deploy/id_rsa", "keys/server.pem", "data/app.sqlite3"])
def test_a_private_file_name_is_stopped(repo, name):
    sha = commit(repo, name, "x\n")
    done = scan(repo, ALLOWED, sha)
    assert done.returncode == 1 and "a file with a private name" in done.stderr


def test_an_example_env_file_is_fine(repo):
    assert scan(repo, ALLOWED, commit(repo, ".env.example", "KEY=\n")).returncode == 0


def test_the_owner_override_lets_it_through_but_still_reports(repo):
    sha = commit(repo, "a.txt", f"{FAKE_TOKEN}\n")
    done = scan(repo, "https://github.com/someone/else.git", sha, VT_ALLOW_PROTECTED="1")
    assert done.returncode == 0
    assert "refused" in done.stderr and "GitHub token" in done.stderr


def test_the_hook_installer_installs_a_working_hook(repo):
    scripts = repo / "scripts"
    scripts.mkdir()
    for name in ("pre_push_scan.py", "install_hooks.sh"):
        (scripts / name).write_bytes((ROOT / "scripts" / name).read_bytes())
    subprocess.run(["sh", "scripts/install_hooks.sh"], cwd=repo, check=True, capture_output=True)
    hook = repo / ".git" / "hooks" / "pre-push"
    assert os.access(hook, os.X_OK)
    refs = f"refs/heads/main {git(repo, 'rev-parse', 'HEAD')} refs/heads/main {ZERO}\n"
    done = subprocess.run(
        [str(hook), "origin", "https://github.com/example/other-repo.git"],
        input=refs, cwd=repo, capture_output=True, text=True, check=False,
        env={**os.environ, **HERMETIC},
    )  # fmt: skip
    assert done.returncode == 1 and "refused" in done.stderr


def test_a_remote_commit_this_clone_never_fetched_is_no_crash(repo):
    sha = commit(repo, "config/settings.py", f"TOKEN = '{FAKE_TOKEN}'\n")
    refs = f"refs/heads/main {sha} refs/heads/main {'1' * 40}\n"
    done = subprocess.run(
        [sys.executable, str(SCAN), "origin", ALLOWED],
        input=refs, cwd=repo, capture_output=True, text=True, check=False,
        env={**os.environ, **HERMETIC},
    )  # fmt: skip
    assert "Traceback" not in done.stderr
    assert done.returncode == 1 and "GitHub token" in done.stderr
