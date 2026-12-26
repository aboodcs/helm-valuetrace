"""The narrated tours are attached to a release, not kept in the repository (N8)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_no_video_is_kept_in_the_repository():
    assert [p.name for p in (ROOT / "docs").rglob("*.mp4")] == []
    assert {p.name for p in (ROOT / "docs" / "media").glob("*.gif")} >= {
        "demo.gif",
        "history.gif",
        "tui-preview.gif",
    }


def test_the_tour_script_writes_to_an_ignored_folder():
    script = (ROOT / "scripts" / "make_tours.py").read_text()
    assert 'TOURS_OUT = ROOT / "build" / "tours"' in script
    assert re.search(r"encode\(film, TOURS_OUT / ", script)
    assert "build/" in (ROOT / ".gitignore").read_text().split()


def test_the_readme_links_to_the_tours_of_a_release():
    links = re.findall(r"https://[^)\s]+\.mp4", (ROOT / "README.md").read_text())
    assert len(links) == 2
    assert all("/releases/download/v" in link for link in links)
