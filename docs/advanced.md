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
