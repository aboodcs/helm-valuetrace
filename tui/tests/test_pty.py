"""Launch the real ``valuetrace-tui`` command in a pseudo-terminal (skipped without pyte)."""

from __future__ import annotations

import fcntl
import os
import pty
import select
import shutil
import signal
import struct
import sys
import termios
import time
from collections.abc import Callable
from pathlib import Path

import pytest

pyte = pytest.importorskip("pyte")

DEMO = Path(__file__).resolve().parent.parent / "examples" / "demo"
COLS, ROWS = 120, 36


class Terminal:
    def __init__(self, args: list[str], env: dict[str, str]):
        self.screen = pyte.Screen(COLS, ROWS)
        self.stream = pyte.ByteStream(self.screen)
        pid, fd = pty.fork()
        if pid == 0:  # child
            # Start like a real terminal does. A test run started in the background
            # (`cmd &` in a script) ignores Ctrl+C, and the app would inherit that.
            signal.signal(signal.SIGINT, signal.SIG_DFL)
            os.execvpe(args[0], args, env)
        self.pid, self.fd = pid, fd
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))

    def pump(self, seconds: float = 1.0) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            ready, _, _ = select.select([self.fd], [], [], 0.1)
            if ready:
                try:
                    data = os.read(self.fd, 65536)
                except OSError:
                    return
                if not data:
                    return
                self.stream.feed(data)

    def send(self, text: str, wait: float = 0.8) -> None:
        os.write(self.fd, text.encode())
        self.pump(wait)

    def wait_for(self, check: Callable[[str], bool], timeout: float = 30.0) -> str:
        """Pump until the screen is as wanted, or the time is over; a busy machine is slow."""
        end = time.monotonic() + timeout
        while not check(self.text()) and time.monotonic() < end:
            self.pump(0.1)
        return self.text()

    def text(self) -> str:
        return "\n".join(line.rstrip() for line in self.screen.display)

    def wait_exit(self, timeout: float = 8.0) -> int | None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.pump(0.2)
            done, status = os.waitpid(self.pid, os.WNOHANG)
            if done:
                return os.waitstatus_to_exitcode(status)
        return None

    def state(self) -> str:
        """Why a process did not end: its signal masks, threads and children."""
        try:
            status = Path(f"/proc/{self.pid}/status").read_text()
        except OSError:
            return "(no /proc entry)"
        wanted = ("State", "Threads", "SigBlk", "SigIgn", "SigCgt")
        lines = [ln for ln in status.splitlines() if ln.split(":")[0] in wanted]
        children = Path(f"/proc/{self.pid}/task/{self.pid}/children")
        lines.append("children: " + (children.read_text().strip() if children.exists() else "?"))
        return "\n".join(lines)

    def kill(self) -> None:
        try:
            os.kill(self.pid, signal.SIGKILL)
            os.waitpid(self.pid, 0)
        except (ProcessLookupError, ChildProcessError):
            pass


@pytest.fixture
def launch(tmp_path):
    started: list[Terminal] = []

    def go(*extra: str) -> Terminal:
        exe = shutil.which("valuetrace-tui")
        args = [exe] if exe else [sys.executable, "-m", "valuetrace_tui"]
        env = dict(
            os.environ,
            TERM="xterm-256color",
            XDG_CONFIG_HOME=str(tmp_path / "cfg"),
            COLUMNS=str(COLS),
            LINES=str(ROWS),
        )
        term = Terminal([*args, *extra], env)
        started.append(term)
        return term

    yield go
    for t in started:
        t.kill()


def demo_args() -> list[str]:
    return [
        str(DEMO / "chart"),
        "-f",
        str(DEMO / "staging.yaml"),
        "-f",
        str(DEMO / "production.yaml"),
        "--helm-major",
        "4",
        "--analyze",
    ]


