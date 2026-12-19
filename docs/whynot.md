# WhyNot: bounded configuration witnesses

WhyNot asks whether an existing Boolean configuration value can be flipped to
produce an expected resource in a captured local Helm render. It never edits the
chart/values inputs, applies changes or connects to a cluster.

```sh
helm-valuetrace whynot ./chart -f production.yaml --expect-kind Ingress \
  --helm-major-version 4
helm valuetrace whynot ./chart -f production.yaml --expect-kind Ingress \
  --helm-major-version 4 --output json
```

## Goal and outcomes

Goal schema: `valuetrace.goal/v1`, type `RESOURCE_EXISTS`. Kind matching is literal
across the rendered resource set, including its rendered namespaces/API groups.
It means at least one resource of that kind appears, not that it passes Kubernetes
admission, works at runtime or was absent/deleted in a live cluster.

`--expect-name NAME` optionally adds exact name matching. If that matches more
than one actual resource identity (for example across namespaces), evaluation is
inconclusive; no identity is guessed. Duplicate identities, unknown scopes and
unsupported YAML/documents fail through existing semantic validation.

| Status | Meaning | Exit |
| --- | --- | ---: |
| `GOAL_ALREADY_SATISFIED` | Repeated baseline already contains the goal; no mutation needed | 0 |
| `WITNESS_FOUND` | One or more controlled repeated Boolean experiments achieved the goal | 0 |
| `NO_WITNESS_OBSERVED` | No tested eligible candidate achieved the goal within this set/budget | 2 |
| `INCONCLUSIVE` | Inputs, controls, rendering, verification or global budgets were unreliable/incomplete | 3 |

Usage errors exit 1; unexpected CLI/report failures exit 4. Requested export
failure exits 3 and is separately reported; it does not overwrite the analysis
status or claim export success.

An exhausted candidate budget never proves impossibility. Verified bounded
witnesses are not claimed unique, globally minimal, necessary or universally
sufficient. No-difference observations never imply universal determinism.

## Candidate scope

Candidates come from existing resolved effective Booleans whose paths also have
Boolean declarations in chart defaults. The existing provenance resolver must
identify one unambiguous surviving default/values-file contribution matching the
effective Boolean. Ordinary ordered overrides/history are supported; generated
or ambiguous provenance is excluded.

Each experiment flips exactly one Boolean, in either direction. No new keys are
guessed. Mapping path segments use `[A-Za-z_][A-Za-z0-9_-]{0,127}`, up to 32
segments. Indexed paths, literal dotted/special keys, containers, non-Booleans,
unknown keys and inline `--set*` inputs are outside this slice. Inline overrides
are rejected rather than given an unverified mutation-precedence interpretation.
Packaged/dependent/library charts and unsupported input files inherit the impact
engine's explicit limitations.

Automatic ordering prioritizes literal references found by the existing static
template analyzer, then canonical path ordering. This is advisory relevance,
not a prediction of dynamic template execution or proof of causality. Helper,
computed-key and context-switch limitations remain. The engine never hardcodes a
particular Boolean name or target kind.

Advanced users can restrict discovery with repeatable selections:

```sh
helm-valuetrace whynot ./chart -f production.yaml --expect-kind Ingress \
  --helm-major-version 4 --candidate networking.publish --candidate routing.disabled
```

Selections are deduplicated and deterministically ordered. Unsupported/unknown
explicit selections produce `INCONCLUSIVE`; they do not authorize new keys.
The considered count is scanned Boolean leaves; eligible count is after scope
and explicit selection; selected count applies the candidate budget. Exclusions
are counted by safe reason without exposing paths. `eligible_search_complete`
concerns this eligible set only, not all possible configurations.

## Experiment sequence and evidence

1. Capture the chart and ordered values once using existing bounded private input
   snapshots. Resolve through the existing provenance engine and explicit Helm
   major semantics. No alternate values-merging or YAML implementation is used.
2. Prepare one baseline render session. Render three samples by default; validate
   complete compatible resources, full version/context and semantic reproducibility
   before evaluating the goal. Unstable baselines cannot yield confident outcomes.
