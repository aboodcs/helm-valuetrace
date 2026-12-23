# Experimental local rendering check

`render-check` renders an unpacked local chart three times from a single private
snapshot. It compares Kubernetes resources and their fields, ignoring YAML
formatting, mapping order and document order. Array order remains significant.
Helm performs all values merging. Existing trace, explain, comparison and
validation behavior is unchanged.

```sh
helm-valuetrace render-check ./chart -f base.yaml -f production.yaml
helm-valuetrace render-check ./chart --set-string image.tag=next -o json
helm valuetrace render-check ./chart -f values.yaml

# From an uninstalled source checkout:
PYTHONPATH=src python3 -m helm_valuetrace.cli render-check tests/fixtures/rendering
PYTHONPATH=src python3 -m helm_valuetrace.cli render-check tests/fixtures/rendering --set randomize=true
```

The second fixture command produces observable differences in a ConfigMap and a
Secret. The detector reports observations, without inferring which template
function caused them.

| Exit | Meaning |
| --- | --- |
| 0 | `NO_DIFFERENCES_OBSERVED` in the requested samples |
| 1 | CLI usage error |
| 2 | `DIFFERENCES_OBSERVED`, all samples and comparisons completed |
| 3 | `INCONCLUSIVE`: inputs, execution or comparison could not be completed reliably |
| 4 | Unexpected CLI/report failure; details withheld |

An inconclusive result can retain `differences_observed: true` if an earlier
successful comparison observed a difference. Otherwise that field is `null`.
No differences observed is never a mathematical guarantee of determinism.

## Inputs and supported context

Requires trusted Helm 3.16+ or Helm 4 and POSIX process APIs. The binary is selected
by `--helm-executable`, then the invoking plugin's `HELM_BIN`, then `helm` on PATH.
`--helm-version v4.3.0` requires an exact version; there are no binary downloads or
fallback implementations. The executable's file identity is checked between
samples. A different binary requires a separate check.

Defaults are release `valuetrace-check`, namespace `default`, Kubernetes `1.30.0`,
install mode, bundled Helm API capabilities plus any repeated `--api-versions`,
and inclusion of CRDs, hooks and test resources. Flags `--release-name`,
`--namespace`, `--kube-version`, `--is-upgrade` override those defaults. As a Helm
plugin (`helm valuetrace render-check CHART -n foo`), Helm keeps `-n/--namespace` for
itself and passes it as `HELM_NAMESPACE`, which then becomes the default; this applies
to `impact`, `diagnose`, `whynot` and `autopsy` too. Helm's
bundled API capabilities depend on its version, which is recorded in each sample.
NOTES and warnings are outside manifest comparison; diagnostic content is withheld.

Ordered `-f` files and repeated `--set`, `--set-string`, `--set-json`,
`--set-literal` are passed to Helm. Helm's precedence applies; ValueTrace does not
reimplement it. The rendering slice rejects `--set-file`, URL inputs, chart
archives, all symlinks and special files, and packaged `.tgz`/`.tar.gz` files
inside the chart. Supply dependencies as unpacked directories in `charts/`.
Missing dependencies fail; dependency update/build is never invoked.

JSON uses schema `valuetrace.render/v1`. Resource identity is API group, kind,
effective namespace and name; API version changes appear as field modifications.
Known built-in scopes are explicit; included CRDs supply custom scopes. Unknown
scopes, `List` wrappers, duplicate resource identities, unnamed/generateName-only
objects, non-resource documents, duplicate YAML keys, merge keys, unsupported tags,
recursive aliases and unsafe/non-JSON scalar types fail the comparison. Empty or
comment-only documents are accepted, including an entirely empty rendering.
There is no API admission validation, defaulting or list reordering.

## Architecture and reuse

`rendering/contracts.py` defines `RenderRequest`, `RenderResult`, resource and
field-change types and `RenderAdapter`/`RenderSession` protocols. A consumer opens
`adapter.prepare(request)` once, then calls `session.render()` for each sample.
This boundary owns snapshot lifetime and allows a later Go SDK adapter without
changing the experiment orchestration.

`helm_cli.py` prepares the snapshot and controlled environment and implements the
CLI adapter. `execution.py` owns the injectable bounded process executor.
`semantic.py` reuses the existing bounded safe YAML loader, adds strict manifest
handling, normalizes JSON numbers and mapping order, fingerprints, and compares.
`reproducibility.py` depends on the protocols and semantic comparison, not CLI
commands. Comparisons are against sample 1. Full resources, exact paths, operation
types and before/after values remain internal for future causal analysis.
Each adapter result is validated and copied before the next call, so an adapter
reusing mutable dictionaries cannot rewrite earlier evidence. Semantic comparison
runs even when fingerprints match; inconsistent fingerprints, duplicate identities,
excess resources and incompatible results make the experiment inconclusive.
`report.py` explicitly constructs a safe export; never use `dataclasses.asdict`
on internal results. `rendering/cli.py` uses the existing shared value-source
argument helper and terminal escaping.

