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
uvx --from helm-valuetrace vt demo                # try it on an example, without installing it
```

Check it, and update it later:

```bash
vt --check
pip install --upgrade helm-valuetrace
```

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
Unused view) and the Helm plugin. `history` needs Git.

## Troubleshooting

Find your message, then copy the lines below it.

### `error: externally-managed-environment`

Your system does not let pip install programs directly. Use pipx, then open a new terminal:

```bash
sudo apt install pipx && pipx ensurepath
pipx install helm-valuetrace
```

### `vt: command not found`

Bash:

```bash
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc && source ~/.bashrc
vt --check
```

Zsh:

```bash
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.zshrc && source ~/.zshrc
vt --check
```

Still not found? An old version does not have it, so update:

```bash
pip install --upgrade helm-valuetrace
```

### `vt` opens another program

VirusTotal's tool has the same name. Use the long name, or the Helm plugin:

```bash
valuetrace-tui
helm valuetrace tui
```

### `Requires-Python >=3.10`

Your Python is too old. [uv](https://docs.astral.sh/uv/getting-started/installation/) brings its own Python, so nothing else on your system changes:

```bash
uv tool install --python 3.12 helm-valuetrace
```

### `plugin source does not support verification`

You have Helm 4. Add `--verify=false`:

```bash
helm plugin install https://github.com/aboodcs/helm-valuetrace --verify=false
```

### `the Helm ValueTrace plugin is not installed, so there is nothing to open`

The plugin was removed and its shortcut stayed. Install the plugin again:

```bash
helm plugin install https://github.com/aboodcs/helm-valuetrace --verify=false   # Helm 4
helm plugin install https://github.com/aboodcs/helm-valuetrace                  # Helm 3
```

### `ValueTrace engine not importable`

```bash
pip install --upgrade --force-reinstall helm-valuetrace
vt --check
```

### `Helm is not installed, so values cannot be rendered`

[Install Helm](https://helm.sh/docs/intro/install/). If you have it in another folder, say where:

```bash
export HELM_BIN=/path/to/helm
vt --check
```

### `The chart could not be rendered`

Helm itself cannot render the chart. Most often its dependencies are missing:

```bash
helm dependency build CHART
helm template CHART -f values-prod.yaml           # shows the real error
```

### The wrong Helm version, or `Cannot determine configured Helm version`

Say which rules you deploy with:

```bash
vt CHART -f values-prod.yaml --helm-major-version 3
```

### `is not in a Git repository`

`vt history` reads the commits of the repository that holds the chart. Run it in your clone, not on a
copy or an unpacked `.tgz`. In CI fetch every commit (`fetch-depth: 0` with `actions/checkout`).

### `needs an interactive terminal`

You are in a script or in CI. Print text instead:

```bash
vt CHART -f values-prod.yaml --report
```

### Something else?

[Open an issue](https://github.com/aboodcs/helm-valuetrace/issues) and paste what this prints:

```bash
vt --check
```
