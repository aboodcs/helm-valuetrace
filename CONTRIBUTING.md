# Contributing

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]" -e "tui[dev]"
export HELM_BIN="$(command -v helm)"        # as CI does; some tests need it
pytest -q && (cd tui && pytest -q)          # engine, then the terminal app
ruff check src tests tui scripts && ruff format --check src tests tui scripts
```

- Every fix comes with a test that fails without it.
- Never remove or weaken a test or a safety check; explain every changed test in the commit.
- Nothing goes into the docs that you did not run. Pictures in `docs/images/` are made from
  the real programs with `python scripts/make_screenshots.py`.
- `docs/FEATURES.md` is generated: `python scripts/make_features.py`.
- Run the suites with both Helm 3 and Helm 4 (`HELM_BIN=/path/to/helm`).
