# Integrating `--ui` into helm-valuetrace

The preview never modifies the engine. `0001-add-ui-flag.patch` is the *optional* change
that lets `helm valuetrace --ui [CHART] [-f FILE ...]` open the TUI.

What it does (21 added lines in `src/helm_valuetrace/cli.py`, plus 3 tests):

* `main()` looks for the exact token `--ui` before argument parsing. If present, the
  remaining arguments are handed to `valuetrace_tui.cli.main`.
* If `valuetrace-tui` is not installed it prints an installation hint and exits with 1.
* Without `--ui` nothing changes. Previously `--ui` was an "unrecognized argument" error,
  so no working invocation changes meaning. `--ui` is also listed under `--help`.

Verified against commit `b498485` with Helm 4.3.2: the engine's existing suite goes from
640 passed / 1 skipped to 643 passed / 1 skipped (the 3 new tests).

Status: **not applied**. The engine in this repository is the released v0.2.0, unchanged. On
2026-12-11 `git apply --check` confirmed the patch still applies cleanly to commit `b498485`;
its tests were not re-run in the merged repository (not verified here).

Try it on a scratch copy (never on your working tree by accident), from the repository root:

    git clone . /tmp/hv && cd /tmp/hv
    git apply tui/integration/0001-add-ui-flag.patch
    pip install -e .            # inside the same virtualenv as valuetrace-tui
    helm valuetrace --ui ./examples/layered/chart

Suggested follow-up upstream (not applied): extract the orchestration in
`cli._run_with_chart_dir` into a public `analyze()` function so front ends such as this
one do not need to mirror it.