3. For each selected candidate, create a mode-0600 minimal JSON values overlay in
   a private temporary directory **outside** the chart. JSON is a Helm-compatible
   values representation. Append it after all captured ordered values files.
4. Resolve the actual overlay configuration with the same existing resolver.
   Require precisely one modified Boolean at the selected path, with the expected
   before/after values. Any other effective difference invalidates the experiment.
5. Render the candidate for the sample budget, including negative candidates.
   Reuse existing semantic comparison and reproducibility checks. Release,
   namespace, capabilities, mode and full Helm version must match on every sample.
6. Render one fresh baseline control through the **same prepared baseline
   session** after each candidate. It must match the original baseline in both
   semantic resources and fingerprint. This exposes observable time drift while
   avoiding a complete baseline analysis for every candidate.
7. Compare the candidate resources to the established baseline. When the goal is
   consistently present, retain a separate verified witness and an existing typed
   impact graph containing the single value change, provenance, resources, fields
   and controlled-observation evidence. Multiple witnesses remain alternatives.

Default render calls are `3 + 4 × N` for N completed candidates (51 for 12). Each
prepared Helm session also performs its existing bounded version probe. No extra
full baseline render/values analysis is performed per candidate.

Captured input and overlay signatures are checked around rendering and after
adapter contexts close. A later unreliable experiment or global execution/evidence
budget failure makes the overall result inconclusive and removes witness claims;
completed observed experiment facts remain recorded. Candidate-budget truncation
instead reports bounded results with `budget_exhausted: true` and incomplete
eligible search.

A witness is evidence that this specific observed controlled change repeatedly
produced the resource under captured inputs. Finite samples and control rechecks
cannot rule out all rare or synchronized hidden temporal effects. No template
function is named as the cause based on static reference ranking.

## Programmatic API and contracts

```python
from pathlib import Path
from helm_valuetrace.rendering import RenderRequest
from helm_valuetrace.whynot import GoalSpec, WhyNotEngine, WhyNotRequest
from helm_valuetrace.whynot.report import confidential_report

request = WhyNotRequest(
    render=RenderRequest(Path("./chart"), values_files=(Path("production.yaml"),)),
    helm_major_version=4,
    goal=GoalSpec("Ingress"),
)
result = WhyNotEngine().analyze(request)
public = confidential_report(result)  # frozen object with immutable JSON bytes
print(public.payload_json.decode("ascii"))
# public.to_dict() returns an independent safe copy.
```

An existing `RenderAdapter` may be injected. The API does not import CLI modules.
Goal specifications, candidate mutations, observations, witnesses, results and
confidential reports use frozen typed dataclasses. Internal resources are canonical
bytes, paths are tuples and provenance uses existing immutable impact records.
Public result/report schema is `valuetrace.whynot/v1`.

| Module | Responsibility |
| --- | --- |
| `whynot/models.py` | Immutable versioned contracts and safe status vocabulary |
| `whynot/candidates.py` | Scoped discovery, advisory ranking and minimal overlay construction |
| `whynot/goal.py` | One supported goal and unambiguous exact-name evaluation |
| `whynot/engine.py` | Captured baseline reuse, bounded execution and witness verification |
| `whynot/report.py` | Explicit confidential export and immutable JSON report |
| `whynot/export.py` | Deliberately requested private reproduction artifacts |
| `whynot/cli.py` | Presentation using existing value-source/context CLI helpers |
| `impact/controlled.py` | Existing bounded resolution/control checks extracted for reuse |

The existing impact engine still uses the same resolver/control implementation.
The graph builder, semantic comparator, fingerprint engine, renderer and process
executor are reused. No new renderer, graph framework/database or values resolver
was added.

## Confidentiality and actionable witness export

Default reports omit Boolean directions/values, configuration paths, actual
resource identities, source paths/history, manifest payloads, hashes, fingerprints
and raw Helm stderr. Known Kubernetes kind names and safe structural field paths
use existing allowlists. Custom requested kinds/names remain withheld. Evidence
uses opaque analysis-local references; graph IDs are scoped to each witness.

To deliberately disclose actionable witness paths locally:

