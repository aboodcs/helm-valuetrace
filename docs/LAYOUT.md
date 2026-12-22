# Where things go

| Folder | What belongs there |
| --- | --- |
| `src/helm_valuetrace/` | the engine and its command line |
| `tests/` | engine tests; `tests/fixtures/` small charts and files for them |
| `tui/` | the terminal app: `src/`, `tests/`, `examples/`, `scripts/` |
| `docs/` | documentation; `docs/guide/` one page per feature; `docs/images/` pictures made by `scripts/make_screenshots.py` |
| `examples/` | example charts used in the docs |
| `scripts/` | tools for this repository (pictures, videos, the feature table, the pre-push check, the diff benchmark) |
| `bin/`, `plugin.yaml`, `install-local.sh`, `uninstall-local.sh`, `scripts/install.sh`, `scripts/vt-launcher.sh`, `requirements.txt`, `requirements-tui.txt` | the Helm plugin and its `vt` command |

## Never in a repository

Secrets, keys, `.env` files, databases, private notes, receipts and audit evidence. Keep them
in `~/.valuetrace-private/` (mode 700), outside every repository. `.gitignore` refuses the
usual names, and the pre-push check stops a push that adds such a file or a line that looks
like a credential:

```bash
sh scripts/install_hooks.sh     # once per clone
```

The check also refuses every remote that is not on this clone's own allow-list (empty by
default, so every push is refused until you add one):

```bash
git config --add valuetrace.allowedRemote OWNER/NAME
```

`VT_ALLOW_PROTECTED=1` lets a push through anyway; it is for the owner only.
