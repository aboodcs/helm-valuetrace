"""Session-wide test settings."""

from __future__ import annotations

import os

import pytest


@pytest.fixture(autouse=True, scope="session")
def _vt_launcher_stays_in_a_temporary_folder(tmp_path_factory):
    """Plugin installs write the `vt` launcher; tests must never touch ~/.local/bin."""
    folder = tmp_path_factory.mktemp("vt-bin")
    previous = os.environ.get("VALUETRACE_BIN_DIR")
    os.environ["VALUETRACE_BIN_DIR"] = str(folder)
    yield folder
    if previous is None:
        os.environ.pop("VALUETRACE_BIN_DIR", None)
    else:
        os.environ["VALUETRACE_BIN_DIR"] = previous
