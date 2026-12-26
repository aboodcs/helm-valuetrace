# The terminal app

**What it is for.** The same answers as the commands, to browse: every value with who set it,
the commits that changed it, the unused values and the problems, each one key away.

## Example

```bash
vt demo                                          # the built-in demo: who broke production?
vt                                               # pick a chart near you
vt CHART -f values.yaml -f values-prod.yaml      # your chart and files
valuetrace-tui CHART -f values.yaml              # the same program under its long name
helm valuetrace tui CHART -f values.yaml         # the same, from the Helm plugin
```

`vt demo` makes a small chart with six Git commits in a temporary folder and deletes it at the end.
Any other command works on it too: `vt demo --report`, `vt demo history image.tag`. (A chart folder of
yours that is called `demo` or `history` needs a path: `vt ./demo`.)

Without a chart it starts with a list of charts near you and the built-in demo:

![The start screen: type a folder or pick a chart found nearby](../images/tui-picker.svg)

Every view has the same frame: chart and problems on top, the list on the left, the details
of the selected row on the right, the keys at the bottom.

![View 1, Values: the list on the left; who set the selected value and what it replaced on the right](../images/tui-values.svg)

| Key | View | What it shows |
| --- | --- | --- |
| `1` | Values | every final value; the details show each file and line that set it, and the winner |
| `2` | Unused | values that change nothing in the rendered chart ([how](unused-values.md)) |
| `3` | Problems | schema errors, unknown keys, type changes, YAML traps ([list](problems.md)) |
| `4` | Sources | every file and option in order, subcharts included |
| `5` | History | the Git commits that changed a value, and why ([how](history.md)) |
| `6` | Help | every key and word on one page |

![View 5, History: the commits on the left; what one of them changed, and why, on the right](../images/tui-history.svg)

A key does the same in every view:

| Key | What it does |
| --- | --- |
| `Tab` | between the list and the details |
| `Enter` | open the file at the line that set the value |
| `h` | the commits that changed the selected value |
| `/` | filter the list (in a file: find text) |
| `:` | a command, or part of any value name (`:compare` compares two setups) |
| `Esc` | go back, `?` help, `q` quit |

On the first screen, where you type a chart's path, `q` is a letter: press `Ctrl+Q` to quit
there. Every key of every view: [FEATURES.md](../FEATURES.md#keys-of-valuetrace-tui).

### The word in the STATE column

| Word | Meaning |
| --- | --- |
| `default` | nobody changed the chart's own value |
| `changed` | a later file or `--set` replaced it |
| `added` | it is not in the chart's defaults; check the spelling |
| `secret` | hidden, because the name looks sensitive |
| `warning`, `error` | there is a problem with it; the details say which |

## Good to know

- `--no-redact` shows secrets and keeps a `REDACTION OFF` warning on the screen.
- It remembers your last charts and the order of their files, never a value or a `--set` option
  (`~/.config/valuetrace-tui/session.json`). `--no-session` turns that off, `--clear-session`
  deletes it.
- When templates depend on them, tell it what Helm is told: `--release-name`, `--namespace`,
  `--kube-version` and `--api-versions`.

## Common mistakes

- **Running it without a terminal.** In scripts and CI use `--report`, `--usage` or
  `--where` instead.
- **A packaged `.tgz` chart.** Give it on the command line (`vt chart-1.0.0.tgz`); the
  chart picker inside the app lists folders only. Sessions are not saved for an archive.
- **Missing subcharts.** They must already be in `charts/`; nothing is downloaded.
