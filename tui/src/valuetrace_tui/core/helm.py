"""Optional Helm binary detection. Helm is only used to learn its major version.

The ValueTrace engine needs the major version (3 or 4) because the two Helm
generations treat ``null`` defaults differently. The engine CLI reads it from
``HELM_BIN``, then from ``helm`` on PATH; this module does the same.
Nothing here contacts a cluster.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass


@dataclass(frozen=True)
class HelmInfo:
    major: int | None
    version: str | None
    binary: str | None
    note: str | None = None  # set when the major version could not be determined


def find_helm() -> str | None:
    """HELM_BIN, else helm on PATH. A relative PATH entry is never used: it could pick
    up a file named helm from a downloaded chart."""
    if configured := os.environ.get("HELM_BIN"):
        return configured
    found = shutil.which("helm")
    return found if found and os.path.isabs(found) else None


def detect_helm(override_major: int | None = None) -> HelmInfo:
    if override_major is not None:
        return HelmInfo(override_major, None, None, "Helm major version set explicitly")
    binary = find_helm()
    if not binary:
        return HelmInfo(None, None, None, "helm binary not found")
    try:
        proc = subprocess.run(
            [binary, "version", "--template", "{{.Version}}"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return HelmInfo(None, None, binary, "helm version could not be read")
    version = proc.stdout.strip()
    match = re.search(r"v?(\d+)(?:\.|$)", version)
    if proc.returncode != 0 or not match or int(match.group(1)) not in (3, 4):
        return HelmInfo(None, version or None, binary, "unsupported or unreadable Helm version")
    return HelmInfo(int(match.group(1)), version, binary)
