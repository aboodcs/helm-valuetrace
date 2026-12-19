# Offline silent-failure diagnostics

`diagnose` adds two advisory checks to the existing before/after impact pipeline.
A successful render does not establish successful runtime behavior. Findings
describe a static risk or a mismatch within an explicitly limited rendered scope;
they do not establish an application failure, an outage or deployment safety.

```sh
helm-valuetrace diagnose ./chart --before-values before.yaml --after-values after.yaml \
  --helm-major-version 4 --output json
helm valuetrace diagnose ./chart --before-values before.yaml --after-values after.yaml \
  --helm-major-version 4
```

Inputs, ordered repeatable values files, explicit Helm major, release/namespace,
capabilities, sample count and rendering limits use the [impact](impact.md) contract
and its one shared parser. There is one impact analysis (normally six interleaved
renders total); diagnostic evaluation never renders again. No cluster, deployment,
network dependency download or automated remediation is involved.

| Exit | Meaning |
| --- | --- |
| 0 | Complete advisory evaluation, including when findings exist |
| 1 | Invalid CLI arguments; argument values withheld |
| 3 | Incomplete evaluation (`PARTIAL` or `INCONCLUSIVE`) |
| 4 | Unexpected CLI/report failure; details withheld |

Findings do not create a CI policy failure. Exit 3 distinguishes missing evidence
from a complete evaluation. `NO_FINDINGS` makes no claim about checks beyond these
two rules. Per-rule `NOT_APPLICABLE` is distinct from `INCONCLUSIVE`.

## Environment configuration refresh risk

Rule: `ENV_CONFIG_CHANGE_WITHOUT_POD_TEMPLATE_UPDATE`.

The rule requires the same namespaced ConfigMap/Secret and Deployment identities
on both sides, an unchanged Deployment `.spec.template`, a stable environment
reference and changed relevant underlying data. It inspects the valid PodSpec
paths under `.spec.template.spec.containers` and `.initContainers`:

- `env[].valueFrom.configMapKeyRef` / `secretKeyRef`: the referenced key must exist
  on both sides and its value must change. Unrelated changed keys do not warn.
- `envFrom[].configMapRef` / `secretRef`: a single source without explicit `env`
  overrides is supported, including a supported prefix. A data-level change
  establishes a refresh risk, not that every key reaches an effective environment
  variable or that the application uses it.

Explicit environment names must be unique. Multiple envFrom sources, explicit env
combined with envFrom, mixed/invalid references, missing keys and unsupported name
forms produce inconclusive checks where needed. The conservative name subset is
`[A-Za-z_][A-Za-z0-9_]*`; newer Kubernetes relaxed names are not inferred. Volume
mounts and image pull references are not environment consumption. A changed Pod
Template suppresses this rule because its defining unchanged-template condition
is absent. Unused configuration changes do not create relationships.

Supported data is a string map in ConfigMap `data`, or canonical standard-base64
Secret `data` whose decoded environment contents are UTF-8 without NUL. Secrets
must have omitted/`Opaque` type. `stringData` (including overrides), binaryData,
other Secret types, invalid encodings and changed immutable configuration require
separate verification; they do not produce a confident refresh finding. An
unchanged immutable target does not need a data-change evaluation. This is not
general Kubernetes API/schema validation.

