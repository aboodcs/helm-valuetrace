# A local configuration investigation

This self-contained chart has no dependencies. It contains a Deployment, its
environment ConfigMap, a Service and an optional Ingress. Values are synthetic
example data, not credentials. It reuses the tested Autopsy/WhyNot scenarios.

After wheel installation, this directory is
`VENV/share/helm-valuetrace/examples/investigation`. In a source archive it is
`examples/investigation`. Change into this directory and put the installed
`helm-valuetrace` on PATH. Use `helm valuetrace` for an isolated plugin instead.
No source-tree imports or installation from GitHub are necessary.

## Inputs

| Input | Purpose |
| --- | --- |
| `before.yaml` | Baseline; Service selector matches, Ingress absent |
| `after-selector.yaml` | Only Service target changes; verified single-change impact |
| `after-release.yaml` | Four scalar changes: selector, ConfigMap text, replicas, image |

The release pair introduces a Service selector warning. Its changed image also
updates the Pod Template, so the environment-refresh warning correctly does not
apply. WhyNot starts with baseline files only; it tests private Boolean overlays.
Autopsy uses the multi-change release pair. Do not apply WhyNot overlays as fixes.

## Commands

Executed on Linux/Python 3.12.3/Helm 4.3.0 from an installed wheel outside the
checkout. Append `--output json` to each operation except `--explain`; trace JSON
uses the same chart/files without `--explain`.

```sh
# Provenance and explanation (this display intentionally includes local sources)
helm-valuetrace ./chart -f before.yaml --explain serviceTarget
helm-valuetrace ./chart -f before.yaml --output json

# Existing reference comparison checks keys/structure, not scalar differences
helm-valuetrace ./chart -f after-release.yaml --reference-values chart/values.yaml

# Finite stability check and real semantic before/after comparisons
helm-valuetrace render-check ./chart -f before.yaml
helm-valuetrace impact ./chart --before-values before.yaml --after-values after-selector.yaml --helm-major-version 4
helm-valuetrace impact ./chart --before-values before.yaml --after-values after-release.yaml --helm-major-version 4

# A static risk; this does not prove live endpoints are absent
helm-valuetrace diagnose ./chart --before-values before.yaml --after-values after-release.yaml --helm-major-version 4

# A Boolean witness for an absent rendered resource; does not deploy it
helm-valuetrace whynot ./chart -f before.yaml --expect-kind Ingress --helm-major-version 4

# Reduce four effective changes to the subset retaining the selected warning
helm-valuetrace autopsy ./chart --before-values before.yaml --after-values after-release.yaml --rule SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH --helm-major-version 4
```

Sanitized observations and counts are described in
[expected results](../../docs/pilot/EXPECTED-RESULTS.md). The transferable pilot
includes executed receipts in `verification/RESULTS.md`. Historical Task 06
evidence remains in the source checkout; the pilot does not depend on temporary
developer evidence paths. See the installed command guide at
`VENV/share/helm-valuetrace/docs/commands.md` for statuses and exit codes.

Limits are finite. No-difference observations do not guarantee determinism, a
witness is not a unique solution, and 1-minimal is not globally smallest or proof
of a runtime root cause. Trusted Helm execution has process/output limits but is
not an OS sandbox. No cluster access or chart dependency downloads are performed.
