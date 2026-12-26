#!/usr/bin/env python3
"""Make the README pictures as PNG: docs/images/*.svg -> docs/images/png/*.png (2x).

    python scripts/make_media.py

Run `python scripts/make_screenshots.py` first: the SVG files are real output of the
programs. This script only changes their format. It needs Google Chrome or Chromium
(headless, with a throwaway profile, so no browser data is read) and Pillow.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
IMAGES = ROOT / "docs" / "images"
PNG = IMAGES / "png"
PICTURES = (
    "cli-trace", "cli-explain", "cli-diff", "report", "usage",
    "tui-values", "tui-unused", "tui-problems",
)  # fmt: skip


def chrome() -> str:
    for name in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    raise SystemExit("Google Chrome or Chromium is needed to make PNG files.")


def shoot(page: str, out: Path, width: int, height: int) -> None:
    with tempfile.TemporaryDirectory(prefix="vt-media-") as tmp:
        source = Path(tmp) / "page.html"
        source.write_text(page, encoding="utf-8")
        subprocess.run(
            [
                chrome(), "--headless=new", "--disable-gpu", "--hide-scrollbars",
                "--no-first-run", "--no-default-browser-check",
                f"--user-data-dir={tmp}/profile", "--force-device-scale-factor=2",
                f"--window-size={width},{height}", f"--screenshot={out}", source.as_uri(),
            ],
            check=True, capture_output=True, timeout=120,
        )  # fmt: skip


def svg_to_png(name: str) -> Path:
    svg = (IMAGES / f"{name}.svg").read_text(encoding="utf-8")
    width = round(float(re.search(r'width="([\d.]+)"', svg).group(1)))
    height = round(float(re.search(r'height="([\d.]+)"', svg).group(1)))
    page = f"<html><body style='margin:0;background:#0d1117'>{svg}</body></html>"
    out = PNG / f"{name}.png"
    shoot(page, out, width, max(height, 600))  # Chrome draws a lower window only in part
    with Image.open(out) as picture:
        whole = picture.crop((0, 0, 2 * width, 2 * height))
    whole.save(out, optimize=True)
    return out


def main() -> int:
    PNG.mkdir(parents=True, exist_ok=True)
    for name in PICTURES:
        path = svg_to_png(name)
        print(f"wrote {path.relative_to(ROOT)} ({path.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