The inferred risk follows Kubernetes' documented
[ConfigMap environment update behavior](https://kubernetes.io/docs/concepts/configuration/configmap/#mounted-configmaps-are-updated-automatically)
and [Secret environment behavior](https://kubernetes.io/docs/tasks/inject-data-application/distribute-credentials-secure/).
Secret `stringData` precedence and immutability are described in
[Secret constraints](https://kubernetes.io/docs/concepts/configuration/secret/#constraints-on-secret-names-and-data).
Existing Pods do not receive changed environment data merely because the source
object is updated. The tool does not inspect live Pods, application reload logic,
external rollout controllers or manual actions. Suggested action: verify the
delivery process replaces the consuming Pods and that new Pods receive the
intended environment configuration.

## Newly introduced Service mismatch

Rule: `SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH`.

The same Service identity must have supported, nonempty selectors on both sides.
At least one supported same-namespace Deployment Pod Template must match before,
and none may match afterward. Selection is a conjunction of exact label key/value
requirements against `.spec.template.metadata.labels`, including empty label
values; Deployment object metadata labels are not used.

Selectorless and ExternalName Services are outside this rule. A pre-existing
mismatch is not a newly introduced finding. Invalid selectors, relevant malformed
Deployment templates or unknown comparison scope produce inconclusive checks.
Deployment removal is observable through resource-change evidence even when
there is no corresponding field change. One remaining matched Deployment prevents
a mismatch finding.

The [Kubernetes Service model](https://kubernetes.io/docs/concepts/services-networking/service/#services-in-kubernetes)
selects Pods. This rule deliberately checks rendered Deployments only. Other
rendered workload kinds, standalone Pods, other releases and externally managed
endpoints are not evaluated and may supply matching Pods or endpoints. Findings
state that limitation even if a different rendered workload kind is present.
Neither zero live endpoints nor broken traffic is asserted. Suggested action:
verify the intended selector, workload scope and actual EndpointSlices separately.

## Evidence and reusable API

The diagnostic schema and finding schema are both `valuetrace.diagnostics/v1`.
Frozen dataclasses retain tuples of evidence, observation, field and resource
references. Findings have a stable rule ID, `ADVISORY` severity, explanation,
limitations and verification action.

- `OBSERVED`: facts directly established from complete repeatable renders, such
  as changed data, unchanged Pod Templates or before/after selector matches.
- `INFERRED`: the finding's Kubernetes-semantic risk derived from those facts.
- `INCONCLUSIVE`: a check cannot be evaluated reliably. It is not silently treated
  as inapplicable or as a confident finding.

Diagnostic evidence is distinct from the impact engine's causal classification.
An `ASSOCIATED` multi-value impact result can supply reliable manifest facts; a
diagnostic does not attribute individual value causality. An inconclusive impact
result cannot supply confident diagnostic findings. No runtime failure receives
a `VERIFIED` diagnostic classification.

`impact.observations.validated_observations` is the confidential internal boundary.
It checks schema, completeness, control/repeatability evidence, sample compatibility,
resource identity agreement and canonical captured manifests, ignoring resource
document order. It returns immutable bytes/identity views. It does not authenticate
caller-forged objects; producers and adapters must be trusted. Original impact
results preserve the full private provenance and graph.

```python
from pathlib import Path
from helm_valuetrace.impact import ImpactEngine, ImpactRequest
from helm_valuetrace.rendering import RenderRequest
from helm_valuetrace.diagnostics import DiagnosticEngine
from helm_valuetrace.diagnostics.report import safe_report

impact = ImpactEngine().analyze(ImpactRequest(
    RenderRequest(Path("./chart")), helm_major_version=4,
    before_values=(Path("before.yaml"),), after_values=(Path("after.yaml"),),
))
diagnostics = DiagnosticEngine().analyze(impact)  # no further rendering
report = safe_report(diagnostics)
```

Changed resource references reuse impact resource IDs. Unchanged resources receive
analysis-scoped opaque `scope-resource-*` IDs. Field and evidence references point
into the original ImpactResult; safe impact evidence summaries include their kind
and supporting observation IDs. Facts identify which observations support them.
These are analysis-local references, not globally correlatable fingerprints.

The diagnostic modules separate immutable contracts (`models`), rule predicates
(`rules`), bounded orchestration/relationships (`engine`), safe serialization
(`report`) and presentation (`cli`). There is no graph framework/database, new
renderer, values resolver, YAML loader or generic diff implementation.

## Confidentiality and limits

Default human/JSON reports contain only fixed policy text, safe kinds, counts,
classifications and opaque references. They omit configuration/manifest values,
Secret encodings and decoded contents, dynamic keys, actual names/namespaces,
file paths, source metadata, context payloads, private hashes and Helm stderr.
Exceptions become fixed safe codes. Do not serialize the private impact result or
observation views directly.

Existing [rendering execution controls](render-check.md) and impact limits remain
in effect. The diagnostic engine performs no subprocess or file operations. It
retains no configuration payloads in its public result. Additional limits:

| Limit | Default / maximum (programmatic callers may lower it) |
| --- | ---: |
| Distinct resources across both sides | 2000 |
| Relationship/reference accounting | 10000 |
| Service/Deployment comparisons | 50000 |
| Findings | 256 |
| Inconclusive checks | 256 |
| JSON output including indentation/newline | 2 MiB |
| Confidential observation-view input | 10000 resources per side, 64 MiB combined manifest bytes |

Limit exhaustion produces an inconclusive result rather than silently truncating
findings into success. Supported candidates may yield inferred findings while
other candidates remain unresolved (`PARTIAL`, complete false). A global limit or
observation validation failure discards confident conclusions.

These are process/processing controls, not an OS sandbox or address-space quota.
The existing non-atomic initial capture and finite observation limitations apply.
Real Helm 3 and other platform versions require separate verification.

## Reproducible examples

The realistic fixture includes a ConfigMap, a Deployment using a key reference
and a matching Service. Run each command with `--output table` and `--output json`:

```sh
./bin/valuetrace diagnose tests/fixtures/diagnostics --before-values tests/fixtures/diagnostics/before.yaml --after-values tests/fixtures/diagnostics/after-env.yaml --helm-major-version 4 --output json
./bin/valuetrace diagnose tests/fixtures/diagnostics --before-values tests/fixtures/diagnostics/before.yaml --after-values tests/fixtures/diagnostics/after-service.yaml --helm-major-version 4 --output json
./bin/valuetrace diagnose tests/fixtures/diagnostics --before-values tests/fixtures/diagnostics/before.yaml --after-values tests/fixtures/diagnostics/after-rollout.yaml --helm-major-version 4 --output json
```

With Helm v4.3.0, the first emits one `INFERRED` environment refresh finding; the
second emits one `INFERRED` rendered Service mismatch; the third updates the Pod
Template and emits no findings. All three complete and exit 0. (The original executed-verification record is
kept privately, outside this repository.)
