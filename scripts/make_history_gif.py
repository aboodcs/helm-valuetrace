"""Make docs/media/history.gif: the History view of the terminal app, driven for real.

The app runs on the demo repository (demo_repo.py) in a pseudo-terminal. Every frame is what
the terminal showed after a key.

    python scripts/make_history_gif.py

Needs Pillow, pyte and the DejaVu fonts.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from demo_repo import build
from make_screenshots import APP, BACKGROUND, COLORS, DOWN, FAINT, FOREGROUND, Screen, run
from PIL import Image, ImageDraw, ImageFont

OUT = Path(__file__).resolve().parents[1] / "docs" / "media" / "history.gif"
FONTS = Path("/usr/share/fonts/truetype/dejavu")
COLUMNS, ROWS, SIZE = 100, 22, 18

# (keys typed since the start of the app, caption, seconds)
SCENES = [
    ([], "Production runs with 2 replicas. It had 5. Who changed it?", 2.6),
    (["5"], "5: every commit that changed a value", 2.6),
    (["5", DOWN], "Omar deleted a line, and the chart's default took over", 4.6),
    (["5", DOWN, DOWN], "Old value, new value, and why", 2.4),
    (["1", *[DOWN] * 5, "h"], "h on one value: only its own commits", 4.2),
]


def draw(screen: Screen, caption: str) -> Image.Image:
    regular = ImageFont.truetype(FONTS / "DejaVuSansMono.ttf", SIZE)
    bold = ImageFont.truetype(FONTS / "DejaVuSansMono-Bold.ttf", SIZE)
    title = ImageFont.truetype(FONTS / "DejaVuSans-Bold.ttf", 22)
    wide, high, pad, top = regular.getlength("M"), SIZE + 5, 16, 58
    image = Image.new("RGB", (int(COLUMNS * wide) + 2 * pad, ROWS * high + top + pad), BACKGROUND)
    pen = ImageDraw.Draw(image)
    pen.rectangle((0, 0, image.width, 44), fill="#20242c")
    pen.text((pad, 22), caption, font=title, fill="#ffffff", anchor="lm")

    def color(name: str, default: str) -> str:
        return default if name == "default" else COLORS.get(name) or f"#{name}"

    for y in range(ROWS):
        for x in range(COLUMNS):
            cell = screen.buffer[y][x]
            front, back = color(cell.fg, FOREGROUND), color(cell.bg, BACKGROUND)
            if cell.strikethrough and cell.fg == "default":
                front = FAINT
            if cell.reverse:
                front, back = back, front
            left, line = pad + x * wide, top + y * high
            if back != BACKGROUND:
                pen.rectangle((left, line, left + wide, line + high - 1), fill=back)
            if cell.data.strip():
                pen.text((left, line), cell.data, font=bold if cell.bold else regular, fill=front)
    return image


def main() -> None:
    with tempfile.TemporaryDirectory() as folder:
        shop = build(Path(folder) / "shop")
        # A first key that does nothing closes the introduction.
        shots = [
            (draw(run(APP, ["x", *keys], COLUMNS, ROWS, shop), caption), seconds)
            for keys, caption, seconds in SCENES
        ]
    frames = [image.quantize(colors=64, method=Image.Quantize.MEDIANCUT) for image, _ in shots]
    frames[0].save(
        OUT,
        save_all=True,
        append_images=frames[1:],
        duration=[int(seconds * 1000) for _, seconds in shots],
        loop=0,
        optimize=True,
    )
    print(f"wrote {OUT.name} ({OUT.stat().st_size // 1024} KB, {len(frames)} frames)")


if __name__ == "__main__":
    main()