```python
from pathlib import Path
from helm_valuetrace.rendering import HelmCliRenderer, RenderRequest, check_reproducibility
from helm_valuetrace.rendering.report import safe_report

renderer = HelmCliRenderer()
request = RenderRequest(chart=Path("./chart"), namespace="staging")
result = check_reproducibility(request, renderer)
report = safe_report(result, renderer.semantics)
# For a single render:
with renderer.prepare(request) as session:
    rendered = session.render()
```

## Confidentiality and fingerprint lifetime

No manifest values, resource names, manifest namespaces, dynamic field keys or
raw Helm output are exported. Resource references are opaque keyed tokens;
field paths retain allowlisted Kubernetes field names and array indices. Payload
maps such as `data`/`stringData` are reported at the parent path. The internal
comparison still knows the exact changed fields, including Secret-only changes.
Default redaction is mandatory; render-check has no `--no-redact` escape hatch.
Public context keeps controlled numeric/boolean metadata but redacts release,
namespace and custom API version strings. Full context stays internal. Diagnostics
and limitations use fixed allowlists; arbitrary adapter messages and malformed
fingerprint/version metadata are withheld, including on failed experiments.

Fingerprints are HMAC-SHA256 of canonical complete resources with a random private
32-byte key per `SemanticEngine`. They are stable for identical semantics within
that engine, across prepared sessions as well as samples, including confidential
contents. A new engine intentionally generates unlinkable fingerprints. An
unkeyed stable hash of low-entropy secrets would permit offline guessing. A
trusted caller can explicitly supply a >=32-byte private key to `SemanticEngine`
when cross-process comparison is required; key storage is the caller's concern.
Keys are never included in results. JSON object keys, changes and resource order
are sorted; HMACs and resource tokens intentionally vary between fresh engines.

## Execution boundary and limits

Only fixed local `helm version` and client `helm template` commands run, without
a shell. DNS template support is not enabled, dependency downloads are not
enabled, and Helm schema validation is explicitly disabled to prevent remote
JSON schema retrieval. Use the existing trace/schema validation separately.
Lookup has only client-mode behavior; there is no deployment, server-side dry
run, credential upload or cluster inspection.

The renderer does not copy the caller's environment. It uses a private HOME,
XDG/Helm configuration, cache and plugin locations, and an empty kubeconfig.
Chart and values inputs are copied through no-follow file descriptors into a
private temporary directory; the caller's inputs are never written. Changes
during an individual read are rejected. Once prepared, later edits to the source
cannot affect the samples. The initial snapshot is **not an atomic transaction**
across multiple files: callers must avoid editing inputs during preparation.
The prepared chart and values entry names and contents are captured in an internal
signature, verified before and after every render using the same bounded no-follow
reads. Changes to prepared inputs produce `PREPARED_INPUT_CHANGED` and an
inconclusive experiment. These private input hashes are never exported. This
detects observed changes; a malicious same-user process restoring bytes between
checks is outside the execution boundary.
Files and temporary directories are cleaned on success, failure and cancellation.
Raw stderr is discarded immediately and raw failure stdout is withheld.

Default bounds per execution/check:

| Bound | Default | Hard ceiling |
| --- | --- | --- |
| Render wall time per sample | 20 seconds | 300 seconds |
| Version probe wall time | min(5 seconds, configured timeout) | 5 seconds |
| Combined stdout + stderr per process | 8 MiB | 32 MiB |
| Aggregate snapshotted inputs + inline override bytes | 32 MiB | 64 MiB |
| Snapshot entries and supplied values/override count | 4096 | 10000 |
| Resources per render | 1000 | 10000 |
| Changed fields/resources per sample comparison | 2000 | 10000 |
| YAML nodes, expanded nodes, aggregate normalized nodes | 100000 | 100000 |
| YAML depth and chart directory depth | 64 | 64 |
| Rendering samples | 3 | 20 (minimum 2) |

Alias-expanded serialized contents also share the output byte budget. Limits are
configurable through `ExecutionLimits`; the CLI exposes `--timeout`,
`--max-output-bytes`, and `--samples`. Bound violations produce `INCONCLUSIVE`,
never a partial success. The process group is killed on failure or deadline,
including descendants retaining output pipes.

This is **not an OS sandbox**: there is no filesystem namespace, network syscall
filter, CPU quota or address-space limit. The selected Helm executable must be
trusted. A compromised binary can access the host as the current user, escape a
process group or use the network. Time and input/output limits do not prevent a
Helm allocation spike. Private snapshots contain secrets on local temporary
storage while active; Python memory is not securely erased. Hostile local users
with equivalent privileges, sudden process termination and host failures are
outside this cleanup/confidentiality boundary. No OS-level network-isolation
claim is made. Inputs exceeding these boundaries need a separately sandboxed
adapter before being accepted.

## Offline verification

```sh
PYTHONPATH=src python3 -m pytest tests/unit/test_rendering.py -q
PYTHONPATH=src python3 -m pytest tests/unit/test_rendering_stabilization.py -q
PYTHONPATH=src python3 -m pytest tests/test_cli.py tests/test_helm_compat.py tests/test_release_regressions.py -q
ruff check src tests
ruff format --check src tests
```

Unit tests inject the executor and require no Helm or network. Real Helm tests
use only the installed binary and skip when absent; they never download it.
