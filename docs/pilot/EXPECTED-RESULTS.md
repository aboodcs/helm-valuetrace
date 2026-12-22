# Expected results for the synthetic investigation

> **History.** This page belongs to the rc1 pilot kit (`0.3.0rc1`), which was never released.
> It is kept as a record and does not describe the current version: see the
> [README](../../README.md).

Run from `examples/investigation` after installing the bundle. The beginner guide
and command guide contain the full commands. Add `--output json` to analyses for
machine-readable, versioned evidence. Explanation also supports JSON.

| Operation / inputs | Expected observation |
| --- | --- |
| Trace/explain, `before.yaml` | `serviceTarget` winner is `before.yaml:1` |
| Impact, before → `after-selector.yaml` | VERIFIED; 1 value, 1 resource, 1 field |
| Impact, before → `after-release.yaml` | ASSOCIATED; 4 values, 3 resources, 4 fields |
| Diagnose, before → release | One INFERRED `SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH` finding |
| WhyNot, baseline, expect Ingress | WITNESS_FOUND; 4 Boolean experiments, 1 witness, 19 renders |
| Autopsy, before → release, Service rule | MINIMIZED_1MINIMAL; 4 → 1 changes, 7 evaluations, 30 renders |

The release pair changes image and Pod Template, so the environment refresh rule
is not applicable. The single-change selector pair and multi-change release pair
serve different analyses. Do not interpret all files as one interchangeable input.

The independent verifier checks these actual outcomes and writes `commands.json`
plus human/JSON outputs under the new work directory. The bundle's
`verification/RESULTS.md` records the executed handoff check. Neither document
asserts live deployment success or external-user validation.
