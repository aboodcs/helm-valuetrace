# ValueTrace TUI (preview)

A terminal app for [Helm ValueTrace](https://github.com/aboodcs/helm-valuetrace/blob/main/README.md). It answers three questions about a Helm
setup: **which file and line set this value, what is unused, and what is wrong.** It only
reads: it never changes your files and never contacts a cluster.

## Start

From the root of this repository:

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install .
valuetrace-tui
```

The first screen lists the charts near you and a **built-in demo**. Press Enter on one of them,
add your values files in the order you give them to `helm -f`, and press `Ctrl+R`.

If you know the files, skip these screens:

```bash
valuetrace-tui CHART -f values.yaml -f values-prod.yaml --analyze
```

You need Linux (macOS should work but is not tested yet) and Python 3.10 or newer. Helm 3 or 4 is optional: without it the app
uses the rules of Helm 3, says so, and cannot tell what is unused. `valuetrace-tui --check` shows what was found.

## The screen

Every view has the same parts: the chart and its problems on top, the list on the left, the
details of the selected row on the right, and the keys at the bottom.

| Key | View | What it shows |
| --- | --- | --- |
| `1` | Values | every final value; the details show each file and line that set it, and the winner |
| `2` | Unused | values that change nothing in the rendered chart |
| `3` | Problems | schema errors, unknown keys, type changes, YAML traps |
| `4` | Sources | every file and option in order, with secrets hidden; subcharts and whether they are on |
| `5` | Help | every key and word on one page |

A key does the same in every view:

| Key | What it does |
| --- | --- |
| `Up` `Down` | move |
| `Tab` | go between the list and the details |
| `Enter` | open the file at the line that set the value |
| `/` | filter the list; in a file, find text |
| `:` | type a command or part of any value name |
| `Esc` | go back, or clear the filter |
| `?` | help |
| `q` | quit |

On the first screen, where you type a chart's path, `q` is a letter: press `Ctrl+Q` to quit
there. Some views have one or two keys more, shown in the bottom bar. All of them are in
[docs/FEATURES.md](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/FEATURES.md). `:compare` puts your setup next to another one, for
example the chart's defaults.

### The word in the STATE column

| Word | Meaning |
| --- | --- |
| `default` | nobody changed the chart's own value |
| `changed` | a later file or `--set` replaced it |
| `added` | it is not in the chart's defaults; check the spelling |
| `secret` | hidden, because the name looks sensitive |
| `warning`, `error` | there is a problem with it; the details say which |

## Without the app: scripts and CI

```bash
valuetrace-tui CHART -f values-prod.yaml --report                    # a table as plain text
valuetrace-tui CHART -f values-prod.yaml --report --fail-on warning  # exit status 2 on a problem
```

## Where each value ends up (view 2, `--usage`, `--where`)

`helm template` shows the manifests and `helm get values` shows the inputs, but neither says
which manifest field a given value reaches. ValueTrace answers that **by observation**: it
renders the chart with unique marker values and looks for the markers in the output, so it
works through `range`, `include`, `quote` and `b64enc` without parsing templates. Numbers are
only changed by a few units, and the manifests compared, so a chart that loops over a number
cannot use much memory; each Helm process is limited to 400 MB (Linux) as well.

    valuetrace-tui . --where image.tag     # who set it AND where it ends up
    valuetrace-tui . --usage               # every value, plus the ones nothing reacts to
    valuetrace-tui . --usage --fail-on-unused    # exit status 2 in CI if a value is unused

In the app, view 2 lists the values without effect, the ones you set yourself first, and the
details of every value have a `Used in:` line.

What it proves: a value that is found really reaches that field. What it does not prove:
**not seen** only means the marker never reached the output; the chart may hide the value
(for example in a hash) or use it only under a condition. Switches (`enabled: true/false`) are
flipped one at a time (first 200), so values that appear only when a switch is on are reported
as `conditional`. A switch inside a switch that is off (`ing.tls.enabled` while `ing.enabled`
is false) is flipped again with its parent switches on. Empty maps and lists get one marked
entry; when the chart refuses some of them, only those are "not tested". Null, empty text and decimal values cannot carry a marker. Every value gets exactly one
verdict, and the counts add up to the number of values. Values are never printed by this
feature, secrets included, and nothing contacts a cluster.

Good to know:

- **Not sure** means the value was not seen, but the tool does not claim it is unused: a
  template refers to it directly (`eq .Values.mode "simple"`, `.Values.name | trunc 5`), or a
  probe failed (the chart refused a test value or a switch). The reason is printed next to it.
  `--fail-on-unused` counts NOT SEEN only, never "not sure".
- **Not tested** values are listed by name with the reason, and view 2 shows how many there are.
- Values that the chart compares with a word (for example `kind: Deployment`) are kept real,
  otherwise the whole resource would vanish from the test render.
- Resources that need a cluster API (`.Capabilities.APIVersions.Has`) are rendered as if the
  API exists.
- **Only run this on charts you trust.** To find the markers, Helm renders the chart, and a
  chart can call template functions such as `getHostByName` (a DNS lookup) while rendering.
  ValueTrace itself never contacts a cluster (no kubeconfig, empty HOME) and never writes to
  your files.

## Problems it finds (view 3)

| Problem | Example | Why it matters (verified against Helm 3 and 4) |
| --- | --- | --- |
| Typo / unknown key | `imaage.pullPolicy` | Helm accepts it silently and nothing uses it. Suggests the near match. |
| YAML trap: yes/no/on/off | `country: NO` | Helm reads it as `false`. |
| YAML trap: leading zero | `mode: 0755` | Helm reads it as `493`. |
| YAML trap: version-like number | `version: 1.10` | Helm reads it as `1.1`. |
| Type changed between sources | `replicaCount: "3"` over `3` | Often breaks the schema or the template. |
| Schema errors, explicit nulls, denied sources | | Shown with plain-language reasons. |

YAML traps are found in list items too (`- NO`, `[NO, yes]`, `enabled: no` inside an item).
In the chart's own `values.yaml` they are notes, not warnings: you may not own the chart, and
`--report --fail-on warning` should not fail on it.

Notes (for example "this file replaced that value") are hidden until you press `i`.

## Options

    valuetrace-tui [CHART] [-f FILE]... [--set|--set-string|--set-file|--set-json|--set-literal K=V]...
        [--reference-values FILE] [--deny-source PATTERN] [--deny-cli-overrides]
        [--redact-pattern GLOB] [--redact-path PATH] [--no-redact] [--helm-major-version 3|4]
        [--release-name NAME] [-n NAMESPACE] [--kube-version VERSION] [--api-versions API]...
        [--analyze] [--report [--fail-on error|warning]] [--usage [--fail-on-unused]]
        [--where KEY] [--no-session] [--clear-session] [--check] [--version]

`--helm-major` is accepted as a shorter name for `--helm-major-version`.

`--release-name`, `-n/--namespace`, `--kube-version` and `--api-versions` are what Helm is
told when values are rendered for `--usage`, `--where` and the Unused view. Use them when a
template depends on `.Release.Name`, `.Release.Namespace` or `.Capabilities`; without them
those values can only be "not sure". By default Helm's own defaults apply (release name
`vt-probe`). They are checked like the engine's: `--kube-version 1.30.0`, lowercase names.

`-f` reads files as Helm does: `-f a.yaml,b.yaml` is two files, and `-f -` reads standard
input (shown as `<stdin>`, with `--report`, `--usage` or `--where` only). `-f <(command)` works
everywhere, also in the app. See
[Values files](https://github.com/aboodcs/helm-valuetrace/blob/main/docs/engine-cli.md#values-files).

`--report`, `--usage` and `--where` print and exit; use one at a time. `--fail-on` works only
with `--report`, and `--fail-on-unused` only with `--usage`; any other combination stops with
exit status 1 and says which option needs which.

`--set*` semantics, application order and null handling are the engine's own, not
re-implemented here. The engine applies flag groups in Helm's fixed order
(`--set-json`, `--set`, `--set-string`, `--set-file`, `--set-literal`); the files screen
shows them in that order.

## Security

* Redaction is on by default and uses the engine's `redact_value` on **every** screen: the list,
  the tree, the whole history of a secret, Compare, Problems, search, and the files in
  Sources (sensitive values are masked inside the file text, including block scalars, aliases
  and flow maps; line numbers are preserved). A file that cannot be parsed is not displayed
  while redaction is on.
* A changed secret is reported as "changed, both values masked" without being shown. Value
  search matches only the displayed (masked) text, so it cannot be used to probe a secret.
* Detection is heuristic, as in the engine: by key name, by an env entry's `name`, and by value
  (a URL with a password, a private key). Review before sharing screenshots.
* `--no-redact` disables masking and keeps a `REDACTION OFF` warning in the header; `--report`, `--usage` and `--where` print the warning on stderr.
* All displayed text is escaped for terminal control characters and is never interpreted as markup.
* The app opens no network connection. It starts three programs: `helm version`, `helm template`
  (to find out what is unused; a chart's templates run in it, see above) and the engine's own
  isolated schema validator.
* Session memory (`~/.config/valuetrace-tui/session.json`, mode 0600) stores chart paths and
  values-file order only. It never stores `--set` options or any value. Use `--no-session` to
  disable it and `--clear-session` to delete it.

## Tests

    tui/scripts/run-tests.sh                  # whole suite, uses the repository's .venv
    HELM_BIN=/path/to/helm tui/scripts/run-tests.sh   # force a specific Helm

The suite uses the real engine (no mocks for engine results): provenance and resolved values
are compared with the engine CLI's JSON output and, when Helm is available, with
`helm template` for Helm 3 and 4; the UI is driven headlessly with Textual's pilot and also
launched in a real pseudo-terminal. Helm-dependent tests are skipped when no `helm` is found.

## Known limits

* Packaged `.tgz` charts are opened from the command line (`vt chart.tgz`); the chart picker
  lists folders only, and no session is saved for an archive.
* Subcharts must already be in `charts/`. Nothing is downloaded.
* It does not edit values, read remote or OCI charts, or run on Windows.
* An analysis cannot be stopped halfway.
* Names are sorted alphabetically, not in file order.
* An unknown key gives no warning only when the chart's JSON schema allows it explicitly:
  it is listed under `properties`, matches `patternProperties`, or `additionalProperties` is
  `true` or a schema. A schema that just does not mention the key still gets a warning. The
  engine behaves the same.
* This is a preview: keys and wording may still change.

## From the Helm plugin

The Helm plugin brings its own copy of the terminal app, so with the plugin installed
(`./install-local.sh` from a clone) the same app opens with:

```bash
helm valuetrace tui                          # pick a chart and its files
helm valuetrace tui CHART -f values.yaml     # open straight on a chart
vt CHART -f values.yaml                      # the same, shorter
```

Every option of `valuetrace-tui` works after `helm valuetrace tui` and after `vt`. The plugin
install puts `vt` in `~/.local/bin` (or `$VALUETRACE_BIN_DIR`) and never replaces a `vt`
that is not its own. Installing this package with pip or pipx gives a `vt` command too. A chart folder that is
itself named `tui` is still reachable as `helm valuetrace ./tui`.

## Removal

`pip uninstall helm-valuetrace` removes both programs; `./uninstall-local.sh` removes the Helm
plugin and its `vt`. After `helm plugin uninstall valuetrace`, remove `~/.local/bin/vt` yourself.
Delete `~/.config/valuetrace-tui/` too if you used session memory.
