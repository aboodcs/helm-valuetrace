"""Every command of the tools shown in README.md and docs/guide/ works on the built-in demo chart.

The commands are read from the documents themselves, so a changed document is tested as
it is. Placeholders (CHART, values-prod.yaml) are replaced by the demo chart and its file.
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

ROOT = Path(__file__).resolve().parents[2]
DEMO = ROOT / "tui" / "src" / "valuetrace_tui" / "demo" / "shop"
DOCUMENTS = [ROOT / "README.md", *sorted((ROOT / "docs" / "guide").glob("*.md"))]
PROGRAMS = ("helm-valuetrace ", "valuetrace-tui")  # the tools; setup and test commands are not run
PLACEHOLDERS = {"CHART": ".", "values-prod.yaml": "prod.yaml"}


def commands() -> list[tuple[str, str]]:
    found = []
    for document in DOCUMENTS:
        text = document.read_text(encoding="utf-8")
        for block in re.findall(r"```bash\n(.*?)```", text, flags=re.DOTALL):
            for line in block.splitlines():
                line = line.split("  #")[0].strip()
                if line.startswith(PROGRAMS):
                    found.append((document.relative_to(ROOT).as_posix(), line))
    return found


def expected_status(words: list[str]) -> int:
    if "--fail-on-changes" in words:
        return 5
    failing = ("--fail-on", "--fail-on-unused", "--strict-unknown")
    return 2 if any(word in words for word in failing) else 0


def is_interactive(words: list[str]) -> bool:
    quiet = ("--report", "--usage", "--where", "--check", "--version")
    return words[0] == "valuetrace-tui" and not any(word in words for word in quiet)


def test_the_documents_show_commands():
    shown = commands()
    assert len(shown) >= 20
    assert ("README.md", "helm-valuetrace . -f prod.yaml") in shown


@pytest.mark.parametrize("document, line", commands())
def test_command_works_on_the_demo(document, line):
    words = [PLACEHOLDERS.get(word, word) for word in shlex.split(line)]
    if is_interactive(words):
        pytest.skip("starts the terminal app: tested below and in test_pty.py")
    program = shutil.which(words[0])
    assert program, f"{words[0]} is not installed"
    done = subprocess.run(
        [program, *words[1:], *(["--no-session"] if words[0] == "valuetrace-tui" else [])],
        cwd=DEMO,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert done.returncode == expected_status(words), f"{document}: {line}\n{done.stderr}"
    assert "Traceback" not in done.stdout + done.stderr
    assert done.stdout.strip()


def test_the_terminal_app_of_the_quickstart_opens_and_quits(tmp_path):
    sys.path.insert(0, str(Path(__file__).parent))
    from test_pty import Terminal

    line = next(
        line for doc, line in commands() if doc == "README.md" and is_interactive(shlex.split(line))
    )
    words = shlex.split(line)
    env = dict(os.environ, TERM="xterm-256color", XDG_CONFIG_HOME=str(tmp_path))
    old = Path.cwd()
    os.chdir(DEMO)
    try:
        term = Terminal([shutil.which(words[0]) or words[0], *words[1:]], env)
    finally:
        os.chdir(old)
    try:
        # A first run shows the welcome box after the first frame; it takes the next key,
        # so wait for it before pressing anything (else it would swallow the q).
        for _ in range(40):
            term.pump(0.5)
            if "welcome" in term.text():
                break
        assert "shop 1.0.0" in term.text() and "1 Values" in term.text()
        assert "welcome" in term.text()
        term.send("x", 0.5)
        assert "welcome" not in term.text()
        term.send("q", 0.5)
        assert term.wait_exit() == 0
    finally:
        term.kill()
