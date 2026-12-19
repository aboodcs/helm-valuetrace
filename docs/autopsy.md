# Configuration Autopsy

Autopsy reduces one reproducible diagnostic regression introduced by a BEFORE →
AFTER configuration change. It tests smaller sets of the original effective scalar
changes against the same captured BEFORE configuration. It does not diagnose live
cluster failures or apply fixes.

```sh
helm-valuetrace autopsy ./chart --before-values before.yaml --after-values after.yaml \
  --rule SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH --helm-major-version 4
helm valuetrace autopsy ./chart --before-values before.yaml --after-values after.yaml \
  --rule ENV_CONFIG_CHANGE_WITHOUT_POD_TEMPLATE_UPDATE --helm-major-version 4 --output json
```

Before/after ordered values, context options, explicit Helm major and samples use
the same parser and contract as [impact](impact.md). Autopsy adds rule and reduction
budget options; it does not introduce a separate values parser or renderer.

## Supported target and changes

Select one of the two existing [diagnostic rules](diagnose.md):

- `SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH`
- `ENV_CONFIG_CHANGE_WITHOUT_POD_TEMPLATE_UPDATE`

The complete AFTER diagnostic evaluation must be reliable and contain exactly one
finding of the selected rule. Multiple findings of that rule are inconclusive;
there is no arbitrary first-finding selection or user-written predicate. Other
rules' complete findings do not satisfy the target.

Private finding identity uses the rule and actual affected Kubernetes resource
identities in role order. For Service mismatches this includes the Service and its
BEFORE matching Deployments; for environment refresh risks it includes the
Deployment/configuration pair. Display IDs are not identity: they can change when
different subsets change different resources. The identity therefore remains
comparable across reductions while actual names/namespaces stay confidential.

All effective changes must be supported existing mapping-leaf scalar modifications:
Boolean, string, integer or finite floating-point values. Types are preserved in
canonical JSON overlays. Changed paths must be scalar declarations in chart
defaults and have unambiguous existing resolver provenance on both sides.
Safe mapping segments are the same subset used by WhyNot (letters/underscore
followed by letters, digits, underscores or hyphens; maximum 32 segments).

Nulls, additions/deletions, container transitions, indexed/list changes, special
literal keys, unknown changed paths, generated/ambiguous provenance, dependencies,
packaged charts and unsupported override semantics are inconclusive. Unsupported
changes are never silently removed from the candidate list. An unknown original
change count is reported as null when bounded comparison could not establish it.

## Controlled experiment sequence

1. Capture one local chart and both ordered configurations with the existing input
   snapshot implementation. Resolve both through the existing provenance engine.
2. Render BEFORE/AFTER interleaved for three samples each by default. Validate
   version/context, semantic resources and reproducibility. Reuse captured samples
   to obtain the existing ImpactResult and DiagnosticResult.
3. Select one stable finding. Evaluate the empty subset using the validated BEFORE
   observations on both sides; the selected warning must not reproduce.
4. Build a full-change overlay on captured BEFORE inputs. Resolve and verify that
   its actual effective differences are precisely the intended changes. Repeatedly
   render it and evaluate the same diagnostic identity. It must reproduce the
   target and match the original AFTER semantic resource set before reduction.
5. For every new nonempty subset, start from captured BEFORE files plus a minimal
   private JSON overlay outside the chart. Verify every effective difference,
   render three samples and evaluate against the original BEFORE observations.
6. After each subset, render a fresh baseline control through the original prepared
   BEFORE session. It must still match the baseline. Chart, files, release,
   namespace, Helm version, capabilities and mode remain controlled.

There is one prepared baseline session for the whole analysis. Repeated baseline
values analysis and full baseline rendering are not performed per subset. Existing
impact comparison can consume captured observations directly without rendering.
The diagnostic rules themselves are unchanged.

Each subset evaluation has one of three outcomes:

| Outcome | Meaning |
| --- | --- |
| `REPRODUCES` | Complete repeatable observations contain the same selected finding |
| `DOES_NOT_REPRODUCE` | Complete observations do not contain that finding, even if another warning exists |
| `INCONCLUSIVE` | Input reconstruction, rendering or diagnostic evidence is unreliable |

A failed render never counts as reproduction. Inconclusive outcomes are not
treated as negative evidence when establishing minimality. Captured-input or
baseline-control failure invalidates the overall conclusion.

## Reduction and minimality

The deterministic ddmin-style algorithm tests contiguous partitions, then their
complements, and increases granularity when no smaller reproducing set is found.
It makes no monotonicity or single-responsible-value assumption. Interactions and
non-monotonic configurations are allowed within the supported scalar boundary.

