#!/usr/bin/env python3
"""Make the README pictures as PNG and the overview diagram.

    python scripts/make_media.py png        # docs/images/*.svg -> docs/images/png/*.png (2x)
    python scripts/make_media.py diagram    # docs/images/png/overview.png

Run `python scripts/make_screenshots.py` first: the SVG files are real output of the
programs. This script only changes their format. It needs Google Chrome or Chromium
(headless, with a throwaway profile, so no browser data is read).
"""

from __future__ import annotations

import html
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGES = ROOT / "docs" / "images"
PNG = IMAGES / "png"
PICTURES = (
    "cli-trace", "cli-explain", "cli-diff", "report", "usage",
    "tui-values", "tui-unused", "tui-problems", "tui-picker",
    "before-tui-values",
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
    shoot(page, out, width, height)
    return out


SOURCES = [
    ("Chart defaults", ["values.yaml", "subchart values"], "#eaf2ff", "#9cc0f5"),
    ("Values files, in order", ["-f common.yaml", "-f prod.yaml"], "#eafaf0", "#9bd8b0"),
    ("Command line", ["--set  --set-string", "--set-json  --set-file", "--set-literal"],
     "#fff6e5", "#f2cf8a"),
]  # fmt: skip
STEPS = [
    ("Merge", "exactly like Helm 3 or Helm 4", "#eaf2ff", "#9cc0f5"),
    ("Trace", "every assignment, file and line", "#f2edff", "#c3b3f2"),
    ("Check", "typos, YAML traps, types, schema", "#fff6e5", "#f2cf8a"),
    ("Test usage", "render with helm, find unused values", "#eafaf0", "#9bd8b0"),
    ("Protect", "secrets hidden, nothing changed", "#ffecef", "#f2a7b4"),
]
ANSWERS = [
    ("Where does it come from?", "image.tag = 1.26", "prod.yaml:4  (replaced values.yaml:5)"),
    ("Is it used?", "legacyFlag", "NOT SEEN in any rendered field"),
    ("What is wrong?", "country: NO", "YAML reads it as false"),
]


def diagram() -> Path:
    def box(title: str, lines: list[str], fill: str, edge: str) -> str:
        chips = "".join(f"<div class='chip'>{html.escape(x)}</div>" for x in lines)
        return (
            f"<div class='box' style='background:{fill};border-color:{edge}'>"
            f"<div class='t'>{html.escape(title)}</div>{chips}</div>"
        )

    steps = "<div class='arrow'>&#8595;</div>".join(
        f"<div class='step' style='background:{f};border-color:{e}'><b>{html.escape(t)}</b>"
        f"<span>{html.escape(d)}</span></div>"
        for t, d, f, e in STEPS
    )
    answers = "".join(
        f"<div class='ans'><div class='q'>{html.escape(q)}</div>"
        f"<div class='code'>{html.escape(c)}</div><div class='why'>{html.escape(w)}</div></div>"
        for q, c, w in ANSWERS
    )
    page = f"""<html><head><style>
body{{margin:0;background:#fff;color:#1b2333;
 font-family:'Ubuntu','Noto Sans','DejaVu Sans',sans-serif}}
.wrap{{display:flex;gap:46px;padding:34px 38px;align-items:stretch}}
.col{{border:1.5px solid #d8dee9;border-radius:18px;padding:22px;background:#fbfcfe}}
.h{{font-size:22px;font-weight:700;letter-spacing:.5px;margin:0 0 16px}}
.box{{border:1.5px solid;border-radius:14px;padding:14px 16px;margin-bottom:14px}}
.t{{font-weight:700;font-size:19px;margin-bottom:8px}}
.chip{{font-family:'DejaVu Sans Mono',monospace;background:#ffffffc0;border-radius:7px;
 padding:6px 10px;margin-top:6px;font-size:15px}}
.mid{{width:430px;background:#f4f8ff}}
.brand{{font-size:34px;font-weight:800;margin:0}}
.sub{{color:#55617a;font-size:16px;margin:4px 0 18px}}
.step{{border:1.5px solid;border-radius:12px;padding:12px 16px;display:flex;flex-direction:column}}
.step b{{font-size:19px}} .step span{{color:#45506a;font-size:15px;margin-top:3px}}
.arrow{{text-align:center;color:#2f6fdb;font-size:22px;line-height:26px}}
.ans{{border:1.5px solid #d8dee9;border-radius:12px;padding:12px 14px;margin-bottom:14px;
 background:#fff}}
.q{{font-weight:700;font-size:18px}}
.code{{font-family:'DejaVu Sans Mono',monospace;background:#eafaf0;border:1px solid #9bd8b0;
 border-radius:7px;padding:7px 10px;margin:8px 0 6px;font-size:16px}}
.why{{color:#45506a;font-size:15px}}
.flow{{display:flex;align-items:center;color:#2f6fdb;font-size:34px}}
.foot{{color:#55617a;font-size:15px;margin-top:6px}}
</style></head><body><div class='wrap'>
<div class='col' style='width:330px'><div class='h'>YOUR INPUT</div>
{"".join(box(*s) for s in SOURCES)}</div>
<div class='flow'>&#10140;</div>
<div class='col mid'><p class='brand'>Helm ValueTrace</p>
<p class='sub'>Local &#183; read-only &#183; no cluster needed</p>{steps}</div>
<div class='flow'>&#10140;</div>
<div class='col' style='width:380px'><div class='h'>THE ANSWERS</div>{answers}
<div class='foot'>As a table, JSON, YAML, a report for CI,<br>
or the interactive terminal app.</div></div>
</div></body></html>"""
    out = PNG / "overview.png"
    shoot(page, out, 1400, 620)
    return out


def main(argv: list[str]) -> int:
    PNG.mkdir(parents=True, exist_ok=True)
    what = argv[1] if len(argv) > 1 else "png"
    made = [svg_to_png(name) for name in PICTURES] if what == "png" else [diagram()]
    for path in made:
        print(f"wrote {path.relative_to(ROOT)} ({path.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
