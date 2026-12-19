#!/usr/bin/env sh
# Run the TUI test suite inside the repository's .venv. Tests that need Helm run when
# `helm` is on PATH (or HELM_BIN is set) and are skipped otherwise.
set -eu
cd "$(dirname "$0")/.."
VENV="../.venv"
[ -x "$VENV/bin/python" ] || { echo "Run tui/scripts/install.sh first." >&2; exit 1; }
exec "$VENV/bin/python" -m pytest "$@"
