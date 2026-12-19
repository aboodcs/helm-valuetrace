"""Take the pictures in docs/images from the real programs.

Each picture is what a real (pseudo) terminal showed: the program runs, keys are typed,
and the resulting screen is written as SVG. Nothing is edited by hand. The title bar of
each picture names the versions that made it.

    python scripts/make_screenshots.py [NAME ...]

Needs the test extras (pyte) and Helm. VALUETRACE_TUI chooses another valuetrace-tui
program and VALUETRACE_PICTURE_COMMIT its commit (for the "before" pictures of the old
terminal UI), VALUETRACE_PICTURE_PREFIX a prefix for the file names.
"""

from __future__ import annotations

import contextlib
import fcntl
import html
import os
import pty
import re
import select
import signal
import struct
import subprocess
import tempfile
import termios
import time
from pathlib import Path

import pyte

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "tui" / "src" / "valuetrace_tui" / "demo" / "shop"
IMAGES = ROOT / "docs" / "images"

# The 16 terminal colours; everything else follows the programs.
COLORS = {
    "black": "#16191f", "red": "#e06c75", "green": "#98c379", "brown": "#e5c07b",
    "blue": "#61afef", "magenta": "#c678dd", "cyan": "#56b6c2", "white": "#d6d9e0",
    "brightblack": "#5c6370", "brightred": "#ff7b86", "brightgreen": "#b5e890",
    "brightbrown": "#ffd68a", "brightblue": "#82c4ff", "brightmagenta": "#e09cf5",
    "brightcyan": "#7fdbe6", "brightwhite": "#ffffff",
}  # fmt: skip
BACKGROUND, FOREGROUND, FAINT = "#16191f", "#d6d9e0", "#858b98"
CELL_W, CELL_H, FONT = 8.4, 17, 14  # pixels per character cell, font size

TUI = os.environ.get("VALUETRACE_TUI", "valuetrace-tui")
APP = [TUI, ".", "-f", "prod.yaml", "--analyze", "--no-session"]
DOWN = "\x1b[B"

# name: (command, keys typed one after the other, columns, rows, folder: demo or empty)
SHOTS: dict[str, tuple[list[str], list[str], int, int, str]] = {
    "cli-trace": (["helm-valuetrace", ".", "-f", "prod.yaml"], [], 92, 20, "demo"),
    "cli-explain": (
        ["helm-valuetrace", ".", "-f", "prod.yaml", "--explain", "image.tag"],
        [],
        92,
        18,
        "demo",
    ),
    "cli-diff": (
        ["helm-valuetrace", "diff", "--before-chart", ".", "--after-chart", ".", "--after-values"]
        + ["prod.yaml", "--path", "image"],
        [],
        124,
        16,
        "demo",
    ),
    "report": ([TUI, ".", "-f", "prod.yaml", "--report", "--no-session"], [], 112, 26, "demo"),
    "usage": ([TUI, ".", "-f", "prod.yaml", "--usage", "--no-session"], [], 132, 22, "demo"),
    "tui-values": (APP, ["x", DOWN * 4], 100, 24, "demo"),
    "tui-unused": (APP, ["x", "2"], 100, 24, "demo"),
    "tui-problems": (APP, ["x", "3", DOWN], 100, 24, "demo"),
    "tui-picker": ([TUI, "--no-session"], [], 100, 24, "empty"),
}


class Screen(pyte.Screen):
    """pyte ignores "faint"; keep it, because the programs use it for unimportant text."""

    faint = False

    def select_graphic_rendition(self, *attrs: int, **kwargs) -> None:
        if not attrs or 0 in attrs or 22 in attrs:
            self.faint = False
        if 2 in attrs and 38 not in attrs and 48 not in attrs:
            self.faint = True
        super().select_graphic_rendition(*attrs)
        # strikethrough is unused by our programs, so it can carry the faint flag
        self.cursor.attrs = self.cursor.attrs._replace(strikethrough=self.faint)


def run(command: list[str], keys: list[str], columns: int, rows: int, folder: Path) -> Screen:
    screen = Screen(columns, rows)
    stream = pyte.ByteStream(screen)
    with tempfile.TemporaryDirectory() as home:
        env = {k: os.environ[k] for k in ("PATH", "HELM_BIN", "LANG") if k in os.environ}
        env.update(TERM="xterm-256color", HOME=home, COLUMNS=str(columns), LINES=str(rows))
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(folder)
            os.execvpe(command[0], command, env)
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))

        def pump(seconds: float) -> None:
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                if select.select([fd], [], [], 0.05)[0]:
                    try:
                        stream.feed(os.read(fd, 65536))
                    except OSError:
                        return

        pump(8.0 if keys or "--analyze" in command or "--usage" in command else 4.0)
        for key in keys:
            os.write(fd, key.encode())
            pump(1.0)
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
    return screen


