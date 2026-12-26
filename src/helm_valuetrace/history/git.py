"""Read-only access to a local Git repository.

Git is started with the user's own rights on a repository that may come from anybody, so
nothing in the repository's configuration may start a program or reach the network: no
hooks, no file-system monitor, no external diff, no signature check, no lazy fetch of a
partial clone. Nothing here writes to the repository, not even its index.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from helm_valuetrace.exceptions import ValueTraceError

MAX_BLOB_BYTES = 8 * 1024 * 1024
_SAFE_CONFIG = (
    "core.fsmonitor=false",
    "core.hooksPath=/dev/null",
    "log.showSignature=false",
    "protocol.allow=never",
)
# A caller such as a Git hook sets these for its own repository.
_REPOSITORY_VARIABLES = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
)
_FIELDS = "%H%x00%P%x00%aI%x00%aN%x00%s"


class GitError(ValueTraceError):
    """Git is missing, or this folder has no history to read."""


@dataclass(frozen=True)
class Commit:
    id: str
    parents: tuple[str, ...]  # among the commits that touch the files asked for
    date: str  # the author's date, ISO 8601
    author: str
    subject: str

    @property
    def short(self) -> str:
        return self.id[:7]


@dataclass(frozen=True)
class Entry:
    """One object of a commit's tree: a file or a folder. Links are already followed."""

    id: str
    kind: str  # "blob" | "tree"
    size: int


