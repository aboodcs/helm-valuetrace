"""Focused integrity gates for the independently transferred pilot kit."""

import hashlib
import runpy
from pathlib import Path

import pytest


@pytest.fixture
def verify():
    return runpy.run_path(str(Path(__file__).resolve().parents[2] / "tools/verify_pilot.py"))[
        "verify_checksums"
    ]


def test_transferred_payload_hashes_and_extra_files(verify, tmp_path):
    content = b"synthetic pilot data"
    (tmp_path / "payload").write_bytes(content)
    (tmp_path / "SHA256SUMS").write_text(hashlib.sha256(content).hexdigest() + "  payload\n")
    assert verify(tmp_path) == 1
    (tmp_path / "extra").write_text("not in the inventory")
    with pytest.raises(ValueError, match="inventory"):
        verify(tmp_path)


def test_changed_payload_is_rejected(verify, tmp_path):
    (tmp_path / "payload").write_bytes(b"changed")
    (tmp_path / "SHA256SUMS").write_text(hashlib.sha256(b"original").hexdigest() + "  payload\n")
    with pytest.raises(ValueError, match="checksums"):
        verify(tmp_path)


@pytest.mark.parametrize("path", ["../outside", "/absolute", "./relative", "SHA256SUMS"])
def test_unsafe_inventory_paths_are_rejected(verify, tmp_path, path):
    (tmp_path / "SHA256SUMS").write_text("0" * 64 + "  " + path + "\n")
    with pytest.raises(ValueError, match="Invalid"):
        verify(tmp_path)


def test_linked_payload_is_rejected(verify, tmp_path):
    outside = tmp_path / "outside"
    outside.write_bytes(b"local")
    (tmp_path / "link").symlink_to(outside)
    (tmp_path / "SHA256SUMS").write_text(hashlib.sha256(b"local").hexdigest() + "  link\n")
    with pytest.raises(ValueError, match="symlinks"):
        verify(tmp_path)


def test_nested_inventory_name_is_not_ignored(verify, tmp_path):
    (tmp_path / "payload").write_bytes(b"local")
    (tmp_path / "SHA256SUMS").write_text(hashlib.sha256(b"local").hexdigest() + "  payload\n")
    nested = tmp_path / "extra"
    nested.mkdir()
    (nested / "SHA256SUMS").write_text("must not be ignored")
    with pytest.raises(ValueError, match="inventory"):
        verify(tmp_path)