def color(name: str, default: str) -> str:
    if name == "default":
        return default
    return COLORS.get(name) or f"#{name}"


def versions() -> str:
    def first_line(*command: str) -> str:
        done = subprocess.run(command, capture_output=True, text=True, check=False)
        return (done.stdout or done.stderr).strip().splitlines()[0] if done.returncode == 0 else "?"

    engine = first_line("helm-valuetrace", "--version")
    tui = first_line(TUI, "--version")
    helm = first_line(os.environ.get("HELM_BIN", "helm"), "version", "--short")
    commit = os.environ.get("VALUETRACE_PICTURE_COMMIT") or first_line(
        "git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"
    )
    return f"real output of {engine}, {tui} (commit {commit}), Helm {helm}"


def to_svg(screen: Screen, title: str, note: str) -> str:
    """One <text> per run of equal style; textLength keeps every column in place."""
    last = max((y for y in range(screen.lines) if screen.display[y].strip()), default=0)
    top, pad = 44, 12
    width = int(screen.columns * CELL_W + 2 * pad)
    height = top + (last + 1) * CELL_H + pad
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="{html.escape(title)}">',
        f"<title>{html.escape(title)}</title>",
        f'<rect width="100%" height="100%" rx="8" fill="{BACKGROUND}"/>',
        '<rect width="100%" height="36" rx="8" fill="#20242c"/>',
        f'<text x="{pad}" y="16" font-family="sans-serif" font-size="12" fill="#c9ced8">'
        f"{html.escape(title)}</text>",
        f'<text x="{pad}" y="30" font-family="sans-serif" font-size="10" fill="#858b98">'
        f"{html.escape(note)}</text>",
        f'<g font-family="DejaVu Sans Mono,Menlo,Consolas,monospace" font-size="{FONT}" >',
    ]
    for y in range(last + 1):
        row = [screen.buffer[y][x] for x in range(screen.columns)]
        x = 0
        while x < screen.columns:
            c = row[x]
            front, back = color(c.fg, FOREGROUND), color(c.bg, BACKGROUND)
            if c.strikethrough and c.fg == "default":
                front = FAINT
            if c.reverse:
                front, back = back, front
            style = (front, back, c.bold)
            end = x + 1
            while end < screen.columns:
                d = row[end]
                f2, b2 = color(d.fg, FOREGROUND), color(d.bg, BACKGROUND)
                if d.strikethrough and d.fg == "default":
                    f2 = FAINT
                if d.reverse:
                    f2, b2 = b2, f2
                if (f2, b2, d.bold) != style:
                    break
                end += 1
            text = "".join(cell.data for cell in row[x:end])
            left, base = pad + x * CELL_W, top + y * CELL_H
            if back != BACKGROUND:
                out.append(
                    f'<rect x="{left:.1f}" y="{base - 2}" width="{(end - x) * CELL_W:.1f}" '
                    f'height="{CELL_H}" fill="{back}"/>'
                )
            weight = ' font-weight="bold"' if c.bold else ""
            # Spaces are never written: each word sits at its own column.
            for word in re.finditer(r"\S+", text):
                at = left + word.start() * CELL_W
                out.append(
                    f'<text x="{at:.1f}" y="{base + 11}" fill="{front}"{weight} '
                    f'textLength="{len(word.group()) * CELL_W:.1f}" '
                    f'lengthAdjust="spacingAndGlyphs">{html.escape(word.group())}</text>'
                )
            x = end
    out.append("</g></svg>")
    return "\n".join(out) + "\n"


def main() -> int:
    import sys

    names = sys.argv[1:] or list(SHOTS)
    prefix = os.environ.get("VALUETRACE_PICTURE_PREFIX", "")
    IMAGES.mkdir(parents=True, exist_ok=True)
    note = versions()
    for name in names:
        command, keys, columns, rows, where = SHOTS[name]
        with tempfile.TemporaryDirectory() as empty:
            folder = DEMO if where == "demo" else Path(empty) / "my-project"
            folder.mkdir(exist_ok=True)
            screen = run(command, keys, columns, rows, folder)
        shown = ["valuetrace-tui" if part == TUI else part for part in command]
        target = IMAGES / f"{prefix}{name}.svg"
        target.write_text(to_svg(screen, "$ " + " ".join(shown), note), encoding="utf-8")
        print(f"wrote {target.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
