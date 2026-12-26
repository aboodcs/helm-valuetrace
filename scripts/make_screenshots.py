"""Take the pictures in docs/images from the real programs.

Each picture is what a real (pseudo) terminal showed: the program runs, keys are typed,
and the resulting screen is written as SVG. Nothing is edited by hand. The title bar of
each picture names the versions that made it. ``app.svg`` plays several screens one after
the other; without animation it shows the one in STILL.

    python scripts/make_screenshots.py [NAME ...]

Needs the test extras (pyte), Git and Helm.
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
from valuetrace_tui.core import demo

ROOT = Path(__file__).resolve().parents[1]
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

DOWN = "\x1b[B"

# name: (command, keys typed one after the other, columns, rows, run in the demo's folder)
SHOTS: dict[str, tuple[list[str], list[str], int, int, bool]] = {
    "cli-explain": (
        ["helm-valuetrace", ".", "-f", "prod.yaml", "--explain", "image.tag"],
        [],
        92,
        18,
        True,
    ),
    "cli-diff": (
        ["helm-valuetrace", "diff", "--before-chart", ".", "--after-chart", ".", "--after-values"]
        + ["prod.yaml", "--path", "image"],
        [],
        124,
        16,
        True,
    ),
    "report": (["vt", "demo", "--report"], [], 112, 26, False),
    "usage": (["vt", "demo", "--usage"], [], 132, 22, False),
    "tui-values": (["vt", "demo"], ["x", DOWN * 4], 100, 24, False),
    "tui-history": (["vt", "demo"], ["5", DOWN * 2], 100, 24, False),
    "tui-picker": (["valuetrace-tui", "--no-session"], [], 100, 24, False),
}

# The screens of app.svg: (keys typed since `vt demo`, caption, seconds). A first key closes
# the introduction.
SCENES = [
    ([], "$ vt demo", 4.0),
    (["5"], "5 \u2192 every commit that changed a value", 2.6),
    (["5", DOWN * 2], "It was Omar. He deleted a line, and the default took over.", 5.0),
    (["x", "3", DOWN * 2], "3 \u2192 mistakes that Helm accepts without a word", 4.4),
    (["x", "2", DOWN * 2], "2 \u2192 values that change nothing", 4.0),
    (["x", DOWN * 4], "1 \u2192 every value, and the line that set it", 4.4),
]
STILL = 2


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

        pump(8.0 if keys or "demo" in command else 4.0)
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

    program = first_line("helm-valuetrace", "--version")
    helm = first_line(os.environ.get("HELM_BIN", "helm"), "version", "--short")
    return f"real output of {program}, Helm {helm.partition('+')[0]}"


def cells(screen: Screen, top: int, pad: int) -> list[str]:
    """One <text> per word of equal style; textLength keeps every column in place."""
    out = []
    for y in range(screen.lines):
        row = [screen.buffer[y][x] for x in range(screen.columns)]
        x = 0
        while x < screen.columns:
            front, back, bold = style = look(row[x])
            end = x + 1
            while end < screen.columns and look(row[end]) == style:
                end += 1
            text = "".join(cell.data for cell in row[x:end])
            left, base = pad + x * CELL_W, top + y * CELL_H
            if back != BACKGROUND:
                out.append(
                    f'<rect x="{left:.1f}" y="{base - 2}" width="{(end - x) * CELL_W:.1f}" '
                    f'height="{CELL_H}" fill="{back}"/>'
                )
            weight = ' font-weight="bold"' if bold else ""
            # Spaces are never written: each word sits at its own column.
            for word in re.finditer(r"\S+", text):
                at = left + word.start() * CELL_W
                out.append(
                    f'<text x="{at:.1f}" y="{base + 11}" fill="{front}"{weight} '
                    f'textLength="{len(word.group()) * CELL_W:.1f}" '
                    f'lengthAdjust="spacingAndGlyphs">{html.escape(word.group())}</text>'
                )
            x = end
    return out


def look(cell) -> tuple[str, str, bool]:
    front, back = color(cell.fg, FOREGROUND), color(cell.bg, BACKGROUND)
    if cell.strikethrough and cell.fg == "default":
        front = FAINT
    return (back, front, cell.bold) if cell.reverse else (front, back, cell.bold)


def frame(width: int, height: int, bar: int, title: str) -> list[str]:
    return [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="{html.escape(title)}">',
        f"<title>{html.escape(title)}</title>",
        f'<rect width="100%" height="100%" rx="8" fill="{BACKGROUND}"/>',
        f'<rect width="100%" height="{bar}" rx="8" fill="#20242c"/>',
    ]


MONO = f'<g font-family="DejaVu Sans Mono,Menlo,Consolas,monospace" font-size="{FONT}">'


def to_svg(screen: Screen, title: str, note: str) -> str:
    last = max((y for y in range(screen.lines) if screen.display[y].strip()), default=0)
    top, pad = 44, 12
    width, height = int(screen.columns * CELL_W + 2 * pad), top + (last + 1) * CELL_H + pad
    out = [
        *frame(width, height, 36, title),
        f'<text x="{pad}" y="16" font-family="sans-serif" font-size="12" fill="#c9ced8">'
        f"{html.escape(title)}</text>",
        f'<text x="{pad}" y="30" font-family="sans-serif" font-size="10" fill="#858b98">'
        f"{html.escape(note)}</text>",
        MONO,
        *cells(screen, top, pad),
        "</g></svg>",
    ]
    return "\n".join(out) + "\n"


def tour(folder: Path) -> str:
    """The scenes one after the other, as one animated picture."""
    columns, rows, top, pad = 100, 22, 60, 12
    width, height = int(columns * CELL_W + 2 * pad), top + rows * CELL_H + pad
    total = sum(seconds for _, _, seconds in SCENES)
    rules, groups, start = [], [], 0.0
    for number, (keys, caption, seconds) in enumerate(SCENES):
        a, b = 100 * start / total, 100 * (start + seconds) / total
        start += seconds
        before = f"0%,{a - 0.01:.2f}%{{opacity:0}}" if number else ""
        after = f"{b + 0.01:.2f}%,100%{{opacity:0}}" if b < 99.9 else ""
        rules.append(
            f"@keyframes k{number}{{{before}{a:.2f}%,{b:.2f}%{{opacity:1}}{after}}}"
            f".s{number}{{animation:k{number} {total:g}s linear infinite}}"
        )
        screen = run(["vt", "demo"], keys, columns, rows, folder)
        groups += [
            f'<g class="s s{number}">',
            f'<text x="{pad + 4}" y="29" font-family="-apple-system,BlinkMacSystemFont,'
            "'Segoe UI','Noto Sans',Helvetica,Arial,sans-serif\" font-size=\"17\" "
            f'font-weight="600" fill="#ffffff">{html.escape(caption)}</text>',
            *cells(screen, top, pad),
            "</g>",
        ]
    style = (
        f"<style>.s{{opacity:0}}.s{STILL}{{opacity:1}}{''.join(rules)}"
        "@media (prefers-reduced-motion:reduce){.s{animation:none}}</style>"
    )
    title = "The terminal app on the built-in demo: history, problems, unused values, sources"
    out = [*frame(width, height, 44, title), style, MONO, *groups, "</g></svg>"]
    return "\n".join(out) + "\n"


def main() -> int:
    import sys

    names = sys.argv[1:] or [*SHOTS, "app"]
    IMAGES.mkdir(parents=True, exist_ok=True)
    note = versions()
    for name in names:
        target = IMAGES / f"{name}.svg"
        with tempfile.TemporaryDirectory() as empty:
            folder = Path(empty) / "my-project"
            folder.mkdir()
            if name == "app":
                picture = tour(folder)
            else:
                command, keys, columns, rows, in_demo = SHOTS[name]
                where = demo.build(Path(empty) / "shop") if in_demo else folder
                screen = run(command, keys, columns, rows, where)
                picture = to_svg(screen, "$ " + " ".join(command), note)
        target.write_text(picture, encoding="utf-8")
        print(f"wrote {target.relative_to(ROOT)} ({len(picture) // 1024} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
