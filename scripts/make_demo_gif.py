"""Make docs/media/demo.gif: a short silent demo for the top of the README.

Every slide is a real screenshot from docs/images/png/ (made from the real programs by
scripts/make_screenshots.py and scripts/make_media.py) with a one-line caption.

    python scripts/make_demo_gif.py

Needs Pillow and the DejaVu fonts.
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
PNG = ROOT / "docs" / "images" / "png"
OUT = ROOT / "docs" / "media" / "demo.gif"
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

SIZE = (1200, 675)
CAPTION = 72
BACKGROUND = (13, 17, 23)
TEXT = (240, 246, 252)
ACCENT = (88, 166, 255)
SECONDS = 3.5

SLIDES = [
    ("1", "Where every value comes from: file and line", "cli-trace.png"),
    ("1", "--explain: the full story of one value", "cli-explain.png"),
    ("2", "Values the chart never uses (NOT SEEN)", "usage.png"),
    ("3", "What is wrong, why, and how to fix it", "report.png"),
    ("4", "The terminal app: value, source, history, usage", "tui-values.png"),
    ("4", "Unused view: values that change nothing", "tui-unused.png"),
    ("4", "Problems view: each problem explained", "tui-problems.png"),
    ("5", "Compare two setups, with the winning source", "cli-diff.png"),
]


def slide(number: str, caption: str, name: str) -> Image.Image:
    canvas = Image.new("RGB", SIZE, BACKGROUND)
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.truetype(FONT, 30)
    draw.rounded_rectangle((32, 18, 76, 58), radius=8, fill=ACCENT)
    draw.text((54, 38), number, font=font, fill=BACKGROUND, anchor="mm")
    draw.text((96, 38), caption, font=font, fill=TEXT, anchor="lm")
    shot = Image.open(PNG / name).convert("RGB")
    room = (SIZE[0] - 48, SIZE[1] - CAPTION - 24)
    scale = min(room[0] / shot.width, room[1] / shot.height)
    shot = shot.resize((round(shot.width * scale), round(shot.height * scale)), Image.LANCZOS)
    left = (SIZE[0] - shot.width) // 2
    top = CAPTION + (room[1] - shot.height) // 2 + 8
    canvas.paste(shot, (left, top))
    return canvas


def main() -> None:
    frames = [slide(*item).quantize(colors=128, method=Image.Quantize.MEDIANCUT) for item in SLIDES]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    frames[0].save(
        OUT,
        save_all=True,
        append_images=frames[1:],
        duration=int(SECONDS * 1000),
        loop=0,
        optimize=True,
    )
    print(f"wrote {OUT.relative_to(ROOT)} ({OUT.stat().st_size // 1024} KB, {len(frames)} slides)")


if __name__ == "__main__":
    main()