```sh
helm-valuetrace whynot ./chart -f production.yaml --expect-kind Ingress \
  --helm-major-version 4 --export-witnesses ./local-whynot-witnesses
```

The destination must be a **new directory**, outside the chart and values inputs,
with existing non-symlink parents. Existing files/directories, symlink components
and `..` traversal are rejected. The directory is mode 0700; files are mode 0600
and created exclusively, without overwrite. No export is created without a
verified witness. A safe export status is reported without printing its path.

`index.json` (`valuetrace.whynot-export/v1`) lists alternatives. Each
`witness-000001.values.json` contains only that witness's minimal Boolean overlay,
not complete values or credentials. It intentionally contains potentially
sensitive candidate **path names and Boolean values**; keep it private. Select
**one** alternative and use it as a final `-f` file for local rendering reproduction.
It is an experiment artifact, not an automatically recommended deployment fix.

Normal/error paths clean temporary snapshots and overlays. Export write failures
clean created partial artifacts where the filesystem permits cleanup. Hostile
same-user filesystem races, secure memory erasure and crash durability are outside
this boundary. Programmatic exports must receive the matching original request
and a trusted engine-produced result.

## Processing and execution limits

| Limit | Default | Hard maximum |
| --- | ---: | ---: |
| Candidates selected | 12 | 32 |
| Samples per configuration | 3 | 5 (minimum 2) |
| Overall render calls, including baseline controls/failed attempts | 60 | 200 |
| Overall execution deadline | 120 seconds | 300 seconds |
| Retained evidence accounting | 32 MiB | 64 MiB |
| Evidence accounting nodes / depth | 500000 / 128 | fixed |
| Ordered baseline values files | 32 | 32 |
| Requested explicit paths | 32 | 32 |
| Safe JSON report, including CLI export status | 1 MiB | fixed |
| Requested witness-export payloads | 128 KiB | fixed |

CLI controls include `--max-candidates`, `--samples`, `--max-renders`,
`--total-timeout` and existing per-process `--timeout`/`--max-output-bytes`.
`SearchLimits` additionally controls evidence bytes programmatically. Higher
candidate/sample budgets may require a higher overall render budget. A candidate
is not started without capacity for its full sample/control sequence.

Evidence accounting includes selected candidate provenance as it is created,
immutable observations and retained witness graphs. Existing captured-input,
resolved-value, manifest and graph limits also apply; bounded transient parsing
and graph construction are not an address-space quota. Limits are never silently
truncated into a successful observation.

The monotonic overall deadline is checked between stages and clips each default
Helm subprocess timeout, including version probes, to remaining time. Bounded
Python/filesystem processing and cleanup can add overhead. Injected adapters are
trusted and must honor request limits; arbitrary in-process adapter code cannot be
forcibly preempted by this API.

Execution remains local/read-only with respect to inputs and cluster resources.
No dependency download, deployment, credential discovery or upload is performed.
Private inputs, credential-free environments and subprocess group termination are
inherited from [render-check](render-check.md). They are **not an OS sandbox** or
network/CPU/address-space isolation. The Helm executable must be trusted. Initial
multi-file capture is not atomic; captured-source context and finite observations
remain explicit limitations. Real Helm 3 requires separate verification.

## Executed fixture examples

```sh
./bin/valuetrace whynot tests/fixtures/whynot -f tests/fixtures/whynot/production.yaml --expect-kind Ingress --helm-major-version 4
./bin/valuetrace whynot tests/fixtures/whynot -f tests/fixtures/whynot/production.yaml --expect-kind StatefulSet --helm-major-version 4
./bin/valuetrace whynot tests/fixtures/whynot -f tests/fixtures/whynot/unreliable.yaml --expect-kind Ingress --helm-major-version 4
```

Real Helm v4.3.0 produced respectively `WITNESS_FOUND` (one witness/two experiments,
11 renders), `NO_WITNESS_OBSERVED` (zero witnesses/two experiments, 11 renders),
and `INCONCLUSIVE` (unstable baseline, three renders). Append `--output json` for
the full safe evidence report. (The original executed-verification record is kept
privately, outside this repository.)
