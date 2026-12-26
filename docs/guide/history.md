# When did it change, and who changed it?

**What it is for.** Production runs with 2 replicas and yesterday it had 5. You know which file
says 2. You want the commit that caused it.

## Example

```bash
vt demo history replicaCount                     # the built-in demo, as below
vt history replicaCount -f prod.yaml             # one value of the chart you are in
vt history image ./chart -f prod.yaml            # a whole section of another chart
vt history -f prod.yaml                          # every value
vt history replicaCount -f prod.yaml -o json     # for a script
```

```text
History of replicaCount in shop with prod.yaml

2026-11-02  9bef39b  Sara  Add the shop chart
    5  (first version, prod.yaml:2)

2026-12-01  7922b31  Omar  Clean up prod values
    5 -> 2
        prod.yaml no longer sets it, so the chart's default is used (values.yaml:2)

Now: 2  (values.yaml:2)
2 commits changed it, of 6 that touch these files.
```

Give the `-f` files you deploy with, in the same order. `helm-valuetrace history` and
`helm valuetrace history` are the same command. In the terminal app, press `h` on a value, or
`5` for every change.

## Why `git blame` gives another name

`git blame values.yaml` answers "Lina": she wrote the line `replicaCount: 2`, weeks before. That
line had no effect then, because `prod.yaml` said 5. Omar's commit deleted the 5, and **a deleted
line has nothing left to blame**.

So `history` does not look at lines. It resolves the final values again at every commit that
touches the chart's values or your `-f` files, with the same rules as Helm, and compares the
results. Lina's commit is left out, because it changed nothing in production.

## Good to know

- **Merges.** A value is followed into the branch it came from. The commit that is named is the
  one that changed the value, not the merge that brought it in.
- **Renames.** A values file or a chart folder that was moved is followed under its old name, and
  a note says so. Git finds a rename by comparing contents, so after a move that also rewrote most
  of the file the history starts at the move.
- **Changes you have not committed** are listed as `not committed yet`.
- **Secrets are hidden**, old ones too. A changed password shows as
  `<redacted> -> <redacted>  (changed; both are hidden)`.
- **`--limit 5`** stops after the 5 newest changes. Reading takes a few milliseconds for each
  commit of a small chart, and about a third of a second for each commit of a values file with
  thousands of lines, so use it there.
- It only reads. It never changes the repository, runs nothing that is configured in it (hooks,
  filters, diff programs), and never uses the network.

## Limits

- **Git does not know your `--set` options.** Give them (`--set image.tag=v2`) and they count as
  the same at every commit. A tag that your pipeline passes with `--set` has no history here.
- **The date is the date of the commit**, not of the deployment. It is the committer's date: after
  a rebase or a squash it is the day the commit reached this branch.
- **Subcharts in `charts/` are often not in Git.** Then today's copy is used at every commit, and
  the output says so. Without a copy, only that chart's own defaults are missing.
- **A values file outside the repository** counts as it is today; the output names it.
- **A shallow clone** has no older commits; the output says so. In GitHub Actions use
  `actions/checkout` with `fetch-depth: 0`. In a **partial clone** (`--filter=blob:none`) old files
  are missing; they are not fetched, and the output says what to run.
- A commit with a broken values file is skipped and named.
