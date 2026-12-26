"""README.md and docs/guide/ tell the truth.

Every command they show is run on the built-in demo, and every output in the README is compared
with what the command prints, letter by letter. The commands are read from the documents
themselves, so a changed document is tested as it is.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from valuetrace_tui.core import demo

ROOT = Path(__file__).resolve().parents[2]
README = ROOT / "README.md"
DOCUMENTS = [README, *sorted((ROOT / "docs" / "guide").glob("*.md"))]
PROGRAMS = ("helm-valuetrace", "valuetrace-tui", "vt")  # setup and test commands are not run
PLACEHOLDERS = {
    "CHART": ".",
    "./chart": ".",
    "values-prod.yaml": "prod.yaml",
    "values.yaml": "prod.yaml",
    "KEY": "replicaCount",
}


def commands() -> list[tuple[str, str]]:
    """The commands in code blocks and in tables."""
    found = []
    for document in DOCUMENTS:
        text = document.read_text(encoding="utf-8")
        lines = [
            line.split("  #")[0].strip()
            for block in re.findall(r"```bash\n(.*?)```", text, flags=re.DOTALL)
            for line in block.splitlines()
        ]
        if document == README:
            lines += re.findall(r"^\|[^|]+\| `([^`]+)` \|$", text, flags=re.MULTILINE)
        found += [
            (document.relative_to(ROOT).as_posix(), line)
            for line in lines
            if line.split(" ")[0] in PROGRAMS
        ]
    return found


def transcripts() -> list[tuple[str, str]]:
    """(command, output) for every example in the README that shows its output."""
    text = README.read_text(encoding="utf-8")
    blocks = re.findall(r"```console\n\$ (.*?)\n(.*?)```", text, flags=re.DOTALL)
    return [(command, output) for command, output in blocks]


def expected_status(words: list[str]) -> int:
    if "--fail-on-changes" in words:
        return 5
    failing = ("--fail-on", "--fail-on-unused", "--strict-unknown")
    return 2 if any(word in words for word in failing) else 0


def is_interactive(words: list[str]) -> bool:
    quiet = ("--report", "--usage", "--where", "--check", "--version", "history")
    return words[0] in ("valuetrace-tui", "vt") and not any(word in words for word in quiet)


@pytest.fixture(scope="module")
def shop(tmp_path_factory) -> Path:
    return demo.build(tmp_path_factory.mktemp("readme") / "shop")


def test_the_documents_show_commands():
    shown = commands()
    assert len(shown) >= 30
    assert ("README.md", "vt history KEY CHART -f values-prod.yaml") in shown
    assert len(transcripts()) >= 4


@pytest.mark.parametrize("document, line", commands())
def test_command_works_on_the_demo(document, line, shop):
    words = [PLACEHOLDERS.get(word, word) for word in shlex.split(line)]
    if is_interactive(words):
        pytest.skip("starts the terminal app: tested below and in test_pty.py")
    program = shutil.which(words[0])
    assert program, f"{words[0]} is not installed"
    app = words[0] != "helm-valuetrace" and not {"demo", "history"} & set(words)
    done = subprocess.run(
        [program, *words[1:], *(["--no-session"] if app else [])],
        cwd=shop,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert done.returncode == expected_status(words), f"{document}: {line}\n{done.stderr}"
    assert "Traceback" not in done.stdout + done.stderr
    assert done.stdout.strip()


@pytest.mark.parametrize("command, output", transcripts(), ids=[c for c, _ in transcripts()])
def test_the_readme_shows_what_the_command_prints(command, output, tmp_path):
    done = subprocess.run(
        ["sh", "-c", command],
        cwd=tmp_path,  # they work in any folder
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert done.stdout == output, done.stderr


def test_the_first_command_of_the_readme_opens_the_case(tmp_path):
    """``uvx --from helm-valuetrace vt demo``, without the part that installs it."""
    sys.path.insert(0, str(Path(__file__).parent))
    from test_pty import Terminal

    first = re.search(r"```bash\n(.*?)\n", README.read_text(encoding="utf-8")).group(1)
    launcher, _, words = first.partition(" vt ")
    assert launcher == "uvx --from helm-valuetrace"
    temporary = tmp_path / "tmp"
    temporary.mkdir()
    env = dict(
        os.environ, TERM="xterm-256color", XDG_CONFIG_HOME=str(tmp_path), TMPDIR=str(temporary)
    )
    term = Terminal([shutil.which("vt") or "vt", *words.split()], env)
    try:
        for _ in range(60):
            term.pump(0.5)
            if "the case" in term.text():
                break
        assert "git blame says it was Lina" in term.text()
        term.send("5", 0.5)
        for _ in range(40):
            if "replicaCount  5 -> 2" in term.text():
                break
            term.pump(0.5)
        assert re.search(r"Omar +replicaCount  5 -> 2", term.text())
        term.send("q", 0.5)
        assert term.wait_exit() == 0
    finally:
        term.kill()
    assert list(temporary.glob("valuetrace-demo-*")) == []  # nothing stays behind
    assert not (tmp_path / "valuetrace-tui").exists()