Identical subsets reuse session-local results keyed by their ordered change
indices. The cache never crosses chart/context/analysis boundaries. Cache hits
avoid rendering and have a separate count; each ledger entry describes one actual
evaluation, including an interrupted attempt that started work.

After reduction the retained set is independently rendered again, bypassing the
cache. Each nonempty single-change removal also gets fresh rendering/evaluation.
For a singleton, the empty-set proof is reused together with the fresh baseline
control from independent retained-set validation. A conflicting reliable outcome
for an identical subset is inconclusive, rather than a minimality claim.

**1-minimal** means no one retained change can be removed while preserving the
tested warning under these reliable observations. It does not mean globally
smallest, unique, necessary in every configuration or a runtime root cause.
Different search orderings could find different 1-minimal sets.

| Result | Meaning | Advisory exit |
| --- | --- | ---: |
| `MINIMIZED_1MINIMAL` | Retained set independently reproduces; every removal is reliably negative | 0 |
| `REDUCED_NOT_PROVEN_MINIMAL` | Best verified set retained, but budgets or inconclusive removals prevent proof | 2 |
| `NO_REGRESSION_TO_ISOLATE` | Complete original AFTER has no finding of the selected rule | 0 |
| `NOT_REPRODUCED` | The complete supported reconstruction does not reproduce the selected original finding | 3 |
| `INCONCLUSIVE` | Inputs, target selection, controls or evidence are not reliable | 3 |

Usage errors exit 1; unexpected presentation failures exit 4. The best retained
set can be the complete original set if a budget ends before a smaller witness.
Budget stops preserve its evidence without asserting independent validation or
1-minimality that was not completed. Findings remain offline advisories.

## Explicit private reproduction export

After a proven `MINIMIZED_1MINIMAL` result, use
`--export-reduction NEW_DIRECTORY` to make the reduction actionable:

```sh
helm-valuetrace autopsy ./chart --before-values before.yaml --after-values after.yaml \
  --rule SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH --helm-major-version 4 \
  --export-reduction ./private-reduction --output json
```

This explicit option discloses retained configuration paths and before/after
values, original local input paths and affected resource names **only inside the
requested private directory**. These files may contain secrets. Default reports
continue withholding them, and default `valuetrace.autopsy/v1` JSON is unchanged.
When the option is requested, CLI JSON adds a versioned `private_export` status;
it never includes the destination or private contents.

The versioned `valuetrace.autopsy-export/v1` index explains the selected warning,
original/retained/eliminated counts, retained changes, independent reproduction
and every single-change removal. It links the existing safe experiment ledger
in `evidence.json`. `retained.values.json` contains only retained AFTER values;
each `without-change-*.values.json` contains the corresponding removal experiment.

Apply one overlay **last to the original ordered BEFORE files**, never to AFTER.
The index supplies local `helm template` argument arrays with the observed context
and Helm version. Pass arrays directly to a trusted process API; they are data,
not shell scripts. Nothing is applied or executed by exporting. Keep original
chart/BEFORE inputs and Helm unchanged, then re-run the selected diagnostic on
the reproduced manifests. Inputs are not bundled, and an export does not prove
that later changed inputs reproduce. Rendered output may also contain secrets.

Only proven reductions export; budget-limited or inconclusive results never gain
confidence through export. Creation requires a new directory outside chart inputs,
rejects symlink parents and uses the same exclusive private publication controls
as WhyNot. Directories are 0700, files 0600, total payload is capped at 256 KiB.
`index.json` is published last as the completion marker. Handled errors and
interrupts clean partial files; SIGKILL/power-loss and hostile same-user races can
leave residue. Existing destinations are never overwritten. An export failure
exits 3 with a fixed value-free status; the analysis result itself is unchanged.

## Reusable API and evidence

```python
from pathlib import Path
from helm_valuetrace.autopsy import AutopsyEngine, AutopsyRequest
from helm_valuetrace.diagnostics.models import RuleId
from helm_valuetrace.impact import ImpactRequest
from helm_valuetrace.rendering import RenderRequest
from helm_valuetrace.autopsy.report import safe_report

request = AutopsyRequest(
    ImpactRequest(
        RenderRequest(Path("./chart")), helm_major_version=4,
        before_values=(Path("before.yaml"),), after_values=(Path("after.yaml"),),
    ),
    rule=RuleId.SERVICE_SELECTOR,
)
result = AutopsyEngine().analyze(request)
public = safe_report(result)
```

