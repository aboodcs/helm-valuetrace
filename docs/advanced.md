# Advanced parts

These parts are kept for further development. The front page covers the everyday use.

| What | Page |
| --- | --- |
| Every option of the command line, exit codes, the Helm plugin | [engine-cli.md](engine-cli.md) |
| Every command, option and key, with the test that covers it | [FEATURES.md](FEATURES.md) |
| Choosing a subcommand | [commands.md](commands.md) |
| `render-check`: render with Helm and check the result | [render-check.md](render-check.md) |
| `impact`: which rendered resources a change touches | [impact.md](impact.md) |
| `diagnose`: explain the problems of a change | [diagnose.md](diagnose.md) |
| `whynot`: why a value did not reach a field | [whynot.md](whynot.md) |
| `autopsy`: one report for a failed change | [autopsy.md](autopsy.md) |
| Charts with local dependencies | [local-dependencies.md](local-dependencies.md) |
| Pull-request reports, GitHub App, Action (publication disabled) | [below](#github-pr-components-all-publication-disabled) |
| Libraries used and why | [DEPENDENCIES.md](DEPENDENCIES.md) |

## GitHub PR components (all publication disabled)

`src/helm_valuetrace/github_pr/`, `github_action/` + `action.yml` are kept
for further development only. Nothing in this tree publishes to GitHub:

- `github_pr` publisher returns `LIVE_PUBLICATION_DISABLED` unless explicitly enabled
  (default off); REST write policy `writes_enabled` defaults to `False`; the HTTPS transport is
  never constructed outside tests.
- The Action rejects `post-comment: true` ("Live publication is disabled") and never uses
  `github-token`.

---


## Where each feature came from

This tree merges two development lines plus the TUI (unreleased; no version or tag was
made). Details per commit: `git log --oneline`.

| Line | Source | What came from it |
| --- | --- | --- |
| Line B (base) | 0.3.0rc6.dev15 working tree | The engine as a whole: `render-check`, `impact`, `diagnose`, `whynot`, `autopsy` subcommands; `--local-dependencies`; bounded snapshot input capture; `rendering/`, `impact/`, `diagnostics/`, `whynot/`, `autopsy/`, `private_export.py`, `chart_selection.py`, `fileio.py`, the larger `subcharts.py`; pilot docs |
| Line A | 0.2.0 + working tree | Main-command `--path` and `--helm-major-version`; the `diff` subcommand (`diff.py`, `diff_cli.py`, `output/diff.py`, `Diff*` models, `models.canonical_path_text`); `_analysis_budget.py`, `snapshot_analysis/`, `git_analysis/`, `pr_reporting/`; `github_pr/`, `github_action/` + `action.yml`; offline simulator/benchmark scripts; optional extra `github-security` |
| TUI | `valuetrace-tui-v6.zip` | `tui/` (`valuetrace-tui` 0.2.0a3 preview); accepts 0.3.0 pre-releases of the engine and checks every engine function it calls |

Where lines overlapped, Line B's behaviour was kept and Line A's added on top (for example:
trace keeps B's dependency handling and `path_text`; `diff` and the analysis workers use Line
A's rules). See [CHANGELOG.md](../CHANGELOG.md) for each decision.

