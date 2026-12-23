"""The engine and the terminal app are one package: `pip install helm-valuetrace` gives both."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_one_package_has_both_programs():
    # D6. Plain text, not tomllib: that needs Python 3.11 and the app supports 3.10.
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'helm-valuetrace = "helm_valuetrace.cli:main"' in text
    for name in ("vt", "valuetrace-tui"):
        assert f'\n{name} = "valuetrace_tui.cli:main"' in text, name
    assert '"textual>=' in text.split("[project.optional-dependencies]")[0]
    # A second package with the same files would overwrite this one's.
    assert not (ROOT / "tui" / "pyproject.toml").exists()
