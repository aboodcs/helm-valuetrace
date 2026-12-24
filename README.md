<div align="center">

<h1>Helm ValueTrace</h1>

**Find the file and line behind every Helm value, before you deploy.**

[![CI](https://github.com/aboodcs/helm-valuetrace/actions/workflows/test.yaml/badge.svg)](https://github.com/aboodcs/helm-valuetrace/actions/workflows/test.yaml)
[![PyPI](https://img.shields.io/pypi/v/helm-valuetrace?color=3776ab)](https://pypi.org/project/helm-valuetrace/)
[![Artifact Hub](https://img.shields.io/badge/Artifact%20Hub-helm--valuetrace-417598)](https://artifacthub.io/packages/helm-plugin/helm-valuetrace/valuetrace)
![Helm 3 and 4](https://img.shields.io/badge/helm-3%20%7C%204-0f1689)
[![License: MIT](https://img.shields.io/badge/license-MIT-2ea44f)](https://github.com/aboodcs/helm-valuetrace/blob/main/LICENSE)

[Videos](#watch-it-work) ·
[Quick start](#quick-start) ·
[Features](#features) ·
[Use it in CI](#use-it-in-ci) ·
[Compare](#how-it-compares) ·
[Docs](#documentation)

<img src="https://raw.githubusercontent.com/aboodcs/helm-valuetrace/main/docs/images/hero.svg" width="100%" alt="Lines of values.yaml and prod.yaml traced to three answers: image.tag is 1.26, set by prod.yaml line 4; country is false, because YAML reads NO as false; imaage.pullPolicy changes nothing, because it is a typo of image">

</div>

You deploy with `values.yaml`, two or three `-f` files and a few `--set` flags. Production gets the
wrong image tag. Helm shows you the result, but not which file caused it.

**ValueTrace does.** It merges your values with the same rules as your Helm, remembers where each
one was set, and points at the line. It only reads files and never contacts a cluster.

## Watch it work

There are **two videos**, one for each way to use ValueTrace. Both have voice and captions, and every command in them really runs. Click a picture to download the video (12 MB).

| 💻 Video 1: the commands (CLI) | 🖥️ Video 2: the full-screen app (TUI) |
| :---: | :---: |
| <a href="https://github.com/aboodcs/helm-valuetrace/releases/download/v0.3.0rc7/helm-valuetrace-cli-tour.mp4"><img src="https://raw.githubusercontent.com/aboodcs/helm-valuetrace/main/docs/media/demo.gif" width="370" alt="Preview of video 1: the commands"></a> | <a href="https://github.com/aboodcs/helm-valuetrace/releases/download/v0.3.0rc7/helm-valuetrace-tui-tour.mp4"><img src="https://raw.githubusercontent.com/aboodcs/helm-valuetrace/main/docs/media/tui-preview.gif" width="370" alt="Preview of video 2: the full-screen app"></a> |
| **`helm-valuetrace`** · 9 minutes<br>Type a command, read the answer: who set a value, what is wrong, checks for CI | **`vt`** · 7 minutes<br>Everything on one screen: browse the values, filter, open files, compare setups |

<a name="install"></a>

## Quick start

```bash
pip install helm-valuetrace
vt                            # opens the terminal app; pick the built-in demo
```

Does pip say `externally-managed-environment`? Use pipx:

```bash
sudo apt install pipx && pipx ensurepath
pipx install helm-valuetrace
```

Open a new terminal, and you are ready. Now ask about your own chart:

```bash
helm-valuetrace CHART -f values-prod.yaml --explain image.tag
```

```text
Final value:
  1.26

Source history:
  values.yaml:5: 1.25 (default, overridden; image.tag)
  prod.yaml:4: 1.26 (values-file, contributing; image.tag)

Final winner:
  prod.yaml:4
```

Prefer a Helm plugin? Then the command is `helm valuetrace`:

```bash
helm plugin install https://github.com/aboodcs/helm-valuetrace --verify=false   # Helm 4
helm plugin install https://github.com/aboodcs/helm-valuetrace                  # Helm 3
```

You need Linux and Python 3.10 or newer. More ways to install are in the
[install guide](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/install.md).

## Features

### Browse everything in one screen

Every value, who set it, what it replaced, and the Kubernetes field it ends up in. Press `Enter`
to open the file at that line, `/` to filter, `q` to quit.

```bash
vt CHART -f values-prod.yaml
```

![The terminal app: every value on the left; on the right, who set the selected one, its history and where the chart uses it](https://raw.githubusercontent.com/aboodcs/helm-valuetrace/main/docs/images/png/tui-values.png)

### Find values that do nothing

ValueTrace renders the chart with your own `helm template` and follows each value into the
output. **NOT SEEN** means the value changed nothing: a typo, a leftover, or a setting behind a
switch that is off.

```bash
vt CHART -f values-prod.yaml --usage
```

![--usage: each value with the Kubernetes field it reaches, and three values marked NOT SEEN](https://raw.githubusercontent.com/aboodcs/helm-valuetrace/main/docs/images/png/usage.png)

### Catch mistakes that Helm accepts

Typos such as `imaage`, `NO` turning into `false`, a port that is a number in one file and text in
the next, schema errors. Each one comes with the line and a fix.

```bash
vt CHART -f values-prod.yaml --report
```

![--report: every value with its source, and three problems with an explanation and a fix](https://raw.githubusercontent.com/aboodcs/helm-valuetrace/main/docs/images/png/report.png)

### Compare two setups

See what changes between staging and production, or before and after a pull request, with the
source on both sides.

```bash
helm-valuetrace diff --before-chart CHART --after-chart CHART --after-values values-prod.yaml
```

### And when you need more

| I want to | Command |
| --- | --- |
| See only what was overridden | `helm-valuetrace CHART -f values-prod.yaml --only-overridden` |
| Know where one value ends up | `vt CHART -f values-prod.yaml --where image.tag` |
| Refuse `--set` overrides | `helm-valuetrace CHART -f values-prod.yaml --deny-cli-overrides` |
| Feed another tool | `helm-valuetrace CHART -f values-prod.yaml -o json` |
| Test a rendered change in depth | [`render-check`, `impact`, `diagnose`, `whynot`, `autopsy`](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/advanced.md) |

## Use it in CI

Stop a broken value before it is merged. The command exits with status **2** when it finds a problem.

```yaml
# .github/workflows/values.yaml
name: Check Helm values
on: pull_request
jobs:
  values:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: azure/setup-helm@v4
      - run: pip install helm-valuetrace
      - run: vt ./chart -f values-prod.yaml --report --fail-on warning
```

## How it compares

These tools answer different questions, and they work well together.

| | `helm get values` | `helm template` | [helm-diff](https://github.com/databus23/helm-diff) | ValueTrace |
| --- | :---: | :---: | :---: | :---: |
| Final values | ✅ | | | ✅ |
| Rendered manifests | | ✅ | | |
| What an upgrade changes in the cluster | | | ✅ | |
| **File and line behind each value** | | | | ✅ |
| **What each value replaced** | | | | ✅ |
| **Values the chart never uses** | | | | ✅ |
| **Typos and YAML traps, explained** | | | | ✅ |

## Try the demo from the command line

The repository has a small chart with two classic mistakes in `prod.yaml`
(`valuetrace-tui` is the long name of `vt`):

```bash
git clone https://github.com/aboodcs/helm-valuetrace.git
cd helm-valuetrace/tui/src/valuetrace_tui/demo/shop
helm-valuetrace . -f prod.yaml                  # where each value comes from
valuetrace-tui . -f prod.yaml --usage           # which values the chart never uses
valuetrace-tui . -f prod.yaml --report          # what is wrong
valuetrace-tui . -f prod.yaml                   # all of it in the terminal app (q quits)
```

## Safe by design

- **Read-only.** It never edits your charts or values and never reads your kubeconfig.
- **Secrets are hidden by default** in every view and report. They are found by rules, so check a report
  before you share it, and add your own rules with `--redact-path` and `--redact-pattern`.
- **Use it on charts you trust.** The unused-values check runs the chart's templates with `helm template`.

More in [SECURITY.md](https://github.com/aboodcs/helm-valuetrace/blob/main/SECURITY.md) and the [threat model](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/THREAT-MODEL.md).

## Documentation

| Guides | Reference |
| --- | --- |
| [Where values come from](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/guide/where-values-come-from.md) | [Every command, option and key](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/FEATURES.md) |
| [Unused values](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/guide/unused-values.md) | [Command line and Helm plugin](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/engine-cli.md) |
| [Problems and CI](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/guide/problems.md) | [Advanced commands](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/advanced.md) |
| [The terminal app](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/guide/terminal-app.md) | [Install guide](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/install.md) |
| [Comparing two setups](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/guide/compare.md) | [Changelog](https://github.com/aboodcs/helm-valuetrace/blob/main/CHANGELOG.md) |

## Troubleshooting

Copy, paste, done. Every other message is in the [install guide](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/install.md#troubleshooting).

**`vt: command not found`**

```bash
export PATH="$HOME/.local/bin:$PATH"
vt --check
```

**`vt` opens another program** (VirusTotal uses the same name)

```bash
valuetrace-tui --check        # the long name; with the Helm plugin: helm valuetrace tui
```

**Something is old or broken**

```bash
pip install --upgrade --force-reinstall helm-valuetrace
```

## Status

**Preview.** Version 0.3.0rc8 (engine) and 0.2.0a5 (terminal app). Every change is tested on Linux with
Python 3.10 to 3.14 and Helm 3 and 4. macOS should work but is not tested yet; on Windows, use WSL.
Options and output may still change before 1.0.

## Contributing

Found a value it gets wrong? [Open an issue](https://github.com/aboodcs/helm-valuetrace/issues) with a small chart: that is the most useful report there
is. To work on the code, start with [CONTRIBUTING.md](https://github.com/aboodcs/helm-valuetrace/blob/main/CONTRIBUTING.md).

If ValueTrace saved you a debugging session, a ⭐ helps other people find it.

[MIT](https://github.com/aboodcs/helm-valuetrace/blob/main/LICENSE) · Made by [Abdulrehman Abulaban](https://github.com/aboodcs)
