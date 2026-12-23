# Configuration impact graph

`impact` compares two configurations of one captured local chart. It links actual
source contributions, effective value changes, changed resources and changed
fields. Evidence describes local rendering observations; it does not establish
runtime Kubernetes behavior, deployment safety or universal causality.

```sh
helm-valuetrace impact ./chart --before-values before.yaml --after-values after.yaml \
  --helm-major-version 4 --output json
helm valuetrace impact ./chart --before-values base.yaml --before-values before.yaml \
  --after-values base.yaml --after-values after.yaml --helm-major-version 4

# Source checkout; the same main entry point used by the installed CLI/plugin:
PYTHONPATH=src python3 -m helm_valuetrace.cli impact tests/fixtures/impact \
  --before-values tests/fixtures/impact/before.yaml \
  --after-values tests/fixtures/impact/after.yaml --helm-major-version 4
```

`--helm-major-version` is optional: without it, the rules follow the Helm program that
renders (`--helm-executable`, else `HELM_BIN`, else `helm` on PATH). The same holds for
`diagnose`, `whynot` and `autopsy`.

An omitted side uses chart defaults. Files are ordered and repeatable on each
side. Common `-f`/inline overrides are intentionally unsupported: specify the
complete ordered file configuration independently for each side.

| Exit | Meaning |
| --- | --- |
| 0 | Complete `VERIFIED` or `ASSOCIATED` observation |
| 1 | CLI usage error, with argument values withheld |
| 3 | `INCONCLUSIVE`, including unsupported or unreliable comparisons |
| 4 | Unexpected CLI/report failure; details withheld |

## Evidence rules

`VERIFIED` is emitted only when all of these hold:

1. The existing provenance resolver identifies exactly one changed effective leaf.
   Its before/after contents are supported scalar values or scalar presence/absence
   transitions. All other effective fields are identical under the shared field
   comparator. Array indices remain meaningful and order is preserved.
2. Both sides use the same captured chart. The prepared chart and file signatures
   remain unchanged. Release name, namespace, Kubernetes capabilities/version,
   install/upgrade mode and full Helm version/context match. The actual Helm major
   matches the explicitly requested resolver semantics.
3. Both sides have complete, compatible adapter results. Resource identities
   agree with actual manifest metadata and known/included-CRD scope information.
4. Each side has no semantic differences within its sample budget (default three).
   Samples are interleaved before/after to expose temporal drift between groups.
5. Every paired comparison has the same real semantic resource/field difference,
   and fingerprints agree with those comparisons.

The resulting `VALUE_IMPACT_VERIFIED` relation means exactly: the observed
manifest difference was repeatably produced under this controlled single change
within the supported local rendering boundary. It does not identify the template
function responsible, prove necessity/sufficiency or rule out all hidden temporal
effects beyond finite observations. Resource additions/removals are verified as
presence changes; stable identities carry exact field changes.

`ASSOCIATED` means the comparison completed without an individually verified
impact relation. Multiple simultaneous changes get **one group relation**, with
all changed values as its source group and all changed resources as its target
group. The relation is not a Cartesian collection of individual assignments.
There are no `VALUE_IMPACT_VERIFIED` edges for such a group. No mutation/isolation
experiments are performed. A joint no-difference result leaves individual values
`NOT_ISOLATED`, since effects might compensate.

For one changed value without a manifest difference, the value is marked
`NO_EFFECT_OBSERVED`. The result is complete and `ASSOCIATED`; it makes no claim
that the value is dead, unused or ineffective in other configurations. An
unchanged configuration with unchanged output also completes without impact edges.

`INCONCLUSIVE` means control equivalence, value resolution, rendering, result
compatibility, repeatability or bounded processing could not be established.
Nondeterministic output, unsupported inputs, context/version mismatch, unexplained
render differences without effective value changes, inconsistent fingerprints and
limit violations never produce verified impact edges. A diagnostic code explains
the boundary that failed; raw exception and Helm output remain private.

## Model and public API

