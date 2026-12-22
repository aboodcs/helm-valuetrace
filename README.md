<div align="center">

# Helm ValueTrace

**Know where every Helm value comes from, which ones your chart never uses, and what is wrong with them, before you deploy.**

![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-3776ab)
![Helm 3 and 4](https://img.shields.io/badge/helm-3%20%7C%204-0f1689)
![Tested on Linux](https://img.shields.io/badge/tested%20on-linux-555)
![Read-only](https://img.shields.io/badge/changes%20your%20files-never-2ea44f)
![License MIT](https://img.shields.io/badge/license-MIT-blue)
![Status: preview](https://img.shields.io/badge/status-preview-orange)

[Install](#install) ·
[Try it in 60 seconds](#try-it-in-60-seconds) ·
[Video tour](#video-tour) ·
[Features](#features) ·
[Compared with other tools](#compared-with-other-tools) ·
[Docs](#documentation) ·
[FAQ](#faq)

![A 30-second demo: where each value comes from, values the chart never uses, problems with fixes, the terminal app, and comparing two setups](https://raw.githubusercontent.com/aboodcs/helm-valuetrace/main/docs/media/demo.gif)

</div>

> **Preview.** Version 0.3.0rc6 (engine) and 0.2.0a3 (terminal app). It is tested on Linux
> with Helm 3 and 4 and is safe to use (read-only), but options and output may still change
> before 1.0. Feedback and bug reports are very welcome.

---

## Why

A real chart is deployed with a stack of values: the chart's `values.yaml`, then
`-f common.yaml -f prod.yaml`, then a few `--set` flags from CI. When something is wrong in
production, Helm shows you the final result and nothing else. You are left asking:

- **Where did this value come from?** Which file, which line, and what did it replace?
- **Is this value even used?** Or did a typo like `imaage:` make Helm ignore it, without a word?
- **What is wrong?** `country: NO` is the boolean `false` in YAML. A port is a string in one file
  and a number in another. A key the chart does not know.

Helm ValueTrace answers these three questions with one command. It merges the values **exactly
like the Helm you have installed** (Helm 3 or Helm 4 rules), keeps the file and line of every
assignment, and explains each problem in plain words.

![How it works: your values files and flags go in; ValueTrace merges them like Helm, traces each assignment, checks for problems, tests what the chart uses, and hides secrets; out come the answers](https://raw.githubusercontent.com/aboodcs/helm-valuetrace/main/docs/images/png/overview.png)

It is **local and read-only**: it never changes your files, never reads your kubeconfig, and never
contacts a cluster. Secrets are hidden by default.

## Install

You need **Python 3.10 or newer** on **Linux** (macOS should work but is not tested yet). **Helm 3 or 4** is needed only for the
unused-values check (it runs `helm template`).

**Option 1: the command-line tool from PyPI.** The quickest start:

```bash
pip install helm-valuetrace
helm-valuetrace CHART -f values-prod.yaml      # where each value comes from
```

`pip install helm-valuetrace` installs only the `helm-valuetrace` command. The terminal app and
its `vt` shortcut are not on PyPI: they come with the Helm plugin (option 4), or from a clone
(options 2 and 3).

**Option 2: clone and install.** Recommended for the walkthrough, because it includes the demo
chart used below.

```bash
git clone https://github.com/aboodcs/helm-valuetrace.git
cd helm-valuetrace
python3 -m venv .venv && . .venv/bin/activate
pip install . ./tui
```

**Option 3: install the commands for your user with [pipx](https://pipx.pypa.io).** No clone needed.

```bash
pipx install "helm-valuetrace @ git+https://github.com/aboodcs/helm-valuetrace.git"
pipx inject --include-apps helm-valuetrace \
  "valuetrace-tui @ git+https://github.com/aboodcs/helm-valuetrace.git#subdirectory=tui"
```

**Option 4: as a Helm plugin** (`helm valuetrace ...`), from a clone. It brings its own copy
of everything, the terminal app included:

```bash
./install-local.sh            # remove it again with ./uninstall-local.sh
helm valuetrace CHART -f values-prod.yaml      # where each value comes from
helm valuetrace tui                            # the terminal app, full screen (Ctrl+Q quits)
vt                                             # the same, shorter
```

The plugin install also puts a small `vt` command in `~/.local/bin` (or in
`$VALUETRACE_BIN_DIR`), so `vt` and `vt CHART -f FILE` work from any folder. It never replaces
a `vt` that is not its own, and `./uninstall-local.sh` removes it. After
`helm plugin uninstall valuetrace`, a `vt` left behind says how to remove it. VirusTotal's
command-line tool is also called `vt`: if one is on your PATH, the plugin leaves it alone and
you use `helm valuetrace tui` instead.

Or let Helm fetch it from GitHub. Helm 4 checks plugin signatures and a Git source has
none, so it needs `--verify=false`; Helm 3 has no such flag, so leave it out there:

```bash
helm plugin install https://github.com/aboodcs/helm-valuetrace --verify=false   # Helm 4
helm plugin install https://github.com/aboodcs/helm-valuetrace                  # Helm 3
helm plugin update valuetrace                  # later, to get the newest version
```

Check the install with `helm-valuetrace --version` and `valuetrace-tui --check`.
You can also download the code as a ZIP from the green **Code** button on GitHub, unpack it, and
follow option 2 from the unpacked folder.

## Try it in 60 seconds

The repository has a small demo chart, `shop`, with mistakes that Helm accepts in silence.
From the cloned folder:

<!-- quickstart: tui/tests/test_readme.py runs every command of this block -->
```bash
cd tui/src/valuetrace_tui/demo/shop
helm-valuetrace . -f prod.yaml                  # where each value comes from
valuetrace-tui . -f prod.yaml --usage           # which values the chart never uses
valuetrace-tui . -f prod.yaml --report          # what is wrong
valuetrace-tui . -f prod.yaml                   # the same in the terminal app (q quits)
```
<!-- /quickstart -->

`prod.yaml` has two classic mistakes: a typo (`imaage`) that Helm accepts without a word, and
`country: NO`, which YAML reads as `false`. Every view finds both.

## Video tour

Two narrated tours with captions (9 and 7 minutes), recorded from the real programs on the
demo chart, the examples and a real public chart. Every command and key press really runs.

| Tour | What it shows |
| --- | --- |
| **[The command line](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/media/helm-valuetrace-cli-tour.mp4)** | Install, where values come from, layered files, every `--set` flag, Helm 3 vs Helm 4, CI policies, secrets, JSON, unused values, the report, `diff`, a real chart, the Helm plugin, and the advanced investigations |
| **[The terminal app](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/media/helm-valuetrace-tui-tour.mp4)** | Choosing a chart and files, the five views, filters, the tree, opening files, commands, comparing two setups, tricky merges, a real chart, and safety |

![The terminal app in action: the five views and the filter](https://raw.githubusercontent.com/aboodcs/helm-valuetrace/main/docs/media/tui-preview.gif)

## Features

### 1. Where does each value come from?

Every final value, with the file and line that set it. Give the files in the same order as to
`helm -f`: a later file beats an earlier one, and `--set` beats every file.

```bash
helm-valuetrace CHART -f values-prod.yaml
helm-valuetrace CHART -f values-prod.yaml --explain image.tag
helm-valuetrace CHART -f values-prod.yaml --set replicaCount=7 --explain replicaCount
```

![helm-valuetrace: every final value with the file and line that set it](https://raw.githubusercontent.com/aboodcs/helm-valuetrace/main/docs/images/png/cli-trace.png)

`--explain KEY` tells the full story of one value: every assignment in order, which ones were
replaced, and the winner.

![--explain: the chart default 1.25 is replaced by prod.yaml line 4](https://raw.githubusercontent.com/aboodcs/helm-valuetrace/main/docs/images/png/cli-explain.png)

All of Helm's value flags work (`--set`, `--set-string`, `--set-json`, `--set-file`,
`--set-literal`), including list indexes such as `list[1]=x` and escaped dots such as `a\.b=1`.

### 2. Which values does the chart never use?

ValueTrace renders the chart with your own `helm template` and follows every value into the
rendered Kubernetes objects. A value marked **NOT SEEN** changes no rendered field: it is a typo,
a leftover, or it is used only under a condition that is off. Check before you delete it.

```bash
valuetrace-tui CHART -f values-prod.yaml --usage
valuetrace-tui CHART -f values-prod.yaml --where image.tag
```

![--usage: where each value ends up in the rendered objects, and the ones that are NOT SEEN](https://raw.githubusercontent.com/aboodcs/helm-valuetrace/main/docs/images/png/usage.png)

`--where KEY` answers both questions for one value: who sets it, and which Kubernetes field it
ends up in.

### 3. What is wrong?

A report of every value, who set it, and each problem with a plain explanation and a fix:
YAML booleans (`NO`, `yes`, `on`), unknown keys and typos, types that change between files,
JSON-schema errors, and more.

```bash
valuetrace-tui CHART -f values-prod.yaml --report
valuetrace-tui CHART -f values-prod.yaml --report --fail-on warning
```

![--report: every value, who set it, and the problems with a plain explanation](https://raw.githubusercontent.com/aboodcs/helm-valuetrace/main/docs/images/png/report.png)

**In CI**, `--fail-on warning` (or `error`) exits with status **2** when a problem is found, so the
pipeline stops before a broken value reaches production.

### 4. The terminal app

Everything on one screen, driven by the keyboard. Run `valuetrace-tui CHART -f FILE`, or just
`valuetrace-tui` to pick a chart and its files. With the Helm plugin, the same is
`helm valuetrace tui` (and `helm valuetrace tui CHART -f FILE`), or just `vt`.

| Key | View | What you see |
| --- | --- | --- |
| `1` | **Values** | Every value; the details show its type, source, history and where it is used |
| `2` | **Unused** | Only the values that change nothing in the rendered chart |
| `3` | **Problems** | Each problem, why it matters, and where it is |
| `4` | **Sources** | The files in the order Helm reads them |
| `5` | **Help** | Every key on one page |

`/` filters, `Enter` opens the file at the line that set the value, `Tab` moves to the details,
`Esc` goes back, and `q` quits.

![View 1, Values: every value on the left; on the right, the file and line that set the selected one, its history and where the chart uses it](https://raw.githubusercontent.com/aboodcs/helm-valuetrace/main/docs/images/png/tui-values.png)

<table>
<tr>
<td><img src="https://raw.githubusercontent.com/aboodcs/helm-valuetrace/main/docs/images/png/tui-unused.png" alt="View 2, Unused: the values that change nothing in the rendered chart"></td>
<td><img src="https://raw.githubusercontent.com/aboodcs/helm-valuetrace/main/docs/images/png/tui-problems.png" alt="View 3, Problems: each problem with why it matters and where it is"></td>
</tr>
<tr>
<td align="center"><b>2 Unused</b></td>
<td align="center"><b>3 Problems</b></td>
</tr>
</table>

### 5. Compare two setups

`diff` shows what changes between two sets of values (staging and production, or a branch
before and after a pull request), with the winning source on each side.

```bash
helm-valuetrace diff --before-chart CHART --after-chart CHART --after-values values-prod.yaml
```

![diff: each changed key with its value and source before and after](https://raw.githubusercontent.com/aboodcs/helm-valuetrace/main/docs/images/png/cli-diff.png)

### 6. For scripts and other tools

```bash
helm-valuetrace CHART -f values-prod.yaml -o json
helm-valuetrace CHART -f values-prod.yaml --path image -o yaml
```

`-o json` and `-o yaml` give the same answers in a stable format; `--path` limits the output to
one part of the values, for scripts and CI jobs.

### Advanced

`render-check`, `impact`, `diagnose`, `whynot` and `autopsy` go deeper into rendered output and
into what a values change does. See [docs/advanced.md](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/advanced.md).

## Compared with other tools

Helm ValueTrace works on the **values**, before anything is deployed. It complements these
well-known tools rather than replacing them:

| Tool | What it answers | How ValueTrace differs |
| --- | --- | --- |
| `helm template` / `helm get values` | The final rendered output or the final values | Shows **how** each value got there (file, line, what it replaced) and which ones change nothing |
| [helm-diff](https://github.com/databus23/helm-diff) | What an upgrade would change in the rendered objects of a release in the cluster | Needs no cluster; explains the change at the level of values and their sources |
| [helm-docs](https://github.com/norwoodj/helm-docs) | Documentation of a chart's `values.yaml` | Checks *your* values against the chart: unknown keys, typos, unused values, type changes |
| [kubeconform](https://github.com/yannh/kubeconform) | Whether rendered manifests match the Kubernetes schemas | Finds mistakes that render into valid YAML anyway, such as `country: NO` becoming `false` |

## Safety

- **Read-only.** It never edits your charts or values files. Besides temporary files for
  rendering, the only write is the terminal app's optional session memory
  (`~/.config/valuetrace-tui/session.json`: chart paths and file order, never values). Turn it off
  with `--no-session`; delete it with `--clear-session`.
- **Secrets are hidden by default** (`<redacted>`) everywhere, based on the key name. Add your
  own with `--redact-path` and `--redact-pattern`. `--no-redact` turns this off (the terminal app
  then shows a `REDACTION OFF` warning); do not use it when sharing output.
- **No cluster contact.** No kubeconfig is read and nothing talks to Kubernetes.
- **Only run it on charts you trust.** `--usage`, `--where` and the Unused view run
  `helm template`, which executes the chart's templates (functions such as `getHostByName` can
  make DNS lookups).

Details: [SECURITY.md](https://github.com/aboodcs/helm-valuetrace/blob/main/SECURITY.md) and [docs/THREAT-MODEL.md](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/THREAT-MODEL.md).

## Documentation

| Topic | Page |
| --- | --- |
| Where a value comes from | [docs/guide/where-values-come-from.md](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/guide/where-values-come-from.md) |
| Unused values | [docs/guide/unused-values.md](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/guide/unused-values.md) |
| Problems and CI | [docs/guide/problems.md](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/guide/problems.md) |
| The terminal app | [docs/guide/terminal-app.md](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/guide/terminal-app.md) |
| Comparing two setups | [docs/guide/compare.md](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/guide/compare.md) |
| Every command, option and key | [docs/FEATURES.md](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/FEATURES.md) |
| Helm plugin and engine reference | [docs/engine-cli.md](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/engine-cli.md) |
| Advanced commands | [docs/advanced.md](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/advanced.md) |
| Where everything is in this repository | [docs/LAYOUT.md](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/LAYOUT.md) |

## FAQ

**Does it change my files or my cluster?** No. It only reads your chart and values files, and it
never contacts a cluster.

**Is it the same as `helm template`?** No. `helm template` shows the result; ValueTrace shows how
each value got there and which ones have no effect. Its merged values were compared with real
Helm 3 and Helm 4 on public charts such as argo-cd, cert-manager, traefik and
kube-prometheus-stack.

**Which Helm rules does it use?** The rules of the `helm` on your `PATH`. Choose another binary with
`HELM_BIN=/path/to/helm`, or force the rules with `--helm-major-version 3` or `4`.

**Can it read a chart archive (`.tgz`)?** `helm-valuetrace` reads it directly
(`helm-valuetrace chart-1.0.0.tgz -f prod.yaml`). The terminal app (`valuetrace-tui`) needs the
folder in this preview: unpack it first (`tar xzf chart.tgz`).

**Does it work on macOS or Windows?** It is tested on Linux. macOS should work but is not tested
yet. On Windows, use WSL.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `valuetrace-tui` says the engine is missing or incompatible | Install the engine first (`pip install .` in the repository root), then run `valuetrace-tui --check`. |
| `valuetrace-tui` says it needs an interactive terminal | Run it in a real terminal, or use `--report`, `--usage` or `--where`. |
| A chart "cannot be rendered" in `--usage` | Run `helm template CHART -f ...` yourself; if Helm fails, ValueTrace cannot render it either. |
| The wrong Helm version is used | Set `HELM_BIN=/path/to/helm`, or pass `--helm-major-version 3` or `4`. |
| `valuetrace-tui`: `Not a directory ... chart archives are not supported` | Unpack the `.tgz` and pass the folder, or use `helm-valuetrace`, which reads archives. |
| Python is too old | Python 3.10 or newer is required. |

More: [docs/engine-cli.md](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/engine-cli.md#troubleshooting).

## Contributing

Bug reports and pull requests are welcome. See [CONTRIBUTING.md](https://github.com/aboodcs/helm-valuetrace/blob/main/CONTRIBUTING.md) for the
development setup. In short:

```bash
pip install -e ".[dev]" -e "./tui[dev]"
pytest -q                     # engine, from the repository root
cd tui && pytest -q           # terminal app (several minutes)
ruff check . && ruff format --check .
```

The pictures and the videos are made from the real programs by `scripts/make_screenshots.py`,
`scripts/make_media.py`, `scripts/make_tours.py` and `scripts/make_demo_gif.py`. Release notes are in
[CHANGELOG.md](https://github.com/aboodcs/helm-valuetrace/blob/main/CHANGELOG.md).

## License

[MIT](https://github.com/aboodcs/helm-valuetrace/blob/main/LICENSE). Made by Abdulrehman Abulaban. If Helm ValueTrace saved you an hour of
debugging, a star on GitHub helps other people find it.
