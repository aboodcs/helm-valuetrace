# The terminal app

**What it is for.** The same answers as the commands, to browse: every value with its
history, the unused values and the problems, each one key away.

## Example

```bash
valuetrace-tui                                   # pick a chart, or the built-in demo
valuetrace-tui CHART -f values.yaml -f values-prod.yaml
helm valuetrace tui CHART -f values.yaml         # the same, from the Helm plugin
vt CHART -f values.yaml                          # the same, shorter
```

Without a chart it starts with a list of charts near you and the built-in demo:

![The start screen: type a folder or pick a chart found nearby](../images/tui-picker.svg)

Every view has the same frame: chart and problems on top, the list on the left, the details
of the selected row on the right, the keys at the bottom. `1` to `5` switch views.

![View 2, Unused: values that change nothing in the rendered chart](../images/tui-unused.svg)

![View 3, Problems: each problem with why it matters and where it is](../images/tui-problems.svg)

| Key | What it does |
| --- | --- |
| `1` to `5` | Values, Unused, Problems, Sources, Help |
| `Tab` | between the list and the details |
| `Enter` | open the file at the line that set the value |
| `/` | filter the list (in a file: find text) |
| `:` | a command, or part of any value name (`:compare` compares two setups) |
| `Esc` | go back, `?` help, `q` quit |

On the first screen, where you type a chart's path, `q` is a letter: press `Ctrl+Q` to quit there.

All keys: [FEATURES.md](../FEATURES.md#keys-of-valuetrace-tui). Full guide:
[tui/README.md](../../tui/README.md).

## Before and after

The views were redesigned in this version. Before (commit 14a060e), one table with seven
areas and a box below it:

![Before: one table, details in a box below, seven numbered areas](../images/before-tui-values.svg)

After: five views, the same two frames everywhere:

![After: list on the left, details on the right, five views](../images/tui-values.svg)

## Common mistakes

- **Running it without a terminal.** In scripts and CI use `--report`, `--usage` or
  `--where` instead.
- **Looking for the old keys.** `u` (unused) is now view `2`, the problems are view `3`, and
  the old command names (`:diag`, `:deps`, `:summary`) still work.
- **A packaged `.tgz` chart.** Give it on the command line (`vt chart-1.0.0.tgz`); the
  chart picker inside the app lists folders only. Sessions are not saved for an archive.
