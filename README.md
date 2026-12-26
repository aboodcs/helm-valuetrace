<div align="center">

<h1>Helm ValueTrace</h1>

**Who changed this Helm value? Get the file, the line and the commit.**

[![CI](https://github.com/aboodcs/helm-valuetrace/actions/workflows/test.yaml/badge.svg)](https://github.com/aboodcs/helm-valuetrace/actions/workflows/test.yaml)
[![PyPI](https://img.shields.io/pypi/v/helm-valuetrace?color=3776ab)](https://pypi.org/project/helm-valuetrace/)
[![Artifact Hub](https://img.shields.io/badge/Artifact%20Hub-valuetrace-417598)](https://artifacthub.io/packages/helm-plugin/helm-valuetrace/valuetrace)
![Helm 3 and 4](https://img.shields.io/badge/helm-3%20%7C%204-0f1689)
[![License: MIT](https://img.shields.io/badge/license-MIT-2ea44f)](https://github.com/aboodcs/helm-valuetrace/blob/main/LICENSE)

<p><img src="https://raw.githubusercontent.com/aboodcs/helm-valuetrace/main/docs/images/hero.svg" width="100%" alt="Production dropped from 5 replicas to 2. git blame says Lina, who raised the default in values.yaml weeks before. vt history says Omar: he deleted replicaCount: 5 from prod.yaml, so the default took over."></p>

</div>

`git blame` can only name people whose lines are still there. **Omar deleted one.** ValueTrace works out
the final values again at every commit, with Helm's own rules, and names the change that production
really got.

## Solve the case yourself

Nothing to install. This opens a small chart with the Git history from the picture:

```bash
uvx --from helm-valuetrace vt demo
```

No `uv`? `pipx run --spec helm-valuetrace vt demo` does the same.

<img src="https://raw.githubusercontent.com/aboodcs/helm-valuetrace/main/docs/images/app.svg" width="100%" alt="The terminal app on the demo: the case, the commits that changed a value, Omar's commit with the old value, the new value and the reason, then problems, unused values, and every value with the line that set it">

## Four questions it answers

Paste any of these; `demo` runs them on the example. [On your own chart](#on-your-own-chart) they are the
same commands with your files.

### Who changed it?

```console
$ vt demo history replicaCount
History of replicaCount in shop with prod.yaml

2026-11-02  9bef39b  Sara  Add the shop chart
    5  (first version, prod.yaml:2)

2026-12-01  7922b31  Omar  Clean up prod values
    5 -> 2
        prod.yaml no longer sets it, so the chart's default is used (values.yaml:2)

Now: 2  (values.yaml:2)
2 commits changed it, of 6 that touch these files.
```

It follows a value through merges, renamed files and moved charts.
[How it works, and what it cannot see](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/guide/history.md)

### Who sets it now, and where does it go?

```console
$ vt demo --where image.tag
image.tag = "1.27"
  set by : prod.yaml:3  [changed]
  used in: Deployment/shop  spec.template.spec.containers[0].image  (part of a longer text)
```

Helm has seven places that can set a value, and it never tells you which one won:

<img src="https://raw.githubusercontent.com/aboodcs/helm-valuetrace/main/docs/images/precedence.svg" width="100%" alt="From lowest to highest: values.yaml, -f files from left to right, --set-json, --set, --set-string, --set-file, --set-literal. The highest step that sets the value wins.">

### Which values do nothing?

```console
$ vt demo --usage | grep "  NOT SEEN"
  NOT SEEN     country                            no rendered field changed with this value
  NOT SEEN     imaage.pullPolicy                  no rendered field changed with this value
  NOT SEEN     legacyFlag                         no rendered field changed with this value
```

It renders the chart with your own `helm template`, changes each value and watches the output.

### What did Helm accept without a word?

```console
$ vt demo --report | tail -8
10 values, 3 problem(s)
  [warning] Type changes across sources: country
      string at chart defaults (values.yaml):13 becomes boolean at prod.yaml:6.
  [warning] Unknown key: imaage.pullPolicy
      Supplied by prod.yaml but not defined in chart defaults or schema. Did you mean 'image'?
  [warning] NO is read as false
      country is written as NO (no quotes), but YAML treats yes/no/on/off as booleans, so Helm sees false.
      If you meant the text, quote it: country: "NO"
```

## Install

```bash
pipx install helm-valuetrace        # in its own environment
uv tool install helm-valuetrace     # the same with uv
pip install helm-valuetrace         # into the Python environment you are in
```

As a Helm plugin, the command is `helm valuetrace`:

```bash
helm plugin install https://github.com/aboodcs/helm-valuetrace --verify=false   # Helm 4
helm plugin install https://github.com/aboodcs/helm-valuetrace                  # Helm 3
```

Version 0.3.0. Linux with Python 3.10 or newer; macOS should work but is not tested yet, and on Windows use
WSL. Something went wrong? [Copy the fix](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/install.md#troubleshooting).

## On your own chart

Give the `-f` files you deploy with, in the same order.

| I want to | Command |
| --- | --- |
| Open the terminal app | `vt CHART -f values-prod.yaml` |
| Find the commit that changed a value | `vt history KEY CHART -f values-prod.yaml` |
| See who sets a value and where it ends up | `vt CHART -f values-prod.yaml --where image.tag` |
| Find values that do nothing | `vt CHART -f values-prod.yaml --usage` |
| Find mistakes | `vt CHART -f values-prod.yaml --report` |
| Compare two setups | `helm-valuetrace diff --before-chart CHART --after-chart CHART --after-values values-prod.yaml` |
| Feed a script | `helm-valuetrace CHART -f values-prod.yaml -o json` |

## Stop the next one in CI

This job fails a pull request when a values file has a typo, a type change or a YAML trap. The log names
the line and the fix.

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

## Why you can trust it

- **It only reads.** It never edits your files, never contacts a cluster and has no network code.
- **It is checked against real Helm.** Every push compares it with `helm template` of Helm 3 and Helm 4, on
  over a hundred randomly built charts.
- **It hides secrets**, old ones in the history too. They are found by rules, so look at a report before you
  share it, and add your own with `--redact-pattern`.
- **This page is tested.** CI runs the examples above and compares their output, letter by letter.

Rendering runs the chart's templates, so use it on charts you trust. More in
[SECURITY.md](https://github.com/aboodcs/helm-valuetrace/blob/main/SECURITY.md) and the
[threat model](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/THREAT-MODEL.md).

## Documentation

**Guides:**
[history](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/guide/history.md) ·
[where values come from](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/guide/where-values-come-from.md) ·
[unused values](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/guide/unused-values.md) ·
[problems and CI](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/guide/problems.md) ·
[comparing setups](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/guide/compare.md) ·
[the terminal app](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/guide/terminal-app.md)

**Reference:**
[command line](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/engine-cli.md) ·
[every option and key](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/FEATURES.md) ·
[install](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/install.md) ·
[changelog](https://github.com/aboodcs/helm-valuetrace/blob/main/CHANGELOG.md)

## Contributing

Found a value it gets wrong? [Open an issue](https://github.com/aboodcs/helm-valuetrace/issues) with a small
chart: that is the most useful report there is. For code, start with
[CONTRIBUTING.md](https://github.com/aboodcs/helm-valuetrace/blob/main/CONTRIBUTING.md).

If ValueTrace cleared your name, leave a ⭐ so the next Lina finds it too.

[MIT](https://github.com/aboodcs/helm-valuetrace/blob/main/LICENSE) · Made by [Abdulrehman Abulaban](https://github.com/aboodcs)
