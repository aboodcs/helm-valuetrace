# Helm ValueTrace

> Trace exactly where every Helm value came from.

[![Version](https://img.shields.io/badge/version-v0.3.0rc8-2563eb.svg)](https://github.com/aboodcs/helm-valuetrace/releases)
[![Helm](https://img.shields.io/badge/Helm-3%20%7C%204-0f1689.svg?logo=helm)](https://helm.sh/)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776ab.svg?logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-16a34a.svg)](../LICENSE)
[![CI](https://github.com/aboodcs/helm-valuetrace/actions/workflows/test.yaml/badge.svg)](https://github.com/aboodcs/helm-valuetrace/actions/workflows/test.yaml)

Helm ValueTrace is a local, read-only debugging and auditing tool for Helm values. It shows the final value, the winning source, and the assignment history that produced it across chart defaults, `-f` values files, and `--set*` arguments.

The V3 series, a preview ([version identity](versioning.md)), adds repeatable local rendering, impact
analysis, offline diagnostics, Boolean experiments and Configuration Autopsy.
Start with the [command guide](commands.md) and the
[executed investigation](../examples/investigation/README.md). These observations
cannot establish live cluster state or production deployment success.

V3 also offers [validated local dependencies](local-dependencies.md)
through `--local-dependencies` for Trace, reference comparison, Impact and Diagnose.
This covers a bounded one-level unpacked subset, including aliases and flat globals.
WhyNot and Autopsy keep their root-only mutation boundary.

V3 applies Helm directory `.helmignore`
selection once at shared capture, so ignored defaults cannot supply provenance
or conceal effective changes. Explicit values files and raw archive Trace use
their separate Helm input semantics. See the [input policy](input-security.md).

![Helm ValueTrace overview](images/v0.2/v0.2.0-overview.png)

---

## Why ValueTrace?

Helm values arrive from chart `values.yaml` defaults, multiple environment `-f` files, and CI `--set*` arguments. Later sources silently overwrite earlier settings. Native `helm template` outputs only final Kubernetes manifests, while `helm get values` displays only raw user inputs. Neither command identifies which file or argument set `replicaCount` or toggled an ingress setting. ValueTrace makes resolution transparent and auditable before deployment.

---

## Installation

The current version is **0.3.0rc8**, a preview (Helm plugin `0.3.0-rc.8`;
see [version identity](versioning.md)). V3 is the product generation, not a semantic
version 3.0 release. The everyday installs (pipx, pip, the Helm plugin) are in the
[README](../README.md#install). This section installs from built artifacts instead, for
example on a machine without internet access: build them in a clone with
`python -m build`, which writes the wheel and the source archive to `dist/`.

CI runs every test on Linux with Python 3.10 to 3.14 and Helm 3.21.4 and 4.3.0. The
historical rc1 pilot kit has its own [beginner quick-start](pilot/START-HERE.md) and
[compatibility matrix](pilot-compatibility.md).

### Python wheel (`helm-valuetrace` and `vt`)

The wheel holds both programs. Use a new virtual environment and an offline wheelhouse
containing the declared runtime dependencies (PyYAML, jsonschema, referencing, textual and
their dependencies):

```bash
python3 -m venv /tmp/valuetrace-pilot
/tmp/valuetrace-pilot/bin/python -m pip install --no-index \
  --find-links /absolute/path/to/wheelhouse /absolute/path/to/helm_valuetrace-0.3.0rc8-py3-none-any.whl
/tmp/valuetrace-pilot/bin/python -m pip check
/tmp/valuetrace-pilot/bin/helm-valuetrace --help
/tmp/valuetrace-pilot/bin/vt --check
```

No editable install or `PYTHONPATH` is required. Offline wheels must match the
chosen Python and platform. Installation fails if required dependencies are absent.

### Local Helm plugin (source distribution)

Extract the built `.tar.gz` into a new directory. The archive includes the
source, plugin launcher and installer. Use absolute paths for the offline
wheelhouse. An isolated plugin directory leaves global plugins alone:

```bash
export HELM_DATA_HOME=/tmp/valuetrace-pilot-helm/data
export HELM_CONFIG_HOME=/tmp/valuetrace-pilot-helm/config
export HELM_CACHE_HOME=/tmp/valuetrace-pilot-helm/cache
export HELM_PLUGINS="$HELM_DATA_HOME/plugins"
export PIP_NO_INDEX=1
export PIP_FIND_LINKS=/absolute/path/to/wheelhouse
helm plugin install /absolute/path/to/extracted/helm_valuetrace-0.3.0rc8
helm valuetrace --help
# After the pilot:
helm plugin uninstall valuetrace
```

The hook creates a private Python environment within the local plugin. From this
working checkout, `./install-local.sh` is also supported; it honors `HELM_PLUGINS`.
This section needs no network once the wheelhouse is there. Analysis never
downloads chart dependencies; the install hook can use pip's network unless the
offline environment variables above are set.
Keep `HELM_PLUGINS` equal to `HELM_DATA_HOME/plugins` for this Helm 4 profile:
its local installer uses the data directory, while discovery honors `HELM_PLUGINS`.

### Building the supplied artifacts

With Python `build`, `setuptools>=77.0.3` and `wheel` already available offline:

```bash
PIP_NO_INDEX=1 SOURCE_DATE_EPOCH=1790695462 \
  python3 -m build --no-isolation --outdir /tmp/valuetrace-artifacts
```

No version bump, tag or publication is implied.

## Quick Start

The wheel installs a self-contained example below the environment's `share`
directory. Run from outside the source checkout:

```bash
export PATH=/tmp/valuetrace-pilot/bin:$PATH
cd /tmp/valuetrace-pilot/share/helm-valuetrace/examples/investigation
helm-valuetrace ./chart -f before.yaml --explain serviceTarget
helm-valuetrace impact ./chart --before-values before.yaml \
  --after-values after-selector.yaml --helm-major-version 4
helm-valuetrace diagnose ./chart --before-values before.yaml \
  --after-values after-release.yaml --helm-major-version 4 --output json
```

For plugin installations use `helm valuetrace` with the same arguments; the example
is at `examples/investigation` in the extracted archive. Follow the
[complete workflow](../examples/investigation/README.md) for reference-structure
comparison, WhyNot and Autopsy. Before/after commands take separate ordered file
lists; they do not use common `-f` inputs. All rendering commands require a local
trusted Helm executable and a supported local chart without dependencies (`impact` and
`diagnose` also accept [validated local dependencies](local-dependencies.md)).

Default trace/explain output includes source paths and redacted values. New V3
rendering/experiment reports use opaque references and omit private values, paths
and resource identities. Keep trace reports local when source names are sensitive.
See [command outcomes and exit codes](commands.md).

See the [local input and export policy](input-security.md) for supported
file types, YAML document merging, validation and remaining isolation limits.

---

## Core Features

- **Exact value provenance:** Trace every key back to its source file and YAML line number or CLI argument.
- **Override history:** Filter to overridden keys with `--only-overridden`, then inspect history with `--explain`.
- **Helm-compatible `--set*` support:** Accurately parses `--set`, `--set-string`, `--set-json`, `--set-file`, and `--set-literal`.
- **Unknown-key detection:** Catch misspelled keys with similarity-based hints before deploying.
- **Schema validation:** Validate against `values.schema.json` with strict failure modes (`--strict-schema`).
- **Automatic secret redaction:** Passwords, tokens, and credentials are automatically masked in all outputs by default.
- **Structured output:** Export results to human-readable `table`, automation-ready `json`, or structured `yaml`.
- **Policy enforcement:** Block unauthorized debug files (`--deny-source`) or CLI overrides (`--deny-cli-overrides`) in CI.

---

## Value Precedence

ValueTrace uses Helm's value precedence order (lowest to highest):

```text
Chart defaults (values.yaml)
      ↓
-f values files (left to right)
      ↓
--set-json
      ↓
--set
      ↓
--set-string
      ↓
--set-file
      ↓
--set-literal
```

User layers are evaluated first, after which chart defaults coalesce into any unassigned paths.

![Helm ValueTrace value precedence](images/v0.2/v0.2.0-precedence.png)

---

## Explain Mode

Use `--explain KEY` to inspect a key's winning source and complete assignment history:

```bash
helm valuetrace ./examples/layered/chart \
  -f ./examples/layered/development.yaml \
  -f ./examples/layered/production.yaml \
  --set image.tag=v2.0.0 \
  --explain image.tag
```

```text
image.tag

Final value:
  v2.0.0

Source history:
  examples/layered/chart/values.yaml:4: stable (default, overridden; image.tag)
  examples/layered/development.yaml:3: development (values-file, overridden; image.tag)
  examples/layered/production.yaml:3: production (values-file, overridden; image.tag)
  --set[1]: v2.0.0 (set, contributing; image.tag)

Final winner:
  --set[1]
```

![Helm ValueTrace precedence trace](images/v0.2/v0.2.0-terminal-precedence.png)

---

## Values files

`-f FILE` works as in Helm 3 and 4, in the main command, `diff` (`--before-values`,
`--after-values`) and the terminal app:

- Repeat it, or separate files with commas: `-f base.yaml,prod.yaml`.
- A file name with a comma goes in double quotes: `-f '"eu,west.yaml"'`. Helm reads each
  `-f` as one CSV line, so `-f x,y.yaml` is two files, `x` and `y.yaml`.
- `-f -` reads standard input, shown as `<stdin>` (for example `<stdin>:3`). Standard input
  can be read once, so `-` may appear only once; Helm accepts a second `-` and reads nothing.
  When `-` is the first file of a comma list, use the long form, `--values=-,prod.yaml`:
  `-f -,prod.yaml` is taken for an option.
- `-f <(command)`, `-f /dev/stdin` and a named pipe are read once in the same way and shown as
  `<pipe 1>`, `<stdin>` or the name of the pipe, also through `helm valuetrace`.
- `/dev/null` is an empty file. `--set-file KEY=<(command)` and `KEY=-` follow the same rules.
- In the terminal app, `-f -` and `-f /dev/stdin` work with `--report`, `--usage` and
  `--where`; the interactive app needs the terminal on standard input. `-f <(command)` works
  in the app too.

## CLI Overrides

ValueTrace models Helm's command-line override options:

| Flag | Purpose |
| --- | --- |
| `--set KEY=VALUE` | Standard typed override with scalar coercion (`true`, `123`, `null`) |
| `--set-string KEY=VALUE` | Force value to be treated strictly as a string |
| `--set-json KEY=JSON` | Parse value as JSON (objects, arrays, numbers, booleans) |
| `--set-json '{...}'` | Helm 4 only: one JSON object merged into the values given so far (a map merges into a map; anything else, `null` included, replaces). Refused under Helm 3 rules, as Helm 3 refuses it |
| `--set-file KEY=PATH` | Set key to the contents of a local file as a string; also a pipe, `KEY=<(command)`, or standard input, `KEY=-` |
| `--set-literal KEY=VALUE` | Preserve literal string value without comma or escape splitting |

**One known difference from Helm.** Helm 3 and Helm 4 drop an empty value inside a list item
when it is the last entry of a `--set` string: `--set 'c[1].x='` renders as if it were not
given, while `--set 'c[1].x=,a=1'` sets `c[1].x` to `""`. This looks like a bug in Helm's
`--set` parser, so ValueTrace does not copy it: it always sets the empty value, and shows
`c` as `[null, {"x": ""}]`. To get the same result from Helm, give the value with
`--set-literal 'c[1].x='` or `--set-json 'c[1].x=""'`, or in a values file
(`--set-string` is dropped the same way).

---

## Validation & Policy Enforcement

Enforce configuration correctness and block dangerous patterns in CI:

- **`--strict-unknown`**: Exits with code `2` if values files declare keys absent from the chart defaults that the schema does not explicitly allow (`properties`, `patternProperties`, or `additionalProperties` that is `true` or a schema). A key that a template names directly (`.Values.extra.foo`), or that sits inside a section a template names (`.Values.podLabels`), is known too; `.Values` used as a whole (`toYaml .Values`) names no key. Keys in list items are checked for swapped letters and near misses only. Suggests corrections for typos (e.g. `image.repostory` &rarr; `image.repository`).
- **`--strict-schema`**: Exits with code `2` if values fail `values.schema.json` validation (default: warn only).
- **`--reference-values FILE`**: Compare against a canonical key structure without merging its values (use `--strict-reference` to exit `2` on discrepancies).
- **`--deny-source PATTERN`**: Exits with code `2` if a `-f` file matches a name or glob pattern (e.g. `'*local-debug*'`).
- **`--deny-cli-overrides`**: Exits with code `2` if any `--set*` flag is supplied, enforcing pure file-driven GitOps.

![Helm ValueTrace policy validation](images/v0.2/v0.2.0-terminal-policy.png)

---

## Secret Redaction

**Secret redaction is enabled by default.**

A value is masked as `<redacted>` in table, JSON, YAML, explain and diff output when:

- **its key name looks secret:** `password`, `passwd`, `passphrase`, `secret`, `token`,
  `auth`, `credentials`, `api_key`, `*_key` names such as `private_key`, `connectionString`,
  and the words `pwd`, `dsn` and a final `pass` (`dbPass`, `db_pass`). A plain `key` is secret
  only inside a TLS or certificate section (`tls.key`, `ingress.tls.key`);
- **it is the `value` of an env-style entry whose `name` looks secret:**
  `{name: DB_PASSWORD, value: ...}` hides the value; `{name: LOG_LEVEL, value: info}` and
  `valueFrom` stay visible;
- **the value itself is a secret, whatever its key:** a URL with `user:password@`, a
  `-----BEGIN ... PRIVATE KEY-----` block, or `Password=`/`Pwd=` in a connection string.

Never hidden by these rules: booleans (`auth.enabled: true`), and names that only refer to a
Kubernetes Secret (`existingSecret`, `secretName`, `existingSecretName`, `secretKeyRef`).
Words that merely contain a secret word stay visible: `passive`, `bypass`, `compass`,
`keyName`, `cache.key`.

```text
KEY                   FINAL VALUE
credentials.password  <redacted>
users[0].token        <redacted>
db.url                <redacted>      # postgres://admin:...@db/app
auth.enabled          true
```

- `--redact-path PATH`: Redact specific exact paths and their children.
- `--redact-pattern PATTERN`: Add custom glob patterns for sensitive key names.
  Your own `--redact-path` and `--redact-pattern` always win: they hide booleans and
  `existingSecret`-style names too.
- `--no-redact`: Disable redaction to reveal plaintext values.

> Automatic redaction is heuristic and should not be treated as a guarantee that every possible secret will be detected. Always review reports before sharing.

---

## Output Formats

ValueTrace supports three output formats (default: `table`):

```bash
helm valuetrace ./examples/layered/chart -o json > report.json
helm valuetrace ./examples/layered/chart -o yaml > report.yaml
```

JSON and YAML outputs include final values, typed paths, contributing sources, and ordered assignment histories for automated CI/CD tooling.

---

## Common Examples

```bash
# 1. Trace chart defaults
helm valuetrace ./examples/layered/chart

# 2. Trace multiple values files and filter to overridden keys
helm valuetrace ./examples/layered/chart -f ./examples/layered/development.yaml -f ./examples/layered/production.yaml --only-overridden

# 3. Deep-dive into a single key's assignment history
helm valuetrace ./examples/layered/chart -f ./examples/layered/production.yaml --explain image.tag

# 4. Fail CI on unexpected keys or schema violations
helm valuetrace ./examples/layered/chart -f ./examples/layered/production.yaml --strict-schema --strict-unknown

# 5. Block debug values files from production deployments
helm valuetrace ./examples/layered/chart \
  -f ./examples/layered/development.yaml \
  -f ./examples/layered/production.yaml \
  --deny-source '*development*'
```

See [examples/layered](../examples/layered/README.md) for a cluster-free, multi-environment walkthrough.

---

## Exit Codes

ValueTrace returns deterministic exit codes for CI/CD automation:

| Code | Meaning |
| ---: | --- |
| `0` | Success: analysis completed; all enabled validations passed |
| `1` | Usage / input error: invalid arguments, missing file (including a missing `-f/--values` file: `Values file not found: PATH`), syntax error |
| `2` | Validation / policy violation: unknown keys, schema failure, denied source |
| `3` | Chart / dependency error: missing `Chart.yaml`, corrupt archive |
| `4` | Internal error: unexpected runtime exception |
| `5` | `diff --fail-on-changes` only: selected changes were found |

The advanced commands use `2` and `3` in their own way (for example `3` = inconclusive, which
is also what they return without Helm): see [command outcomes and exit codes](commands.md#exit-codes-and-confidentiality).

---

## Scope & Limitations

- **Local charts only:** Analyzes local chart directories and `.tgz` archives; does not fetch from remote HTTP or OCI registries.
- **Client-side only:** Runs entirely locally without connecting to a Kubernetes cluster or reading a `kubeconfig`.
- **Static template analysis:** `--template-analysis` statically scans `.Values.*` references; it does not evaluate dynamic template logic (`tpl`, `range`, `include`).
- **Subcharts:** Dependencies already in `charts/` are always read, as folders or packaged `.tgz` files, by Helm's rules for version ranges, aliases, tags, conditions, `import-values` and `requirements.yaml`. Nothing is downloaded: run `helm dependency update` first. Packaged charts in `charts/` must end in `.tgz`.
- **YAML keys:** number and true/false keys become text, as in Helm. Keys that are null, a list or a mapping are refused with the line number.

![Helm ValueTrace subchart provenance](images/v0.2/v0.2.0-subcharts-architecture.png)

![Helm ValueTrace template analysis](images/v0.2/v0.2.0-terminal-template-analysis.png)

---

## Troubleshooting

The [README troubleshooting table](https://github.com/aboodcs/helm-valuetrace#troubleshooting)
covers the terminal app, `vt`, Helm versions and installing. Three that concern this engine:

### Python version is too old

ValueTrace requires Python 3.10 or newer. On an older Python, pip says
`Ignored the following versions that require a different python version: ... Requires-Python >=3.10`.
Check with `python3 --version`, then install Python 3.10 or newer, or use a virtual environment
that has it.

### Plugin installed but command is unavailable

Ensure the plugin directory is detected by Helm:

```bash
helm plugin list
helm valuetrace --version
```

If missing, reinstall using `./install-local.sh`. With Helm 4, a Git source needs
`helm plugin install https://github.com/aboodcs/helm-valuetrace --verify=false`.

### Chart directory error

`Error: Chart.yaml not found in: PATH. Give the folder that contains Chart.yaml, or a packaged .tgz chart`
(exit status 3). Give the chart's root folder, the one that contains `Chart.yaml`, or a packaged
`.tgz` chart.

---

## Development

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
pytest                      # the engine
(cd tui && pytest)          # the terminal app
ruff check src tests tui scripts
ruff format --check src tests tui scripts
```

---

## Contributing

Issues and pull requests are welcome on [GitHub](https://github.com/aboodcs/helm-valuetrace). Please ensure changes include tests and pass the checks above (see [CONTRIBUTING.md](../CONTRIBUTING.md)).

---

## License

Distributed under the [MIT License](../LICENSE).
