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

![diff: image.tag changed, from values.yaml:5 to prod.yaml:4](../images/cli-diff.svg)

`--fail-on-changes` exits with status 5 when something changed. In the terminal app,
`:compare` puts your setup next to the chart defaults or another set of files.

## Common mistakes

- **Two checkouts without source roots.** When before and after are two folders (for
  example two `git worktree` checkouts of a pull request), every value seems to come from a
  new file, because the paths differ. Give `--before-source-root DIR` and
  `--after-source-root DIR` (the two checkout folders): files are then named from there, and
  only real changes remain.
- **Expecting rendered manifests.** `diff` compares values, with their sources. For the
  rendered resources see `impact` in [advanced.md](../advanced.md).
- **Different Helm versions on the two sides.** Both sides follow the same Helm unless you
  give `--before-helm-major-version` or `--after-helm-major-version`.
- **Secrets.** Redaction is always on in `diff`; a changed secret shows as changed, never
  its value.
