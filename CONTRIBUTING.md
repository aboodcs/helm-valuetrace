# Contributing

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
export HELM_BIN="$(command -v helm)"        # as CI does; some tests need it
pytest -n auto && (cd tui && pytest -n auto)  # the engine, then the terminal app
ruff check src tests tui scripts && ruff format --check src tests tui scripts
```

| Folder | What belongs there |
| --- | --- |
| `src/helm_valuetrace/` | the engine and its command line; `history/` is the Git part |
| `tui/` | the terminal app ([its rules](tui/README.md)) |
| `tests/`, `tui/tests/` | the tests; `tests/fixtures/` holds small charts for them |
| `docs/guide/` | one page for each feature |
| `scripts/` | tools for this repository: pictures, the feature table, the pre-push check |
| `bin/`, `plugin.yaml`, `install-local.sh`, `scripts/install.sh` | the Helm plugin |

- Every fix comes with a test that fails without it.
- Never weaken a test or a safety check without saying why in the commit.
- Nothing goes into the docs that you did not run. The pictures in `docs/images/` are made from
  the real programs with `python scripts/make_screenshots.py` (`hero.svg` and `precedence.svg` are
  drawings; a test compares their text with the program), and `docs/FEATURES.md` with
  `python scripts/make_features.py`.

CI runs both suites on the oldest and the newest Python, with Helm 3 and Helm 4. Every version in
between is tested before a release.

`sh scripts/install_hooks.sh` installs a check that stops a push with a secret in it, or to a
remote that is not on this clone's list (`git config --add valuetrace.allowedRemote OWNER/NAME`).