def test_real_terminal_launch_navigate_and_quit(launch):
    term = launch(*demo_args())
    term.pump(4.0)
    assert "Press any key to start" in term.text()  # first run: three short lines
    term.send("\x1b", 1.0)  # skip it
    text = term.text()
    assert "demo-app 1.4.0" in text and "Values 21" in text and "STATE" in text
    term.send("/")
    term.send("pullpol", 1.0)
    text = term.text()
    assert "image.pullPolicy" in text  # the list stays visible while you type a filter
    assert "replicaCount" not in text
    term.send("\x1b", 1.0)
    assert "replicaCount" in term.text()
    term.send("3")
    assert "No errors or warnings" in term.text()
    term.send("1")
    term.send("t")  # nested tree view
    term.send("\x1b[B" * 6)  # arrow down x6 -> image
    term.send("\x1b[C")  # right: expand
    assert 'tag: "2.4.1"' in term.text()
    term.send("?")
    assert "Which value wins" in term.text()
    term.send("q", 0.5)
    assert term.wait_exit() == 0
    for secret in ("production-password-XYZ", "staging-password-123", "prod-token-value-987"):
        assert secret not in term.text()


def test_sigint_exits_cleanly_without_traceback(launch):
    term = launch(*demo_args())
    term.pump(4.0)
    os.kill(term.pid, signal.SIGINT)
    code = term.wait_exit()
    assert code is not None, f"no exit after SIGINT\n{term.state()}\n{term.text()}"
    assert "Traceback" not in term.text()
    assert code == 0  # the same on every supported Python (3.10 differs in asyncio)


def test_quit_works_from_the_project_screen(launch):
    term = launch("--no-session")
    term.pump(3.0)
    assert "choose your Helm chart" in term.text()
    term.send("\x11", 0.5)  # Ctrl+Q works even while typing in the path field
    assert term.wait_exit() == 0


def test_no_color_output_has_no_colour_escapes(launch):
    # re-run with NO_COLOR via env override on the child
    os.environ["NO_COLOR"] = "1"
    try:
        term = launch(*demo_args())
        term.pump(4.0)
    finally:
        del os.environ["NO_COLOR"]
    term.send("\x1b", 1.0)  # dismiss the first-run tour
    term.send("3")
    assert "Problems 0" in term.text()
    coloured = {
        ch.fg
        for row in term.screen.buffer.values()
        for ch in row.values()
        if ch.fg not in ("default",)
    }
    assert coloured == set()


def test_tab_then_enter_opens_the_builtin_demo_from_a_non_chart_folder(
    launch, tmp_path, monkeypatch
):
    start = tmp_path / "not-a-chart"
    start.mkdir()
    monkeypatch.chdir(start)
    monkeypatch.setenv("HOME", str(tmp_path))  # nothing else to list nearby
    term = launch(str(start))
    term.pump(4.0)
    assert "Try the built-in demo: who broke production?" in term.text()
    term.send("\t", 0.8)  # focus moves to the charts-found list
    term.send("\r", 2.5)
    for _ in range(20):
        if "the case" in term.text():
            break
        term.pump(0.5)
    assert "the case" in term.text() and "shop 1.0.0" in term.text()


def slow_helm(folder: Path) -> Path:
    """A real helm whose renders take a minute, like a large chart on a slow machine."""
    folder.mkdir()
    helm = folder / "helm"
    real = shutil.which("helm") or "helm"
    helm.write_text(f'#!/bin/sh\n[ "$1" = template ] && sleep 60\nexec "{real}" "$@"\n')
    helm.chmod(0o755)
    return helm


@pytest.mark.parametrize("how", ["sigint", "q"])
def test_quitting_does_not_wait_for_the_unused_check(launch, tmp_path, monkeypatch, how):
    monkeypatch.setenv("HELM_BIN", str(slow_helm(tmp_path / "bin")))
    term = launch(*demo_args())
    term.pump(4.0)  # the check is now rendering
    term.send("x", 0.5)  # closes the welcome lines of the first run
    assert "Press any key to start" not in term.text()
    started = time.monotonic()
    if how == "sigint":
        os.kill(term.pid, signal.SIGINT)
    else:
        term.send("q", 0.1)
    code = term.wait_exit()
    assert code == 0, f"exit {code}\n{term.state()}\n{term.text()}"
    assert time.monotonic() - started < 5


