"""The terminal app asks for the same library versions as the engine it imports."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def ranges(pyproject: Path) -> dict[str, str]:
    # Plain text, not tomllib: that needs Python 3.11 and the app supports 3.10.
    text = pyproject.read_text(encoding="utf-8")
    block = re.search(r"^dependencies = \[(.*?)^\]", text, flags=re.MULTILINE | re.DOTALL)
    out = {}
    for requirement in re.findall(r'"([^"]+)"', block.group(1)):
        name, spec = re.match(r"([A-Za-z0-9_.-]+)\s*(.*)", requirement).groups()
        out[name.lower()] = spec.replace(" ", "")
    return out


def test_shared_libraries_have_the_same_range():
    engine = ranges(ROOT / "pyproject.toml")
    app = ranges(ROOT / "tui" / "pyproject.toml")
    shared = engine.keys() & app.keys()
    assert "pyyaml" in shared
    for name in shared:
        assert app[name] == engine[name], name
