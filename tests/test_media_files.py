"""The pictures: none is left over, none that others show is missing, what they say is true."""

from __future__ import annotations

import html
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
IMAGES = ROOT / "docs" / "images"
DOCUMENTS = [ROOT / "README.md", *(ROOT / "docs").rglob("*.md")]
# The article on dev.to loads these two from the main branch:
# https://dev.to/aboodcs/helm-tells-you-the-final-value-it-never-tells-you-who-set-it-3ehl
SHOWN_ELSEWHERE = {"media/demo.gif", "media/tui-preview.gif"}


def words(name: str) -> str:
    """The text that a picture shows."""
    svg = (IMAGES / name).read_text(encoding="utf-8")
    body = re.sub(r"<(style|title|desc)[ >].*?</\1>", "", svg, flags=re.S)
    return html.unescape(re.sub(r"</?tspan[^>]*>", "", body))


def test_every_picture_is_used_and_none_is_missing_elsewhere():
    kept = {p.relative_to(ROOT / "docs").as_posix() for p in (ROOT / "docs").rglob("*.*")}
    pictures = {p for p in kept if not p.endswith(".md")}
    text = "".join(p.read_text(encoding="utf-8") for p in DOCUMENTS)
    assert {p for p in pictures if Path(p).name not in text} == SHOWN_ELSEWHERE


@pytest.mark.parametrize("path", sorted(IMAGES.glob("*.svg")), ids=lambda p: p.name)
def test_a_picture_is_safe_and_complete_without_animation(path):
    svg = path.read_text(encoding="utf-8")
    assert "<script" not in svg and not re.search(r'(?:href|src)="(?!#)', svg)
    if "@keyframes" in svg:
        assert "prefers-reduced-motion:reduce" in svg


def test_the_first_picture_shows_what_git_and_vt_really_print(tmp_path):
    pytest.importorskip("valuetrace_tui", reason="the terminal app is not installed")
    from valuetrace_tui.core import demo

    shop = demo.build(tmp_path / "shop")
    shown = words("hero.svg")
    commands = re.findall(r">\$ ([^<]+)<", shown)
    assert [c.split()[0] for c in commands] == ["git", "vt"]
    for command in commands:
        done = subprocess.run(
            command.split(), cwd=shop, capture_output=True, text=True, check=True, timeout=60
        )
        # Git shows 7 or 8 characters of a commit here, depending on its version.
        lines = [re.sub(r"^([0-9a-f]{7})[0-9a-f]+ ", r"\1 ", x) for x in done.stdout.splitlines()]
        first = "bd8fa45 " if command.startswith("git") else "2026-12-01"
        assert [f">{x}<" in shown for x in lines if x.startswith(first)] == [True]


def test_the_steps_are_in_the_order_of_the_engine():
    steps = re.findall(r">(values\.yaml|-f files|--set[a-z-]*)<", words("precedence.svg"))
    order = "`-f` files from left to right, `--set-json`,\n`--set`, `--set-string`, `--set-file`"
    assert order in (ROOT / "docs/engine-cli.md").read_text()
    assert steps == [
        "values.yaml",
        "-f files",
        "--set-json",
        "--set",
        "--set-string",
        "--set-file",
        "--set-literal",
    ]
