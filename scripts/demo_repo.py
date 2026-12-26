"""The demo chart with a Git history, for the pictures and videos of ``history``.

    python scripts/demo_repo.py FOLDER

Five commits with fixed authors and dates. Production went from 5 replicas to 2 when Omar
"cleaned up" prod.yaml; git blame names Lina, who had raised the chart's default before.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

DEMO = Path(__file__).resolve().parents[1] / "tui" / "src" / "valuetrace_tui" / "demo" / "shop"

DEFAULTS = """\
# Defaults of the shop chart
replicaCount: 1
image:
  repository: nginx
  tag: "1.25"
service:
  port: 80
ingress:
  enabled: false
  host: shop.example.com
database:
  password: change-me
"""
PROD = """\
# Production
replicaCount: 5
image:
  tag: "1.25"
ingress:
  enabled: true
"""
COMMITS = [
    ("Sara", "2026-11-02T09:12:00", "Add the shop chart",
     {"values.yaml": DEFAULTS, "prod.yaml": PROD}),
    ("Lina", "2026-11-09T14:30:00", "Raise the default replicas",
     {"values.yaml": DEFAULTS.replace("replicaCount: 1", "replicaCount: 2")}),
    ("Sara", "2026-11-18T10:05:00", "Release 1.26", {"prod.yaml": PROD.replace("1.25", "1.26")}),
    ("Omar", "2026-12-01T16:47:00", "Clean up prod values",
     {"prod.yaml": PROD.replace("1.25", "1.26").replace("replicaCount: 5\n", "")}),
    ("Lina", "2026-12-08T11:20:00", "Release 1.27",
     {"prod.yaml": PROD.replace("1.25", "1.27").replace("replicaCount: 5\n", "")}),
]  # fmt: skip


def build(folder: Path) -> Path:
    """Create the repository in *folder*, which must not exist yet."""
    shutil.copytree(DEMO, folder)
    subprocess.run(["git", "init", "-q", "-b", "main", str(folder)], check=True)
    for author, date, subject, files in COMMITS:
        for name, text in files.items():
            (folder / name).write_text(text, encoding="utf-8")
        environment = {
            **os.environ,
            "GIT_AUTHOR_NAME": author,
            "GIT_AUTHOR_EMAIL": f"{author.lower()}@example.com",
            "GIT_COMMITTER_NAME": author,
            "GIT_COMMITTER_EMAIL": f"{author.lower()}@example.com",
            "GIT_AUTHOR_DATE": f"{date}+00:00",
            "GIT_COMMITTER_DATE": f"{date}+00:00",
        }
        git = ["git", "-C", str(folder), "-c", "commit.gpgSign=false"]
        subprocess.run([*git, "add", "-A"], check=True, env=environment)
        subprocess.run([*git, "commit", "-q", "-m", subject], check=True, env=environment)
    return folder


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: python scripts/demo_repo.py FOLDER")
    print(f"wrote {build(Path(sys.argv[1]))}")
