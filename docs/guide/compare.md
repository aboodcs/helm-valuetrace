# Comparing two setups

**What it is for.** Before a change goes out: what changes between two sets of values files,
for example staging and production, or before and after a pull request. No rendering is done.

## Example

```bash
cd tui/src/valuetrace_tui/demo/shop
helm-valuetrace diff --before-chart . --after-chart . --after-values prod.yaml
helm-valuetrace diff --before-chart . --after-chart . --after-values prod.yaml --path image
helm-valuetrace diff --before-chart . --after-chart . --after-values prod.yaml --fail-on-changes
```

![diff: image.tag changed, from values.yaml:5 to prod.yaml:3](../images/cli-diff.svg)

Each changed key takes two lines: `+` added, `-` removed or `~` changed, with the value, and
then the file and line it came from on each side. `--verbose` prints the full record (every
contributing source, and the change categories); `-o json` and `-o yaml` hold all of it too.

`--fail-on-changes` exits with status 5 when something changed. In the terminal app,
`:compare` puts your setup next to the chart defaults or another set of files.

By default `diff` compares values: a key whose value is the same on both sides is not a
change, even when it now comes from another file or line. `--include-source-changes` reports
those too (shown as "same value, set elsewhere"; in JSON `WINNING_SOURCE_CHANGED` and
`CONTRIBUTING_SOURCES_CHANGED`), and then they count for `--fail-on-changes`.

## Common mistakes

- **Two checkouts without source roots.** When before and after are two folders (for
  example two `git worktree` checkouts of a pull request), every value seems to come from a
  new file, because the paths differ. This matters with `--include-source-changes`. Give
  `--before-source-root DIR` and `--after-source-root DIR` (the two checkout folders): files
  are then named from there, and only real changes remain.
- **Expecting rendered manifests.** `diff` compares values (and, with
  `--include-source-changes`, their sources). For the
  rendered resources use `helm template` or helm-diff.
- **Different Helm versions on the two sides.** Both sides follow the same Helm unless you
  give `--before-helm-major-version` or `--after-helm-major-version`.
- **Secrets.** Redaction is always on in `diff`; a changed secret shows as changed, never
  its value.
- **Looking for the commit that changed a value.** That is [history](history.md).
