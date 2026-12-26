"""The built-in demo: a small shop chart with six commits and a mystery.

Production ran with 5 replicas and now has 2. ``git blame`` names Lina, who had raised the
chart's default weeks before. It was Omar: he "cleaned up" ``prod.yaml``. The files in
``demo/shop`` are the last commit; the older versions are made from them here. Authors, dates
and texts are fixed, so everybody gets the same commit names.
"""

from __future__ import annotations

import atexit
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

SHOP = Path(__file__).resolve().parents[1] / "demo" / "shop"
CASE = (
    "The shop ran 5 replicas in production. Now it runs 2.",
    "git blame says it was Lina. She says it was not her.",
    "Press 5 to see who did it, or any other key to look around first.",
)
_built: Path | None = None


def _commits() -> list[tuple[str, str, str, dict[str, str]]]:
    """(author, date, subject, files), oldest first."""
    defaults = (SHOP / "values.yaml").read_text(encoding="utf-8")
    prod = (SHOP / "prod.yaml").read_text(encoding="utf-8")
    before_norway = prod[: prod.index("country:")]
    cleaned = before_norway.replace("1.27", "1.26")
    release = cleaned.replace("image:", "replicaCount: 5\nimage:")
    first = release.replace("1.26", "1.25")
    one = defaults.replace("replicaCount: 2", "replicaCount: 1")
    return [
        ("Sara", "2026-11-02T09:12:00", "Add the shop chart",
         {"values.yaml": one, "prod.yaml": first}),
        ("Lina", "2026-11-09T14:30:00", "Raise the default replicas", {"values.yaml": defaults}),
        ("Sara", "2026-11-18T10:05:00", "Release 1.26", {"prod.yaml": release}),
        ("Omar", "2026-12-01T16:47:00", "Clean up prod values", {"prod.yaml": cleaned}),
        ("Lina", "2026-12-08T11:20:00", "Release 1.27", {"prod.yaml": before_norway}),
        ("Sara", "2026-12-10T08:55:00", "Open the shop in Norway", {"prod.yaml": prod}),
    ]  # fmt: skip


def build(folder: Path) -> Path:
    """Create the demo in *folder*, which must not exist yet. Without Git: only its files."""
    shutil.copytree(SHOP, folder)
    git = shutil.which("git")
    if git is None:
        return folder
    # Nothing of this computer's Git settings (hooks, signing, templates) may change the demo.
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    clean.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")

    def run(*words: str, **more: str) -> None:
        subprocess.run(
            [git, "-C", str(folder), *words],
            check=True,
            env={**clean, **more},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
        )

    try:
        run("init", "-q", "--template=", "--object-format=sha1")
        run("symbolic-ref", "HEAD", "refs/heads/main")
        for author, date, subject, files in _commits():
            for name, text in files.items():
                (folder / name).write_text(text, encoding="utf-8", newline="\n")
            who = {}
            for role in ("AUTHOR", "COMMITTER"):
                who[f"GIT_{role}_NAME"] = author
                who[f"GIT_{role}_EMAIL"] = f"{author.lower()}@example.com"
                who[f"GIT_{role}_DATE"] = f"{date}+00:00"
            run("add", "-A", **who)
            run("commit", "-q", "-m", subject, **who)
    except (OSError, subprocess.SubprocessError):  # an old Git: the demo works without history
        shutil.rmtree(folder / ".git", ignore_errors=True)
        for name in ("values.yaml", "prod.yaml"):
            shutil.copyfile(SHOP / name, folder / name)
    return folder


def folder() -> Path | None:
    """The demo of this run, made at its first use and deleted when the program ends."""
    global _built
    if _built is None and (SHOP / "Chart.yaml").is_file():
        temporary = tempfile.mkdtemp(prefix="valuetrace-demo-")
        atexit.register(shutil.rmtree, temporary, ignore_errors=True)
        _built = build(Path(temporary) / "shop")
    return _built


def is_demo(chart: Path) -> bool:
    return _built is not None and Path(chart).resolve() == _built.resolve()


def words(rest: list[str]) -> list[str]:
    """What ``vt demo REST`` runs in the demo's folder; alone it opens the app on production."""
    given = any(word in ("-f", "--values") or word.startswith("--values=") for word in rest)
    files = [] if given else ["-f", "prod.yaml"]
    if rest[:1] == ["history"]:
        return [*rest, *files]
    chart = [] if rest else ["."]
    return [*chart, *rest, *files, "--no-session"]
