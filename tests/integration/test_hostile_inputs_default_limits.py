"""Hostile charts and values against the SHIPPED default limits (no monkeypatch).

Unit tests lower the limits to exercise the checks cheaply; these run the real
CLI with the real constants, a 2 GiB address-space cap and a timeout, and
require a clean, value-free refusal: the documented exit code, no traceback.
"""

from __future__ import annotations

import gzip
import io
import resource
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from helm_valuetrace.parsers import chart_loader, yaml_loader

CHART_YAML = b"apiVersion: v2\nname: hostile\nversion: 0.1.0\n"
ADDRESS_SPACE = 2 * 1024**3


def _limit_memory() -> None:
    resource.setrlimit(resource.RLIMIT_AS, (ADDRESS_SPACE, ADDRESS_SPACE))


def _cli(*args: str | Path, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "helm_valuetrace.cli", *map(str, args)],
        capture_output=True,
        text=True,
        cwd=cwd,
        timeout=120,
        check=False,
        preexec_fn=_limit_memory,
    )


def _chart(root: Path) -> Path:
    (root / "templates").mkdir(parents=True)
    (root / "Chart.yaml").write_bytes(CHART_YAML)
    (root / "values.yaml").write_text("a: 1\n")
    return root


def _refused(result: subprocess.CompletedProcess[str], code: int, message: str) -> None:
    assert result.returncode == code, result.stderr
    assert "Traceback" not in result.stderr + result.stdout
    assert message in result.stderr


class _Filler(io.RawIOBase):
    def __init__(self, size: int) -> None:
        self.left = size

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:  # type: ignore[no-untyped-def]
        count = min(len(buffer), self.left)
        buffer[:count] = b"#" * count
        self.left -= count
        return count


def test_gzip_bomb_beyond_default_stream_limit_is_refused(tmp_path: Path) -> None:
    size = chart_loader.MAX_ARCHIVE_STREAM_SIZE * 2
    target = tmp_path / "bomb.tgz"
    with (
        target.open("wb") as raw,
        gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=1) as compressed,
        tarfile.open(fileobj=compressed, mode="w|") as tar,
    ):
        info = tarfile.TarInfo("hostile/Chart.yaml")
        info.size = len(CHART_YAML)
        tar.addfile(info, io.BytesIO(CHART_YAML))
        info = tarfile.TarInfo("hostile/values.yaml")
        info.size = size
        tar.addfile(info, io.BufferedReader(_Filler(size), 1 << 20))
    assert target.stat().st_size < chart_loader.MAX_ARCHIVE_INPUT_SIZE // 16  # a real bomb

    _refused(_cli(target, cwd=tmp_path), 3, "Chart archive too large (payload safety limit)")


def test_archive_member_count_beyond_default_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "members.tgz"
    with tarfile.open(target, "w:gz") as tar:
        info = tarfile.TarInfo("hostile/Chart.yaml")
        info.size = len(CHART_YAML)
        tar.addfile(info, io.BytesIO(CHART_YAML))
        for index in range(chart_loader.MAX_ARCHIVE_MEMBERS + 1):
            tar.addfile(tarfile.TarInfo(f"hostile/templates/f{index}.yaml"), io.BytesIO(b""))

    _refused(_cli(target, cwd=tmp_path), 3, "Chart archive contains too many entries")


@pytest.mark.parametrize("style", ["flow", "block"])
def test_values_nesting_depth_boundary_at_default_limit(tmp_path: Path, style: str) -> None:
    chart = _chart(tmp_path / "chart")

    def nested(depth: int) -> str:
        if style == "flow":
            return "a: " + "[" * depth + "]" * depth + "\n"
        return "".join(" " * i + f"k{i}:\n" for i in range(depth)) + " " * depth + "x: 1\n"

    limit = yaml_loader.MAX_DEPTH
    within, beyond = tmp_path / "within.yaml", tmp_path / "beyond.yaml"
    within.write_text(nested(limit - 8))
    beyond.write_text(nested(limit + 8))

    accepted = _cli(chart, "-f", within, cwd=tmp_path)
    assert accepted.returncode == 0, accepted.stderr
    _refused(_cli(chart, "-f", beyond, cwd=tmp_path), 1, "YAML exceeds depth or node limit")


def test_deeply_nested_set_json_is_refused_without_traceback(tmp_path: Path) -> None:
    chart = _chart(tmp_path / "chart")
    payload = '{"a":' * 10_000 + "1" + "}" * 10_000

    result = _cli(chart, "--set-json", f"a={payload}", cwd=tmp_path)

    assert result.returncode == 1, result.stderr
    assert "Traceback" not in result.stderr
    assert payload not in result.stderr


def test_values_file_over_default_size_limit_is_refused(tmp_path: Path) -> None:
    chart = _chart(tmp_path / "chart")
    big = tmp_path / "big.yaml"
    big.write_text("# " + "x" * yaml_loader.MAX_INPUT_BYTES + "\na: 1\n")

    _refused(_cli(chart, "-f", big, cwd=tmp_path), 1, "exceeds 8 MiB size limit")
