"""Deterministic disposable Git repositories; never mutate the project repository."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path


class LocalGitFixture:
    def __init__(self, root: Path, object_format="sha1", bare=False):
        self.root = root
        root.mkdir()
        self.env = {
            "PATH": os.defpath,
            "LANG": "C",
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            "GIT_AUTHOR_DATE": "2020-01-01T00:00:00+0000",
            "GIT_COMMITTER_DATE": "2020-01-01T00:00:00+0000",
        }
        args = ["init", "--quiet", "--template=", "--object-format=" + object_format]
        if bare:
            args.append("--bare")
        self.git(*args)
        self.object_format = object_format
        self.git_dir = root if bare else root / ".git"

    def git(self, *args, data=None):
        command = [
            "/usr/bin/git",
            "--no-pager",
            "-C",
            str(self.root),
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "commit.gpgSign=false",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.autocrlf=false",
            *args,
        ]
        completed = subprocess.run(
            command, input=data, env=self.env, capture_output=True, check=True, timeout=10
        )
        return completed.stdout.decode("utf-8").strip()

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
        return path

    def chart(self, path="charts/app", values="replicas: 1\noptional: null\nports: [80,443]\n"):
        self.write(path + "/Chart.yaml", "apiVersion: v2\nname: app\nversion: 1.0.0\n")
        self.write(path + "/values.yaml", values)

    def commit(self, message="fixture"):
        self.git("add", ".")
        self.git("commit", "--quiet", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def object(self, kind, data):
        return self.git("hash-object", "-w", "--stdin", "-t", kind, "--literally", data=data)

    def tree(self, entries):
        data = b"".join(
            mode + b" " + name + b"\0" + bytes.fromhex(oid) for mode, name, oid in entries
        )
        return self.object("tree", data)

    def raw_commit(self, tree):
        return self.object(
            "commit",
            (
                f"tree {tree}\nauthor Fixture <fixture@example.invalid> 1577836800 +0000\n"
                "committer Fixture <fixture@example.invalid> 1577836800 +0000\n\nfixture\n"
            ).encode(),
        )

    def fingerprint(self):
        return {
            str(path.relative_to(self.root)): (
                path.lstat().st_mode,
                str(path.readlink())
                if path.is_symlink()
                else hashlib.sha256(path.read_bytes()).hexdigest(),
            )
            for path in self.root.rglob("*")
            if path.is_file() or path.is_symlink()
        }
