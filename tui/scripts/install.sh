#!/usr/bin/env sh
# Create an isolated virtualenv (.venv in the repository root) with the ValueTrace
# engine (src/) and the TUI (tui/src/), one editable package, plus test tools.
# Nothing outside the repository is modified.
set -eu
cd "$(dirname "$0")/../.."
PY="${PYTHON:-python3}"
"$PY" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' ||
  { echo "Python 3.10 or newer is required." >&2; exit 1; }
"$PY" -m venv .venv
# shellcheck disable=SC1091
. .venv/bin/activate
pip install --quiet -e ".[dev]"
valuetrace-tui --check
echo "Installed. Activate with:  . .venv/bin/activate"
