# The command line

Everything `helm-valuetrace` does. The everyday commands are in the
[README](../README.md#on-your-own-chart), and every option of every command is in
[FEATURES.md](FEATURES.md).

| Command | What it answers |
| --- | --- |
| `helm-valuetrace CHART -f FILE` | Where does every value come from? |
| `helm-valuetrace CHART -f FILE --explain KEY` | Who set this one, and what did it replace? |
| `helm-valuetrace history KEY CHART -f FILE` | Which Git commit changed it, and why? ([guide](guide/history.md)) |
| `helm-valuetrace diff --before-chart CHART --after-chart CHART` | How do two setups differ? ([guide](guide/compare.md)) |

With the Helm plugin the command is `helm valuetrace` with the same arguments. A chart folder
that is itself called `diff` or `history` needs a path: `./diff`.

## Which value wins

![Seven steps from lowest to highest; the highest step that sets a value wins](images/precedence.svg)

From lowest to highest: the chart's `values.yaml`, the `-f` files from left to right, `--set-json`,
`--set`, `--set-string`, `--set-file`, `--set-literal`.

The user's files and options are merged first; the chart's defaults then fill what is missing.

## One value: `--explain`

The final value, every place that set it in order, and the winner:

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

## `--set` options

The same options as in Helm:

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

## Checks for CI

Each of these makes the command exit with status `2` when it finds something:

- **`--strict-unknown`**: Exits with code `2` if values files declare keys absent from the chart defaults that the schema does not explicitly allow (`properties`, `patternProperties`, or `additionalProperties` that is `true` or a schema). A key that a template names directly (`.Values.extra.foo`), or that sits inside a section a template names (`.Values.podLabels`), is known too; `.Values` used as a whole (`toYaml .Values`) names no key. Keys in list items are checked for swapped letters and near misses only. Suggests corrections for typos (e.g. `image.repostory` &rarr; `image.repository`).
- **`--strict-schema`**: Exits with code `2` if values fail `values.schema.json` validation (default: warn only).
- **`--reference-values FILE`**: Compare against a canonical key structure without merging its values (use `--strict-reference` to exit `2` on discrepancies).
- **`--deny-source PATTERN`**: Exits with code `2` if a `-f` file matches a name or glob pattern (e.g. `'*local-debug*'`).
- **`--deny-cli-overrides`**: Exits with code `2` if any `--set*` flag is supplied, enforcing pure file-driven GitOps.

## Secrets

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

## Output formats

`-o table` (the default), `-o json` and `-o yaml`. JSON and YAML hold the final values, their
paths, every contributing source and the ordered assignments.

```bash
helm valuetrace ./examples/layered/chart -o json > report.json
```

More worked examples: [examples/layered](../examples/layered/README.md).

## Exit codes

| Code | Meaning |
| ---: | --- |
| `0` | Success: analysis completed; all enabled validations passed |
| `1` | Usage / input error: invalid arguments, missing file, syntax error; `history` without a Git repository |
| `2` | Validation / policy violation: unknown keys, schema failure, denied source |
| `3` | Chart / dependency error: missing `Chart.yaml`, corrupt archive |
| `4` | Internal error: unexpected runtime exception |
| `5` | `diff --fail-on-changes` only: selected changes were found |

When the reader closes the output early (`helm-valuetrace CHART | head -1`), the command stops
quietly with status 141, the shell's own status for a closed pipe.

## Limits

- **Local charts only:** Analyzes local chart directories and `.tgz` archives; does not fetch from remote HTTP or OCI registries.
- **Client-side only:** Runs entirely locally without connecting to a Kubernetes cluster or reading a `kubeconfig`.
- **Static template analysis:** `--template-analysis` statically scans `.Values.*` references; it does not evaluate dynamic template logic (`tpl`, `range`, `include`).
- **Subcharts:** Dependencies already in `charts/` are always read, as folders or packaged `.tgz` files, by Helm's rules for version ranges, aliases, tags, conditions, `import-values` and `requirements.yaml`. Nothing is downloaded: run `helm dependency update` first. Packaged charts in `charts/` must end in `.tgz`.
- **Helm versions:** every rule is checked against Helm 3.21.4 and 4.3.0. An older Helm 3 can treat some `null` values, mostly those of subcharts, in another way (seen with 3.19.0).
- **YAML keys:** number and true/false keys become text, as in Helm. Keys that are null, a list or a mapping are refused with the line number.

## Install without internet access

Build the wheel in a clone with `python -m build`, and collect the wheels of the dependencies
with `pip download helm-valuetrace` on a machine that has access. Then:

```bash
python3 -m venv ~/valuetrace
~/valuetrace/bin/pip install --no-index --find-links /path/to/wheels helm-valuetrace
~/valuetrace/bin/vt --check
```

For the Helm plugin set `PIP_NO_INDEX=1` and `PIP_FIND_LINKS=/path/to/wheels` before
`./install-local.sh`.

Something does not work? See [troubleshooting](install.md#troubleshooting).