Schema: `valuetrace.impact/v1`. Frozen dataclasses and tuple/bytes members make the
returned graph and evidence deeply immutable. Canonical `PathKey` tuples preserve
literal mapping keys versus nested paths and integer array indices. Rich JSON
contents are immutable canonical bytes, with missing contents distinguished from
JSON null. Before/after provenance snapshots retain the existing resolver's winner,
origin, surviving contributors, generated assignments and ordered related history,
including assignment values and available line/column information.

| Node | Internal contents |
| --- | --- |
| `SourceNode` | Existing provenance source label/type |
| `ValueChangeNode` | Canonical path, category, before/after contents and provenance |
| `ResourceChangeNode` | Real Kubernetes identity, category and before/after manifests |
| `FieldChangeNode` | Stable resource reference, exact path/category and contents |

Every edge has a classification and references to typed evidence records:

| Edge | Meaning |
| --- | --- |
| `SOURCE_CONTRIBUTED_VALUE` | Resolver-confirmed contribution on the indicated before/after side |
| `VALUE_CHANGED_WITH_RESOURCE` | Co-observed value group/resource group; `ASSOCIATED` |
| `RESOURCE_CONTAINS_FIELD_CHANGE` | A semantic field change belongs to this stable resource |
| `VALUE_IMPACT_VERIFIED` | Single controlled change reproducibly yielded the referenced resources/fields |

Source and containment edges can be `VERIFIED` as descriptive facts even when
the overall analysis is `ASSOCIATED`. Only `VALUE_IMPACT_VERIFIED` represents a
verified value-impact relation. `source_ids` and `target_ids` are ordered tuples;
multi-source co-occurrence edges always describe the group, not each combination.
Opaque ordinal IDs are stable within a result and deterministic for the same
observations. They contain no raw values or paths and are not global identifiers.

```python
from pathlib import Path
from helm_valuetrace.impact import ImpactEngine, ImpactRequest
from helm_valuetrace.impact.report import safe_report
from helm_valuetrace.rendering import HelmCliRenderer, RenderRequest

engine = ImpactEngine(renderer=HelmCliRenderer())
request = ImpactRequest(
    render=RenderRequest(chart=Path("./chart"), namespace="staging"),
    helm_major_version=4,
    before_values=(Path("before.yaml"),),
    after_values=(Path("after.yaml"),),
)
result = engine.analyze(request)
report = safe_report(result)
# Trusted programmatic callers may inspect private graph paths/provenance.
# Never serialize internal dataclasses with asdict() for display or logging.
```

The engine does not import the CLI. A caller can inject the existing
`RenderAdapter` protocol; no new backend is implemented. Compatible adapters must
report the controlled context and use fingerprints stable across prepared sessions
within their engine. Results are defensively copied at observation time.

## Reuse and module boundaries

- `impact/models.py`: versioned immutable contracts and evidence vocabulary.
- `impact/engine.py`: one common capture, existing value resolution, interleaved
  rendering, reproducibility/control checks and paired comparison.
- `impact/graph.py`: bounded conversion of resolver/semantic evidence into nodes
  and relations; no graph framework or database.
- `impact/report.py`: explicit safe export; `impact/cli.py`: presentation only.
- `rendering/inputs.py`: the existing renderer's input-snapshot implementation,
  extracted without changing its security rules, shared by both sides.
- `rendering/semantic.py`: the existing field traversal is shared by effective
  values and resources through `compare_fields`/`compare_resources`. The same
  document identity/scope validation guards impact adapter observations.
- `rendering/reproducibility.py`: the existing checks accept captured observations
  through `check_observations`; render-check retains its adapter/session workflow.

Values-only comparison is a separate command: `helm-valuetrace diff` (merged from
Line A; `diff.py`, `diff_cli.py`, `output/diff.py`) compares two independently
resolved configurations, values and provenance, without rendering. Use `diff`
to see which effective values and winning sources changed, and `impact` to link
those changes to semantic manifest differences. See [commands](commands.md).
`impact` does not call `diff`; both reuse `trace_values`. The existing
reference-structure comparison remains unchanged. No values merge, YAML parser,
fingerprint algorithm, source-history engine or Helm execution implementation was
duplicated. Existing `trace_values`, YAML loading, semantic comparison and secure
rendering remain authoritative.

