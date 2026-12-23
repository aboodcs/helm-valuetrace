# Choosing a command

Use `helm-valuetrace` after wheel installation, or `helm valuetrace` after local
plugin installation. Run `COMMAND --help` for options. `CHART` is a local chart
directory; dependency investigation requires the explicit
[validated local subset](local-dependencies.md). WhyNot and Autopsy reject dependencies;
all engines reject unsupported inputs
rather than silently approximate Helm behavior.

| Question | Command and required inputs |
| --- | --- |
| Where did this value come from? | `helm-valuetrace CHART -f values.yaml --explain key.path` |
| Do my keys fit a reference structure? | `helm-valuetrace CHART -f values.yaml --reference-values reference.yaml` |
| Does rendering vary across samples? | `helm-valuetrace render-check CHART -f values.yaml` |
| What changed in manifests? | `helm-valuetrace impact CHART --before-values before.yaml --after-values after.yaml --helm-major-version 4` |
| Are supported static risks introduced? | `helm-valuetrace diagnose CHART --before-values before.yaml --after-values after.yaml --helm-major-version 4` |
| Can one Boolean flip produce an absent kind? | `helm-valuetrace whynot CHART -f values.yaml --expect-kind Ingress --helm-major-version 4` |
| Which smaller change set retains a warning? | `helm-valuetrace autopsy CHART --before-values before.yaml --after-values after.yaml --rule SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH --helm-major-version 4` |
| How do two resolved configurations differ (values and provenance, no rendering)? | `helm-valuetrace diff --before-chart CHART --after-chart CHART --before-values before.yaml --after-values after.yaml` |

Trace is the default chart operation; there is no standalone `trace` subcommand.
`diff` (merged from Line A) compares two independently resolved configurations
without rendering; `--fail-on-changes` exits 5 when selected changes exist. A chart
directory literally named `diff` must be given as `./diff`. Reference comparison
checks key structure, not scalar value equality.
Use impact for effective before/after changes and semantic manifest differences.
`--explain KEY` is the primary explanation syntax. Append `--output json` for
structured output (explanation also supports JSON). Separate file lists on before/after
commands are ordered and repeatable; an omitted side uses chart defaults.

## Understanding evidence

- **VERIFIED** impact: a repeatable controlled single effective change produced
  the observed manifest difference. Multiple simultaneous changes are
  **ASSOCIATED**, without individual causal assignment.
- **OBSERVED** diagnostic facts come from validated manifests. **INFERRED** risks
  apply Kubernetes semantics to those facts; they do not establish live failure.
- **WITNESS_FOUND**: a repeated single Boolean experiment produced the expected
  kind. It is neither a unique solution nor deployment validation. For actionable
  private overlays, explicitly request `--export-witnesses NEW_DIRECTORY`; this
  discloses paths/values locally without modifying chart inputs.
- **MINIMIZED_1MINIMAL**: a retained subset reproduced the selected warning and
  removing each retained change did not. It is not globally smallest or a unique
  production root cause. A reduced result without proof says so explicitly.
- **INCONCLUSIVE**: inputs, scope, limits or observations do not support a reliable
  conclusion. **NO_DIFFERENCES_OBSERVED** and **NO_WITNESS_OBSERVED** describe a
  finite observation budget, not determinism or impossibility proofs.

No command deploys or inspects a cluster. Other workloads, controllers and actual
runtime behavior remain outside the supported offline evidence boundary.

## Exit codes and confidentiality

| Operation | 0 | 2 | 3 |
| --- | --- | --- | --- |
| Trace/reference | completed | enabled validation/policy failed | chart/dependency error |
| render-check | no differences observed | differences observed | inconclusive |
| impact/diagnose | complete advisory result | unused | inconclusive/incomplete |
| whynot | witness/already satisfied | no witness in bounded set | inconclusive/export failed |
| autopsy | 1-minimal/no regression | reduced, minimality unproven | inconclusive/not reproduced |

All commands use 1 for usage/input errors and 4 for internal failure. When the reader
closes the output early (`helm-valuetrace CHART | head -1`), a command stops quietly
with status 141, the shell's status for a closed pipe. A missing
`-f/--values` file is an input error (exit 1, `Values file not found: PATH`), not a
chart/dependency error. Findings
are advisory; complete diagnose results exit 0 even with warnings. JSON includes
explicit status/completeness fields; do not interpret exit 0 as runtime safety.

Trace/explain intentionally show paths and effective values with heuristic secret
redaction. Avoid `--no-redact` for shared output. V3 reports omit raw values,
private paths, dynamic resource names and fingerprints, using safe counts and
opaque references. Never serialize internal engine dataclasses for logs/UI.

Start with the [executed example](../examples/investigation/README.md).
