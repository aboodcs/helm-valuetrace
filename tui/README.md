# The terminal app (`vt`, `valuetrace-tui`)

How to use it: [docs/guide/terminal-app.md](../docs/guide/terminal-app.md). It is part of the
`helm-valuetrace` package and the Helm plugin; this folder cannot be installed alone.

| Folder | What is in it |
| --- | --- |
| `src/valuetrace_tui/core/` | what the screens show, without any screen: analysis, unused values, problems, history |
| `src/valuetrace_tui/ui/` | the screens, built with [Textual](https://textual.textualize.io/) |
| `src/valuetrace_tui/demo/` | the built-in demo chart; `core/demo.py` gives it its Git history |
| `tests/` | tests, with the saved screens in `tests/screens/` |
| `examples/` | charts for the tests |

Three rules:

- **The engine decides.** The app never merges values or works out a source itself. Every engine
  function it uses is imported in `core/engine_api.py`, and only there.
- **Every value on a screen goes through the engine's redaction** (`Analysis.show`,
  `Analysis.preview`), and is escaped, so it cannot send codes to the terminal.
- **Every key does something you can see.** `ui/keys.py` is the one table of keys; Help, the
  bottom bar and [docs/FEATURES.md](../docs/FEATURES.md) are made from it.

```bash
cd tui && python -m pytest -n auto
VALUETRACE_UPDATE_SCREENS=1 python -m pytest -k saved_one   # after an intended change of a screen
```

The tests use the real engine and compare with real `helm template` output when Helm is
installed. The screens are driven without a terminal, and the app is also started in a real
pseudo-terminal.
