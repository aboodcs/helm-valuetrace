# Install Helm ValueTrace

You need **Python 3.10 or newer** on **Linux**. macOS should work but is not tested yet; on Windows, use
WSL. Helm 3 or 4 is needed only for some features: see [below](#which-helm-it-follows).

## From PyPI

One install gives you both programs, `helm-valuetrace` (commands) and `vt` (the terminal app, also
called `valuetrace-tui`). Pick one line:

```bash
pip install helm-valuetrace
pipx install helm-valuetrace                      # in its own environment
uv tool install helm-valuetrace                   # the same with uv
uvx --from helm-valuetrace vt                     # try the app without installing it
```

Check it with `helm-valuetrace --version` and `vt --check`. Update with
`pip install --upgrade helm-valuetrace`. Do not stay on 0.3.0rc7: it can use a lot of memory.

VirusTotal's command-line tool is also called `vt`. If you use it, install ValueTrace in its own
virtual environment, so that it does not take that name, and run `valuetrace-tui`.

## As a Helm plugin

Helm 4 checks plugin signatures and a Git source has none, so it needs `--verify=false`. Helm 3 has no
such flag, so leave it out there:

```bash
helm plugin install https://github.com/aboodcs/helm-valuetrace --verify=false   # Helm 4
helm plugin install https://github.com/aboodcs/helm-valuetrace                  # Helm 3
helm plugin update valuetrace                     # later, to get the newest version
```

```bash
helm valuetrace CHART -f values-prod.yaml         # where each value comes from
helm valuetrace tui                               # the terminal app
vt                                                # the same, shorter
```

The plugin brings its own copy of everything, the terminal app included. Check it with
`helm valuetrace --version` and `helm valuetrace tui --check`.

It also puts a small `vt` command in `~/.local/bin` (or in `$VALUETRACE_BIN_DIR`), so `vt` works from
any folder. It never replaces a `vt` that is not its own: if VirusTotal's is on your PATH, use
`helm valuetrace tui`. After `helm plugin uninstall valuetrace`, a `vt` left behind says how to remove
it.

## From a clone

```bash
git clone https://github.com/aboodcs/helm-valuetrace.git
cd helm-valuetrace
python3 -m venv .venv && . .venv/bin/activate
pip install .
```

From the same folder, `./install-local.sh` installs the Helm plugin and `./uninstall-local.sh` removes it
together with its `vt` command.

## Which Helm it follows

ValueTrace uses the rules of the `helm` on your `PATH`. Choose another binary with
`HELM_BIN=/path/to/helm`, or force the rules with `--helm-major-version 3` or `4`. Without Helm it
follows Helm 3 and says so. These need Helm: the unused-values check (`--usage`, `--where` and the
Unused view), the Helm plugin, and the advanced commands (without Helm they stop with status 3 and say
`INCONCLUSIVE`).

## Troubleshooting

| Message or symptom | Fix |
| --- | --- |
| `valuetrace-tui` or `vt`: `ValueTrace engine not importable (ModuleNotFoundError: No module named 'helm_valuetrace')` | Install the engine in the same environment: `pip install helm-valuetrace`. For development, from a clone: `pip install -e .`. Then run `valuetrace-tui --check`. |
| `vt: command not found` after the plugin install, which said `vt: ... is not on your PATH` | Add the folder as the install says (`echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.profile`, then open a new terminal), or use `helm valuetrace tui`. |
| `vt` opens another program, such as VirusTotal's. The install said `vt: another program called vt is on your PATH (...), perhaps VirusTotal's` | ValueTrace left that program alone. Use `helm valuetrace tui`. |
| `vt: the Helm ValueTrace plugin is not installed, so there is nothing to open.` | The plugin was removed with `helm plugin uninstall`. Install it again, or delete the shortcut with the `rm` command that `vt` prints. |
| `valuetrace-tui: command not found` (or `vt`) after `pip install helm-valuetrace` | Versions before 0.3.0rc7 on PyPI have only the command-line tool. Update with `pip install --upgrade helm-valuetrace`. |
| `valuetrace-tui needs an interactive terminal (stdin and stdout must be a TTY).` | Run it in a real terminal, or use `--report`, `--usage` or `--where`, which print text. |
| `Cannot map values: The chart could not be rendered: Error: ...` | Run `helm template CHART -f ...` yourself and fix the error it shows: ValueTrace renders with the same Helm. |
| `Cannot map values: Helm is not installed, so values cannot be rendered.` | Install Helm 3 or 4, or point `HELM_BIN` at it. |
| The wrong Helm version is used: `valuetrace-tui CHART --report` shows `Helm: v4.3.0` but you deploy with Helm 3, or `Error: Cannot determine configured Helm version` | Set `HELM_BIN=/path/to/helm`, or pass `--helm-major-version 3` or `4` (to `helm-valuetrace` and to the terminal app). |
| Helm 4: `Error: plugin source does not support verification. Use --verify=false to skip verification` | A Git source has no signature: add `--verify=false`. Helm 3 has no such flag. |
| pip: `Ignored the following versions that require a different python version: ... Requires-Python >=3.10` | Python 3.10 or newer is required. Check with `python3 --version`. |

More about the engine: [docs/engine-cli.md](engine-cli.md#troubleshooting).