class Repository:
    """One repository, with two long-running ``git cat-file`` processes for its objects."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._processes: dict[str, subprocess.Popen[bytes]] = {}

    # ----- starting git ------------------------------------------------------
    @staticmethod
    def _command(folder: Path, *arguments: str) -> tuple[list[str], dict[str, str]]:
        program = shutil.which("git")
        # A relative PATH entry could pick up a file named git from a downloaded chart.
        if program is None or not Path(program).is_absolute():
            raise GitError("history reads Git commits, and git was not found. Install Git first")
        command = [program, "--no-pager", "-C", str(folder)]
        for setting in _SAFE_CONFIG:
            command += ["-c", setting]
        environment = {k: v for k, v in os.environ.items() if k not in _REPOSITORY_VARIABLES}
        environment.update(
            GIT_LITERAL_PATHSPECS="1",
            GIT_NO_LAZY_FETCH="1",
            GIT_OPTIONAL_LOCKS="0",
            GIT_TERMINAL_PROMPT="0",
            LC_ALL="C.UTF-8",
        )
        return [*command, *arguments], environment

    @classmethod
    def _run(cls, folder: Path, *arguments: str) -> subprocess.CompletedProcess[bytes]:
        command, environment = cls._command(folder, *arguments)
        if arguments[0] == "check-ignore":  # it takes plain paths and refuses the variable
            del environment["GIT_LITERAL_PATHSPECS"]
        return subprocess.run(
            command,
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
        )

    def _output(self, *arguments: str) -> str:
        done = self._run(self.root, *arguments)
        if done.returncode != 0:
            raise GitError(_first_line(done.stderr) or "git failed")
        return _text(done.stdout)

    @classmethod
    def containing(cls, folder: Path) -> Repository | None:
        """The repository that *folder* belongs to; None when there is none."""
        done = cls._run(folder, "rev-parse", "--show-toplevel")
        if done.returncode == 0:
            return cls(Path(_text(done.stdout).rstrip("\n")).resolve())
        reason = _first_line(done.stderr)
        if "dubious ownership" in reason:
            raise GitError(
                f"Git refuses to read {folder}: the repository belongs to another user. "
                "If you trust it, run the git config command that 'git status' shows there"
            )
        return None

    # ----- facts about the repository ----------------------------------------
    def head(self) -> str:
        done = self._run(self.root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
        if done.returncode != 0:
            raise GitError("This Git repository has no commits yet")
        return _text(done.stdout).strip()

    def branch(self) -> str:
        done = self._run(self.root, "symbolic-ref", "--short", "--quiet", "HEAD")
        return _text(done.stdout).strip()  # empty for a detached HEAD

    def is_shallow(self) -> bool:
        return self._output("rev-parse", "--is-shallow-repository").strip() == "true"

    def is_ignored(self, path: str) -> bool:
        return self._run(self.root, "check-ignore", "--quiet", "--", path).returncode == 0

    def tracked(self, path: str) -> list[str]:
        """The files below *path* that Git knows now."""
        return [name for name in self._output("ls-files", "-z", "--", path).split("\0") if name]

    def relative(self, path: Path) -> str | None:
        """*path* as Git names it, or None when it lies outside the repository."""
        try:
            inside = path.relative_to(self.root).as_posix()
        except ValueError:
            return None
        if "\n" in inside:
            raise GitError("history cannot read a path that contains a line break")
        return inside

    # ----- commits -----------------------------------------------------------
    def log(self, start: str, paths: list[str]) -> Iterator[Commit]:
        """Commits that touch *paths*, children before parents, read as they are needed.

        Git leaves out a merge that took these files unchanged from one side, and names as
        parents the nearest earlier commits that touch them.
        """
        command, environment = self._command(
            self.root,
            "log",
            "--topo-order",
            "--parents",
            "-z",
            "--no-color",
            "--no-show-signature",
            f"--format=tformat:{_FIELDS}",
            start,
            "--",
            *paths,
        )
        process = subprocess.Popen(
            command,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert process.stdout is not None
        try:
            fields: list[str] = []
            for field in _split_nul(process.stdout):
                fields.append(field)
                if len(fields) == 5:
                    commit, parents, date, author, subject = fields
                    fields = []
                    if date.endswith("Z"):  # Python 3.10 cannot read it
                        date = date[:-1] + "+00:00"
                    yield Commit(commit, tuple(parents.split()), date, author, subject)
            if process.wait() != 0:
                raise GitError("git log failed; run 'git fsck' to check the repository")
        finally:
            process.stdout.close()
            if process.poll() is None:
                process.kill()
            process.wait()

    def parents(self, commit: str) -> list[str]:
        """The real parents of one commit."""
        return self._output("rev-parse", f"{commit}^@").split()[-64:]

    def renames(self, parent: str, commit: str) -> dict[str, str]:
        """New name -> old name of the files that *commit* renamed."""
        text = self._output(
            "diff-tree",
            "-r",
            "-z",
            "--find-renames",
            "--diff-filter=R",
            "--name-status",
            "--no-ext-diff",
            "--no-textconv",
            parent,
            commit,
        )
        fields = text.split("\0")
        return {fields[i + 2]: fields[i + 1] for i in range(0, len(fields) - 2, 3)}

    # ----- objects -----------------------------------------------------------
    def _cat_file(self, mode: str, name: str) -> tuple[subprocess.Popen[bytes], bytes]:
        """Ask a running ``git cat-file`` for one object; returns it and its first line."""
        process = self._processes.get(mode)
        if process is None:
            command, environment = self._command(self.root, "cat-file", mode, "--follow-symlinks")
            process = self._processes[mode] = subprocess.Popen(
                command,
                env=environment,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        assert process.stdin is not None and process.stdout is not None
        try:
            process.stdin.write(name.encode("utf-8", "surrogateescape") + b"\n")
            process.stdin.flush()
        except BrokenPipeError:
            raise GitError("git stopped while reading the repository") from None
        line = process.stdout.readline()
        if not line:
            raise GitError("git stopped while reading the repository")
        return process, line

    def entry(self, commit: str, path: str) -> Entry | None:
        """The file or folder at *path* in *commit*; None when it is not there."""
        process, line = self._cat_file("--batch-check", f"{commit}:{path}")
        match = re.fullmatch(rb"([0-9a-f]{40,64}) (\w+) (\d+)\n", line)
        if match:
            return Entry(match[1].decode(), match[2].decode(), int(match[3]))
        special = re.fullmatch(rb"(symlink|dangling|loop|notdir) (\d+)\n", line)
        if special:  # a link to nowhere inside this commit; its target follows
            assert process.stdout is not None
            process.stdout.read(int(special[2]) + 1)
        return None

    def read(self, blob: str, size: int) -> bytes:
        if size > MAX_BLOB_BYTES:
            raise GitError(f"a file is larger than {MAX_BLOB_BYTES // 1024 // 1024} MB")
        process, line = self._cat_file("--batch", blob)
        match = re.fullmatch(rb"[0-9a-f]{40,64} \w+ (\d+)\n", line)
        if not match or int(match[1]) != size:
            raise GitError("a file is missing from this clone")
        assert process.stdout is not None
        return process.stdout.read(size + 1)[:size]

    def files(self, tree: str) -> list[tuple[str, str, str, int]]:
        """(mode, blob, path, size) of every file below a folder. Links are not followed."""
        found = []
        for line in self._output("ls-tree", "-r", "-l", "-z", "--full-tree", tree).split("\0"):
            head, tab, path = line.partition("\t")
            if tab:
                mode, kind, blob, size = head.split()
                if kind == "blob":  # not a submodule
                    found.append((mode, blob, path, int(size)))
        return found

    def close(self) -> None:
        for process in self._processes.values():
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    with contextlib.suppress(BrokenPipeError):
                        stream.close()
            process.kill()
            process.wait()
        self._processes.clear()

    def __enter__(self) -> Repository:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def _text(data: bytes) -> str:
    return data.decode("utf-8", "surrogateescape")


def _first_line(data: bytes) -> str:
    lines = _text(data).strip().splitlines()
    return lines[0].removeprefix("fatal: ") if lines else ""


def _split_nul(stream) -> Iterator[str]:
    pending = b""
    while chunk := stream.read1(65536):
        *complete, pending = (pending + chunk).split(b"\0")
        for field in complete:
            yield field.decode("utf-8", "replace")
