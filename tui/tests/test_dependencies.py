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


def test_the_engine_tui_extra_installs_this_version_of_the_app():
    # D6: pip install "helm-valuetrace[tui]" must accept the app version in this checkout.
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    extra = re.search(r'^tui = \["valuetrace-tui>=([^,]+),<([^"]+)"\]', text, flags=re.MULTILINE)
    assert extra, "the engine has no tui extra"
    app = re.search(
        r'^version = "([^"]+)"', (ROOT / "tui" / "pyproject.toml").read_text(), flags=re.MULTILINE
    ).group(1)

    def key(version: str) -> tuple:
        parts = re.fullmatch(r"(\d+)\.(\d+)(?:\.(\d+))?(?:(a|b|rc)(\d+))?", version).groups()
        rank = {"a": 0, "b": 1, "rc": 2, None: 3}[parts[3]]
        return (int(parts[0]), int(parts[1]), int(parts[2] or 0), rank, int(parts[4] or 0))

    assert key(extra.group(1)) <= key(app) < key(extra.group(2))
