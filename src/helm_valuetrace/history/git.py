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
    "log.mailmap=false",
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
_FIELDS = "%H%x00%P%x00%cI%x00%an%x00%s"
TIMEOUT = 120  # seconds for one short command; reading the log is not limited


class GitError(ValueTraceError):
    """Git is missing, or this folder has no history to read."""


@dataclass(frozen=True)
class Commit:
    id: str
    parents: tuple[str, ...]  # among the commits that touch the files asked for
    date: str  # when it was committed here (a rebase or squash merge renews it), ISO 8601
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
        self._partial: bool | None = None
        self._merges: dict[str, list[str]] | None = None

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
            GIT_ALLOW_PROTOCOL="none",  # unlike the setting, a repository cannot undo it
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
        try:
            return subprocess.run(
                command,
                env=environment,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=False,
                timeout=TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            raise GitError(f"git gave no answer for {TIMEOUT} seconds") from None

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

    def tracked(self, path: str) -> list[tuple[str, str]]:
        """(mode, name) of the files at or below *path* that Git knows now."""
        lines = self._output("ls-files", "--stage", "-z", "--", path).split("\0")
        return [(line[:6], line.partition("\t")[2]) for line in lines if line]

    def is_partial(self) -> bool:
        """A clone that leaves out old files until somebody needs them (--filter)."""
        if self._partial is None:
            wanted = r"^remote\..*\.(promisor|partialclonefilter)$"
            done = self._run(self.root, "config", "--get-regexp", wanted)
            self._partial = done.returncode == 0
        return self._partial

    def filtered(self, paths: list[str]) -> list[str]:
        """The files that Git rewrites on the way in or out (git-crypt, LFS and the like)."""
        fields = self._output("check-attr", "-z", "filter", "--", *paths).split("\0")
        groups = zip(fields[::3], fields[2::3], strict=False)
        return [name for name, value in groups if value not in ("unspecified", "unset")]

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
        """Commits that touch *paths* (none: every commit), children before parents.

        They are read as they are needed. Git leaves out a merge that took these files
        unchanged from one side, and names as parents the nearest earlier commits that touch them.
        """
        command, environment = self._command(
            self.root,
            "log",
            "--topo-order",
            "--parents",
            "-z",
            "--no-color",
            "--no-show-signature",
            "--encoding=UTF-8",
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

    def merge_sides(self, commit: str) -> int:
        """How many sides a commit joins; 0 when it is no merge."""
        if self._merges is None:
            lines = self._output("rev-list", "--merges", "--parents", "HEAD").splitlines()
            self._merges = {line.split()[0]: line.split()[1:] for line in lines}
        return len(self._merges.get(commit, ()))

    def parents(self, commit: str) -> list[str]:
        """The real parents of one commit."""
        if self._merges and commit in self._merges:
            return self._merges[commit]
        return self._output("rev-parse", f"{commit}^@").split()

    def order(self, start: str, wanted: set[str]) -> dict[str, int]:
        """The place of each wanted commit in the history of *start*, newest first."""
        found = {}
        for position, commit in enumerate(self.log(start, [])):
            if commit.id in wanted:
                found[commit.id] = position
                if len(found) == len(wanted):
                    break
        return found

    def renames(self, parent: str, commit: str | None) -> dict[str, str]:
        """New name -> old name of the files that *commit* renamed; None: what is staged."""
        command = ["diff-index", "--cached"] if commit is None else ["diff-tree"]
        text = self._output(
            *command,
            "-r",
            "-z",
            "--find-renames",
            "-l0",
            "--diff-filter=R",
            "--name-status",
            "--no-ext-diff",
            "--no-textconv",
            parent,
            *([commit] if commit is not None else []),
        )
        fields = text.split("\0")
        pairs = [(fields[i + 2], fields[i + 1]) for i in range(0, len(fields) - 2, 3)]
        return {new: old for new, old in pairs if "\n" not in old}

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
            line = process.stdout.readline()
        except BrokenPipeError:
            line = b""
        if not line:
            self._processes.pop(mode)
            process.kill()
            process.wait()
            raise GitError(self._incomplete())
        return process, line

    def _incomplete(self) -> str:
        if self.is_partial():
            return (
                "this is a partial clone (--filter), and the old files are not in it. "
                "Make a full clone, or fetch them with 'git fetch --refetch --no-filter'"
            )
        return "git stopped while reading the repository; 'git fsck' says what is wrong"

    def entry(self, commit: str, path: str) -> Entry | None:
        """The file or folder at *path* in *commit*; None when it is not there."""
        if "\n" in path:
            return None  # one line is one question
        process, line = self._cat_file("--batch-check", f"{commit}:{path}")
        match = re.fullmatch(rb"([0-9a-f]{40,64}) (\w+) (\d+)\n", line)
        if match:
            return Entry(match[1].decode(), match[2].decode(), int(match[3]))
        special = re.fullmatch(rb"(symlink|dangling|loop|notdir) (\d+)\n", line)
        if special:  # a link to nowhere inside this commit; its target follows
            assert process.stdout is not None
            process.stdout.read(int(special[2]) + 1)
        elif self.is_partial() and self._output("ls-tree", commit, "--", path):
            raise GitError(self._incomplete())  # it is there, but its content is not
        return None

    def read(self, entry: Entry) -> bytes:
        if entry.size > MAX_BLOB_BYTES:
            raise GitError(f"a file is larger than {MAX_BLOB_BYTES // 1024 // 1024} MB")
        process, line = self._cat_file("--batch", entry.id)
        match = re.fullmatch(rb"[0-9a-f]{40,64} \w+ (\d+)\n", line)
        if not match or int(match[1]) != entry.size:
            raise GitError(self._incomplete())
        assert process.stdout is not None
        return process.stdout.read(entry.size + 1)[: entry.size]

    def files(self, tree: str) -> list[tuple[str, Entry, str]]:
        """(mode, file, path) of every file below a folder. Links are not followed."""
        found = []
        for line in self._output("ls-tree", "-r", "-l", "-z", "--full-tree", tree).split("\0"):
            head, tab, path = line.partition("\t")
            if tab:
                mode, kind, blob, size = head.split()
                if kind == "blob":  # not a submodule
                    found.append((mode, Entry(blob, kind, int(size)), path))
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
