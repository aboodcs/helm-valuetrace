# Where a value comes from

**What it is for.** Helm builds the final values from the chart's `values.yaml`, then every
`-f` file in order, then every `--set` option ([the exact order](../engine-cli.md#which-value-wins)). When a value is not what you expect, you want
the file and line that set it, and the ones it replaced.

## Example

```bash
cd tui/src/valuetrace_tui/demo/shop
helm-valuetrace . -f prod.yaml                       # every final value and its source
helm-valuetrace . -f prod.yaml --explain image.tag   # every place that set one value
helm-valuetrace . -f prod.yaml --path image -o json  # one part, as JSON for scripts
```

![helm-valuetrace --explain: the value, every assignment in order, and the winner](../images/cli-explain.svg)

The terminal app shows the same on the right of the Values view
([terminal-app.md](terminal-app.md)). To see which **commit** changed a value, use
[history](history.md).

## Common mistakes

- **Files in another order than in `helm`.** The order decides: a later `-f` file beats an
  earlier one, and `--set` beats every file. Give the files exactly as in your `helm` command.
- **The wrong Helm version.** Helm 3 reads only the first YAML document of a values file
  (`---`), Helm 4 reads them all; Helm 4 also drops a `null` chart default that Helm 3 keeps.
  The `helm` on your `PATH` decides; with no Helm at all the rules of Helm 3 are used. Choose
  with `HELM_BIN=/path/to/helm` or `--helm-major-version 3` or `4`.
- **Missing subcharts.** Subchart values are read from `charts/`. Run `helm dependency build`
  first; nothing is downloaded.
- **Secrets in shared output.** Values with names like `password` or `token` show as
  `<redacted>`. `--no-redact` turns that off; do not use it for output you share.