INTERRUPTED_APP = """
import os, pathlib, signal, sys, time
from valuetrace_tui.cli import main
from valuetrace_tui.ui.main_screen import MainScreen

def show(self, name):
    os.kill(os.getpid(), int(os.environ["END"]))
    time.sleep(0.01)
    pathlib.Path(os.environ["MARK"]).write_text("the view finished its work")

MainScreen.action_goto = show
sys.exit(main())
"""


@pytest.mark.parametrize("end", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_a_signal_does_not_interrupt_a_view_in_the_middle(tmp_path, end):
    # An exception raised inside a view left the app running for ever in about one of 200
    # runs: the clean-up stopped half way. The app must close itself instead, as with q.
    mark = tmp_path / "mark"
    env = dict(os.environ, TERM="xterm-256color", XDG_CONFIG_HOME=str(tmp_path / "cfg"))
    env |= {"END": str(int(end)), "MARK": str(mark)}
    term = Terminal([sys.executable, "-c", INTERRUPTED_APP, *demo_args()], env)
    try:
        assert " welcome " in term.wait_for(lambda t: " welcome " in t), term.text()
        term.send("\x1b", 0.1)
        term.wait_for(lambda t: " welcome " not in t)
        term.send("4", 0.1)
        assert term.wait_exit() == (0 if end == signal.SIGINT else 128 + end), term.state()
    finally:
        term.kill()
    assert mark.exists()


def test_closing_the_terminal_window_ends_the_app(launch):
    term = launch(*demo_args())
    assert " welcome " in term.wait_for(lambda t: " welcome " in t), term.text()
    os.close(term.fd)
    end = time.monotonic() + 8
    done = 0
    while not done and time.monotonic() < end:
        done, _status = os.waitpid(term.pid, os.WNOHANG)
        time.sleep(0.05)
    assert done, term.state()


@pytest.mark.parametrize("end", ["quit", signal.SIGTERM])
def test_values_from_a_pipe_open_in_the_app_and_leave_nothing(launch, tmp_path, monkeypatch, end):
    # N3: `vt CHART -f <(command)` said that the file does not exist.
    private = tmp_path / "private"
    private.mkdir()
    monkeypatch.setenv("TMPDIR", str(private))
    reader, writer = os.pipe()
    os.set_inheritable(reader, True)
    os.write(writer, b"replicaCount: 7654\n")
    os.close(writer)
    try:
        term = launch(str(DEMO / "chart"), "-f", f"/dev/fd/{reader}", "--helm-major", "4")
    finally:
        os.close(reader)
    # The first run shows the welcome box, which takes the first key. Each step waits for the
    # one before: Esc and 4 that arrive together would be read as Alt+4.
    text = term.wait_for(lambda t: " welcome " in t)
    assert " welcome " in text, text
    term.send("\x1b", 0.1)
    text = term.wait_for(lambda t: " welcome " not in t and "7654" in t)
    assert "7654" in text and " welcome " not in text, text
    term.send("4", 0.1)  # Sources
    text = term.wait_for(lambda t: "<pipe 1>" in t)
    assert "<pipe 1>" in text, text
    assert "valuetrace-values-" not in text and "/dev/fd" not in text
    assert len(list(private.glob("valuetrace-values-*"))) == 1
    if end == "quit":
        term.send("q", 0.5)
    else:
        os.kill(term.pid, end)
    assert term.wait_exit() == (0 if end == "quit" else 128 + end), term.state()
    assert list(private.iterdir()) == []
    saved = "".join(p.read_text() for p in (tmp_path / "cfg").rglob("*.json"))
    assert "valuetrace-values-" not in saved
