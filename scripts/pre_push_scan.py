#!/usr/bin/env python3
"""Block a push that goes to a wrong place or carries a secret.

Used as a git pre-push hook (scripts/install_hooks.sh installs it):

    pre_push_scan.py REMOTE_NAME REMOTE_URL   < "local_ref local_sha remote_ref remote_sha" lines

1. The remote must be on the allow-list in this clone's own git settings. Every other remote
   is refused, and with no list every remote is refused. Add one with:

       git config --add valuetrace.allowedRemote OWNER/NAME

2. No commit that is pushed may add a file with a private name (.env, keys, databases) or a
   line that looks like a real credential (token formats with a fixed shape).

Findings name the file, the line and the kind of secret, never the secret itself.
VT_ALLOW_PROTECTED=1 lets a push through anyway; it is meant for the owner only.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

ALLOWED_KEY = "valuetrace.allowedRemote"
ZERO = "0" * 40

SECRETS = {
    "AWS access key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "GitHub token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36}\b"),
    "GitHub fine-grained token": re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}"),
    "private key": re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"),
    "Slack token": re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
    "Slack webhook": re.compile(r"hooks\.slack\.com/services/T[A-Za-z0-9]+/"),
    "Google API key": re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    "Stripe live key": re.compile(r"\bsk_live_[0-9a-zA-Z]{24,}"),
}
PRIVATE_NAMES = re.compile(
    r"(^|/)(\.env(\.[^/]*)?|id_(rsa|ed25519|ecdsa)|[^/]*\.(pem|key|p12|pfx|sqlite3?|db|kdbx))$"
)
EXAMPLES = re.compile(r"\.env\.example$")


def repository(url: str) -> str | None:
    """``owner/name`` of a GitHub remote, in https or ssh form; None for anything else."""
    match = re.match(
        r"^(?:https://(?:[^@/]+@)?github\.com/|ssh://git@github\.com/|git@github\.com:)"
        r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$",
        url.strip(),
    )
    return match.group(1).lower() if match else None


def allowed() -> set[str]:
    """``owner/name`` entries of the local allow-list (lower case); empty when none is set."""
    found = subprocess.run(
        ["git", "config", "--get-all", ALLOWED_KEY],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    return {line.strip().lower() for line in found.stdout.splitlines() if line.strip()}


def git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], capture_output=True, text=True, check=True, timeout=120
    ).stdout


def known(sha: str) -> bool:
    found = subprocess.run(
        ["git", "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True, check=False, timeout=60
    )
    return found.returncode == 0


def pushed_commits(remote: str, local_sha: str, remote_sha: str) -> list[str]:
    if remote_sha != ZERO and known(remote_sha):
        return git("rev-list", f"{remote_sha}..{local_sha}").split()
    # A new branch, or the remote has a commit this clone never fetched:
    # scan everything that no remote branch has.
    return git("rev-list", local_sha, "--not", f"--remotes={remote}").split()


def scan_commit(sha: str) -> list[str]:
    found = []
    names = git(
        "diff-tree", "--no-commit-id", "--root", "-r", "--diff-filter=AM", "--name-only", sha
    )
    for name in names.splitlines():
        if PRIVATE_NAMES.search(name) and not EXAMPLES.search(name):
            found.append(f"{sha[:10]} {name}: a file with a private name")
    current = None
    line_no = 0
    patch = git("show", "--format=", "--unified=0", "--no-color", "--no-ext-diff", sha)
    for line in patch.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
        elif line.startswith("@@"):
            match = re.search(r"\+(\d+)", line)
            line_no = int(match.group(1)) if match else 0
        elif line.startswith("+") and current:
            for kind, pattern in SECRETS.items():
                if pattern.search(line):
                    found.append(f"{sha[:10]} {current}:{line_no}: looks like a {kind}")
            line_no += 1
    return found


def main(argv: list[str], refs: str) -> int:
    if len(argv) < 3:
        print("usage: pre_push_scan.py REMOTE_NAME REMOTE_URL < refs", file=sys.stderr)
        return 2
    remote, url = argv[1], argv[2]
    override = os.environ.get("VT_ALLOW_PROTECTED") == "1"
    problems = []
    target = repository(url)
    permitted = allowed()
    if target not in permitted:
        shown = target or "a remote that is not on GitHub"
        rule = (
            f"only {', '.join(sorted(permitted))} are allowed"
            if permitted
            else f"no remote is allowed yet (git config --add {ALLOWED_KEY} OWNER/NAME)"
        )
        problems.append(f"push to {shown} refused: {rule}")
    for ref_line in refs.splitlines():
        parts = ref_line.split()
        if len(parts) != 4 or parts[1] == ZERO:
            continue  # a deleted branch carries nothing
        for sha in pushed_commits(remote, parts[1], parts[3]):
            problems += scan_commit(sha)
    if not problems:
        return 0
    for problem in problems:
        print(f"pre-push: {problem}", file=sys.stderr)
    if override:
        print("pre-push: VT_ALLOW_PROTECTED=1 is set, so the push goes on.", file=sys.stderr)
        return 0
    print(
        "pre-push: push stopped. Remove the file or the secret from the commits.", file=sys.stderr
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv, sys.stdin.read()))