## Confidentiality and processing limits

Default JSON/human reports omit effective/manifest values, source filenames and
locations, configuration paths, raw manifest identities, dynamic field names,
private input hashes, fingerprints and raw Helm output. Public nodes use opaque
IDs and fixed categories. Resource kinds and structural manifest field paths use
the existing report allowlists; payload/dynamic paths are collapsed/redacted.
Public evidence gives safe classifications, counts, observation references and
limitation indicators. Source metadata and all exact paths remain internal.

The command is read-only and invokes only the existing local client renderer.
There is no deployment, live cluster requirement, dependency download, credential
discovery/upload, shell invocation or raw-argument logging. See
[render-check](render-check.md) for process/environment/output controls. Selected
Helm binaries and injected adapters must be trusted: process groups, timeouts,
private files and bounded processing are **not an OS sandbox** or memory/CPU/network
syscall isolation. The common initial snapshot is not atomic across source files;
avoid source edits during capture. Observed captured-input changes are rejected.

Additional impact bounds:

| Bound | Default / limit |
| --- | --- |
| Samples | 3 per side, configurable 2-10 (at most 20 renders total) |
| Ordered values files | At most 32 entries across both configurations |
| Effective changes | 256 by default; configurable through `GraphLimits` |
| Graph nodes / edges | 5000 each by default; configurable through `GraphLimits` |
| Hard ceiling for each graph limit | 10000 |
| Aggregate value processing | 100000 nodes, depth 64, 8 MiB canonical-content accounting across input/resolved views |
| Retained related provenance | 20000 references, 16 MiB serialized assignment contents/source-label accounting |

Capture and rendering retain `ExecutionLimits`, including aggregate captured
input bytes, per-process deadlines, output bytes, resource count and semantic-change
limits. Resource/field nodes count toward the graph bounds. Exceeded limits return
`INCONCLUSIVE`; graphs are never silently truncated into verified results.

Root application charts and values files remain the default scope. Explicit
`--local-dependencies` enables the [validated one-level local subset](local-dependencies.md).
Excluded dependency shapes, packaged charts/dependencies, symlinks/special files,
common/inline overrides and single whole-container transitions remain unsupported.
The render engine's unknown scopes, duplicate identities, unrecognized documents
and unsafe YAML limitations also apply. Helm schema/admission/defaulting checks
are outside this observation boundary. Empty/unsupported results are explicit.

## Working fixture demonstrations

The fixture's single comparison changes only `replicaCount`, from 1 to 3.
Observed with Helm v4.3.0:

```text
CONFIGURATION IMPACT: VERIFIED
Values: 1; resources: 1; fields: 1
Samples completed: before 3/3, after 3/3
  value-000001: modified, OBSERVED
  resource-000001 /spec/replicas: modified
```

The JSON contains `VALUE_IMPACT_VERIFIED` from `value-000001` to
`resource-000001` and `field-000001`, backed by six evidence records and six
interleaved observations. Source contributions and field membership have separate
evidence edges. Private API data retains the actual `("replicaCount",)` path.

For the ambiguous example, replace the after file with
`tests/fixtures/impact/after-multiple.yaml`; this changes both replica count and
image:

```text
CONFIGURATION IMPACT: ASSOCIATED
Values: 2; resources: 1; fields: 2
Samples completed: before 3/3, after 3/3
  value-000001: modified, NOT_ISOLATED
  value-000002: modified, NOT_ISOLATED
  resource-000001 /spec/replicas: modified
  resource-000001 /spec/template/spec/containers/0/image: modified
Group association only. Individual attribution requires controlled isolation.
```

Its JSON has one `VALUE_CHANGED_WITH_RESOURCE` group edge from two value IDs to
one resource ID, `verified_impact_relations: 0`, and no `VALUE_IMPACT_VERIFIED` edge.
Append `--output json` to either command for the full confidential graph.