The engine does not import CLI formatting. Its frozen `valuetrace.autopsy/v1`
contracts retain scalar changes/provenance, private stable target identity,
captured immutable observations, original impact/diagnostic evidence and a bounded
ledger of subset evaluations. Each ledger entry links its opaque change references,
observations, baseline control, impact evidence and tri-state result. Best,
independent-validation and removal proofs have explicit evaluation references.

Private programmatic callers can inspect the retained change paths and underlying
evidence. Those structures are confidential; serialize only through the explicit
report exporter. The existing DiagnosticResult now also retains private resource
identities for this purpose; safe diagnostic reports and reprs still withhold them.

Modules separate contracts (`models`), supported transitions and overlays
(`changes`), pure reduction (`delta`), orchestration (`engine`), safe export
(`report`) and presentation (`cli`). Shared evidence accounting comes from WhyNot;
shared captured impact comparison and diagnostic identities serve existing engines
without another evaluator, rendering framework or speculative configuration adapter.

## Security and processing limits

Original chart/values files are never changed. Private overlays are mode 0600 in
mode-0700 temporary directories outside the chart. Exclusive/no-follow creation,
input/overlay signatures, cleanup and existing subprocess group controls remain.
There is no deployment, cluster connection, dependency download, credential
discovery/upload, shell interpolation or automatic fix/export application.

Default reports contain safe rule labels, counts, opaque change/evidence references
and fixed diagnostic codes. Raw values, Secret encodings, paths, actual resource
identities, source metadata, private hashes/fingerprints and Helm stderr stay
internal. Public field-reference display is limited to 64 per evaluation, with an
explicit completeness flag and full count; private impact evidence retains all
fields. No supported change or proof is dropped by this presentation bound.

| Limit | Default | Hard maximum |
| --- | ---: | ---: |
| Effective changes | 16 | 16 |
| Subset evaluations, including independent checks | 64 | 128 |
| Total render attempts, including controls | 300 | 512 |
| Overall execution deadline | 180 seconds | 300 seconds |
| Retained evidence accounting | 32 MiB | 64 MiB |
| Evidence accounting nodes / depth | 500000 / 128 | fixed |
| Safe JSON report | 2 MiB | fixed |

CLI options include `--max-changes`, `--max-evaluations`, `--max-renders`,
`--total-timeout` and existing process/output limits. `AutopsyLimits` also controls
evidence bytes. Existing resolver, graph, manifest and diagnostic limits may be
stricter. Limits fail explicitly; a small bounded failure receipt remains in the
ledger when an active attempt exhausts its budget.

Initial endpoint capture uses six render calls by default. Each completed nonempty
evaluation uses four more (three samples plus one fresh baseline control); the
empty proof and cache hits use no extra renders. Each prepared Helm session also
uses its existing bounded version probe. Independent validation intentionally
repeats the retained subset/removals rather than weakening proof for speed.

The monotonic deadline clips default Helm subprocess timeouts to remaining time,
including version probes. Bounded Python/file processing and cleanup may add
overhead. Evidence bytes are retained-content accounting, not an address-space
quota. Injected adapters/producers and the Helm executable must be trusted.
Execution limits are **not an OS sandbox**, CPU quota or network syscall isolation.
Initial multi-file capture is not atomic; finite sampling and same-user tampering
between checks remain outside universal guarantees. Real Helm 3 and other
Python/OS profiles require separate verification.

## Real Helm examples

```sh
./bin/valuetrace autopsy tests/fixtures/autopsy --before-values tests/fixtures/autopsy/before.yaml --after-values tests/fixtures/autopsy/after-single.yaml --rule SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH --helm-major-version 4
./bin/valuetrace autopsy tests/fixtures/autopsy --before-values tests/fixtures/autopsy/before-interacting.yaml --after-values tests/fixtures/autopsy/after-interacting.yaml --rule SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH --helm-major-version 4
./bin/valuetrace autopsy tests/fixtures/autopsy --before-values tests/fixtures/autopsy/before.yaml --after-values tests/fixtures/autopsy/after-unreliable.yaml --rule SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH --helm-major-version 4
```

Observed with Helm v4.3.0: four changes reduce to one (7 evaluations, 30 renders);
five reduce to two jointly necessary changes (14 evaluations, 58 renders); an
unstable AFTER configuration is inconclusive (0 subset evaluations, 6 renders).
Append `--output json` for safe detailed evidence. (The original executed-verification
record is kept privately, outside this repository.)
