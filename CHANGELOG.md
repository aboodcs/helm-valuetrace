# Changelog

## 0.3.0 (2026-12-26)

The first stable release. One version now covers the package, the Helm plugin, the commands and
the terminal app.

### New: which commit changed a value
- **`vt history KEY -f prod.yaml`** (also `helm-valuetrace history` and `helm valuetrace history`)
  shows the Git commits that changed a final value: when, who, the old and the new value, and why.
  The values are resolved again at every commit, so it finds what `git blame` cannot: a commit that
  deleted a line, after which the chart's default took over. It follows merges into the branch a
  value came from, renamed files and moved charts, and lists changes that are not committed yet.
  Without a KEY it lists every change. `-o json` and `-o yaml` for scripts. See
  [the guide](docs/guide/history.md).
- **The History view of the terminal app** (`5`): walk through the commits and see what each one
  changed. `h` on a value, in any view, shows only its own commits.
- **`vt demo`** opens a small chart with a Git history and a question: who broke production? Any other
  command runs on it too (`vt demo --report`, `vt demo history replicaCount`). Try it without
  installing: `uvx --from helm-valuetrace vt demo`.

### Removed
- **`render-check`, `impact`, `diagnose`, `whynot`, `autopsy` and `--local-dependencies`.** They were
  experiments beside the three questions this tool answers, and 40 % of the engine's code. To compare
  rendered manifests use `helm template` or helm-diff. They stay available in 0.3.0rc8
  (`pip install helm-valuetrace==0.3.0rc8`).
- The documents and tools of the old pilot kit, the pictures of version 0.2, and the two video tours,
  which showed 0.3.0rc7.

### Changed
- In the terminal app Help is view `6` (or `?`). `:history NAME` opens the Git history of a value;
  which files set it is `:value NAME`.
- `vt --version` and `helm-valuetrace --version` print the same number.
- The wheel holds the two programs only, without examples and documents.

### For contributors
- CI takes about 5 minutes instead of 15 to 20: the oldest and the newest Python on every push, tests in
  parallel, and a new push cancels the run before it. Every Python from 3.10 to 3.14 with Helm 3 and 4
  still has to pass before anything is published.

## 0.3.0rc8 (2026-12-24; valuetrace-tui 0.2.0a5)

**Upgrade from 0.3.0rc7.** That version has two serious mistakes, both fixed here: its
unused-values check can use all memory (N1), and it hides real typos (N2).

### Fixed
- **The unused-values check could use all memory (N1).** It gave the chart numbers above 710
  million, so a template with `until (int .Values.replicas)` made Helm use gigabytes; opening
  `vt CHART` was enough. A number is now changed by at most 9 and the manifests are compared.
  Every Helm process of the check also has a limit: 400 MB of memory (Linux), 16 MB of output
  and 60 seconds; the whole check stops at 600 renders or 120 seconds. At a limit the value is
  "not tested", with the reason. Closing the app, Ctrl+C and `kill` leave no Helm behind.
- **Typos in a section that a template mentions were hidden (N2).** With
  `hasKey .Values.controller` in a template, `controller.replicaCountt` counted as known. It is
  now reported, with "did you mean", when it is a near miss of a key that the chart defines in
  the same place. `--strict-unknown` and `vt --report --fail-on warning` use the same rule.
  Short names count too when letters are swapped, moved or in the wrong case (`image.tga`,
  `image.Tag`), and so do names in list items (`env[0].nmae`), compared with the chart's own
  items or, when it has none, with the names Kubernetes uses.
- **`-f <(command)`, `-f /dev/stdin` and named pipes (N3)** were refused or "not found". They are
  read once, like in Helm, and shown as `<pipe 1>` or `<stdin>`. The private copy (only you can
  read it) is deleted on a normal exit, an error, Ctrl+C and `kill`. `--set-file KEY=<(command)`,
  `KEY=-` and `KEY=/dev/stdin` work too, and `/dev/null` is an empty file. An export needs
  files that stay: it refuses a pipe and says how to save it first.
- **Common secrets that were still shown (N4):** `SESSION_KEY`, `masterKey`, `licenseKey`, `JWT`,
  `GITHUB_PAT`, `api-key`; `{key: DB_PASSWORD, value: ...}`; `--password=x`, `--password x` and
  the same as two list items; `password: x` and `token=x` inside a longer text, URL or JSON;
  `https://TOKEN@host/`, `AccountKey=`, Slack webhooks and tokens with a known prefix. The
  Sources view also masks a secret in a comment. Also passwords that no name announces:
  `mysql -pX`, `curl -u me:X`, `docker login -p X`, `sshpass -p X` and others, also as list items
  or in `args` next to `command`; `ENV PASSWORD X`; `Bearer X`; `jwt.key`; registry login files and
  other texts with a secret in base64.
- **One refused value ended the test of all others (N5).** Empty maps and lists are tested apart
  from numbers, and a refused group is split until the refused values are found. Empty texts
  (`""`) get a marker too, in a last step. In the alertmanager chart 4 of 165 values are
  untested (94 before), in jenkins 12 of 300 (152 before). Values that need two switches, or that Helm reads as a hook, are no longer wrongly
  NOT SEEN.
- **`--fail-on-unused` failed on every chart with a subchart.** Helm copies `global` into each
  subchart, and the copies counted as unused. A global is now reported once, where it was set,
  and the empty one that Helm adds does not count. A global that nothing uses is still NOT SEEN.
- **Harmless settings were hidden (N6):** `authentication.type`, `authentication.issuer`,
  `oauth2.port`, `authMethod`, `maxTokens`, `tokenExpiry`, `tlsKeyName`, `pwdPolicy`.
- **A crash when a screen closed just as its background work ended (N7)** (`NoMatches:
  '#val-history'`). The result is dropped now, in all four places that wait for one.
  A result that comes while you are in the History list no longer moves the cursor, which
  made Enter open another file.

### Changed behaviour
- **`--strict-unknown` and `--fail-on warning` can fail where they passed before**, on a key that
  is a near miss of a key of the chart (N2). Fix the name, or allow the key in
  `values.schema.json`.
- **More is hidden, and a few settings are shown** (N4, N6). A whole text is hidden when a part of
  it is a secret. `--redact-path` and `--redact-pattern` still win over every rule.
- **A silent named pipe ends after two minutes without data** with a message (N3). A device such as
  `/dev/zero` stays refused, now by name.
- **`--set-file KEY=-` reads standard input**, like Helm. Before, it read a file named `-`; write
  `KEY=./-` for that.
- **Up to 200 switches are flipped one by one** (60 before), so more values get a verdict.
- **The two tour videos are no longer in the repository (N8);** they are attached to the release.
  Links to `docs/media/*.mp4` on the PyPI pages of versions before 0.3.0rc7 no longer work.

### Known limits
- **A new name in a map that takes any name is not a typo.** `ports.webx` next to `ports.web` in the
  traefik chart is a valid new port: its schema allows every name there, and Helm renders it.
- **Typos in a list are found only by likeness.** An item that also has the right name, or a name
  that a template or the schema mentions anywhere, is not reported.
- **Some values stay "not tested":** in traefik 79 of its values (202 before), mostly empty texts
  that the limit of 600 renders leaves out or that the chart refuses; in ingress-nginx 8 (49
  before). An empty text that does not show up is "not tested", never NOT SEEN.
- **Empty texts are tried together,** so "used" can mean "used when other empty texts are set too".
- **Secrets are found by rule.** An unknown program's `-p X`, or a plain secret under a harmless name,
  is still shown: use `--redact-path` or `--redact-pattern`.
- `render-check` and `whynot` still do not take `--set-file`.

## 0.3.0rc7 (2026-12-23; valuetrace-tui 0.2.0a4)

**Do not use this version:** see N1 and N2 above.

### Fixed
- **`vt --where` on a key removed by null (C8).** It said "No value named" and exited 1. It now
  says where the value was set and which null removed it, like `--explain`, and exits 0.
- **Real resource names in the Unused view (C7).** A resource named from a value showed the
  probe marker (`Deployment/VTZ00`, `ConfigMap/{value}`); it now shows the name Helm renders with
  your values. Compared or shortened values were already "not sure", never NOT SEEN (A4).
- **`--helm-major-version` is optional for `impact`, `diagnose`, `whynot` and `autopsy` (C6).**
  They read it from the Helm program that renders, like the main command does.
- **Full key names in the table (C3).** The table cut key names at 46 characters; it never cuts
  them now. New `--wide` shows values and sources in full too.
- **Documented: an empty list-item value at the end of `--set` (C1).** Helm drops
  `--set 'c[1].x='`; ValueTrace keeps it, on purpose. See "CLI Overrides" in
  docs/engine-cli.md.
- **Speed with many values (B16).** The secret-name rules are cached per key name and their
  globs compiled once. 15,000 values: `vt --report` 3.56 s -> 1.64 s, `helm-valuetrace` 3.40 s
  -> 1.39 s. Results are unchanged.
- **Render context for `vt` (B15).** `vt` takes `--release-name`, `-n/--namespace`,
  `--kube-version` and `--api-versions` for `--usage`, `--where` and the Unused view, so values
  behind `.Release.Namespace` or `.Capabilities` checks can be found.
- **Status texts (B14).** `render-check` no longer tells you to run `render-check` (nor `impact` to
  run `impact`, `diagnose` to run `diagnose`); it points at its own sample lines instead. The
  manifest and resource codes (`UNSUPPORTED_RESOURCE_SCOPE`, `DUPLICATE_RESOURCE_IDENTITY`, ...)
  each say what is wrong; before, they all showed the "over 100,000 entries" text.
- **`vt chart.tgz` (B13).** The terminal app refused chart archives, which the engine reads. It now
  unpacks them with the engine's bounded loader and keeps the folder until it exits; no session
  is saved for an archive.
- **YAML traps in lists and chart defaults (B11).** `- NO`, `[NO, yes]` and `enabled: no` inside a
  list item were not reported, nor were traps in the chart's own `values.yaml`. They are now; in
  chart defaults they are notes, not warnings, so `--fail-on warning` does not start failing on
  a chart you do not own.

- **`-n` through the Helm plugin (A6).** `helm valuetrace render-check CHART -n foo` (and
  `impact`, `diagnose`, `whynot`, `autopsy`) rendered in `default`, because Helm keeps
  `-n/--namespace` and passes only `HELM_NAMESPACE`. As a plugin, that is now the default
  namespace; an explicit `--namespace` still wins.
- **Closed pipes (B1).** `helm-valuetrace CHART | head -1` printed
  `LOCAL_DEPENDENCY_LAYOUT_UNSUPPORTED` (status 3), `diff` printed "Internal error" (status 4)
  and `vt` a traceback. Every command now stops quietly with status 141. The chart-input
  error handling covers only reading the inputs.
- **Large integers (B4).** `id: 12345678901234567890` stopped everything with no file, line or
  key. The value is now what Helm 3 and 4 give: above 2^53 the nearest float, and a hex, octal
  or binary number beyond 64 bits stays text. A warning names the file, line and key (never the
  value); the terminal app lists it under Problems.
- **Keys removed by `null` (B5).** `db: null` deleted a whole section and nothing said so.
  The table has a "REMOVED BY NULL" section with the file and line, JSON and YAML have a new
  `removed_by_null` list (existing fields unchanged), and `vt --report` lists them. Nulls in
  the chart's own `values.yaml` are not listed.
- **`diff` names a missing values file (B8).** `--before-values nope.yaml` said only
  "configuration input is invalid (details omitted)". It now says
  `BEFORE: values file not found: nope.yaml (--before-values)`, or that the path is a folder.
  File contents are still never printed.
- **Columns for `-f` files (B17).** `column` was always `null` for values files in JSON and
  YAML; it now gives the column, as it did for the chart's `values.yaml`.
- **ASCII-only terminals (C2).** With `PYTHONIOENCODING=ascii` or a C locale, a value such as
  `café` crashed both programs. Characters the terminal cannot show are now escaped (`caf\xe9`).
- **`--explain` repeated a location (C5).** A flow map on one line (`image: {tag: "1", repository: x}`)
  printed `values.yaml:1` twice under "Final winner". Each location is printed once; JSON still
  lists both values, told apart by column.
- **`-f` given a folder (C9).** It said "Unsafe or changing local input". Both programs now say
  `PATH is a folder; -f needs a values file`.

### Changed behaviour
- **No `py.typed` in the package (D8).** It told type checkers that the annotations are
  complete, but mypy reports about 130 errors in the engine. It comes back when mypy passes and
  runs in CI.
- **One package for both programs (D6).** `pip install helm-valuetrace` now installs the
  terminal app (`vt`, `valuetrace-tui`) with the command line, so there is no separate
  `valuetrace-tui` package. It also brings in Textual. In an environment with the old
  `valuetrace-tui` package from a clone, run `pip uninstall valuetrace-tui` first.
- **Video tours on the release page (D7).** The README links to the two videos attached to the
  GitHub release. The command-line tour was recorded again with this version.
- **Shorter `diff` text (C4).** Two lines a key (what changed, and where it came from on each
  side) instead of five with internal flags. `--verbose` prints the old full record. JSON and
  YAML are unchanged.
- **`diff` compares values by default (B7).** Two files with different names and equal values
  reported every key as changed, and `--fail-on-changes` failed. A key whose value is the same
  is now no change; `--include-source-changes` brings back source-only changes, which then count
  for `--fail-on-changes`. JSON and YAML gain `metadata.include_source_changes`.
- **Keys the templates use are not unknown (B6).** `--strict-unknown` failed on many public
  charts' own CI values, because a key used in templates was missing from `values.yaml`. A key a
  template names directly, or one inside a section a template names, now counts as known, in
  both programs. `.Values` used as a whole does not count.
- **Pilot documents no longer installed (D5).** The wheel installed `docs/pilot/*` and
  `docs/pilot-compatibility.md` under `share/helm-valuetrace/docs`; they describe a pilot kit
  that was never released. They stay in the repository.
- **Links inside a chart (B12).** Every symlink in a chart was refused, though Helm follows them.
  A link whose final target is a file or folder inside the same chart is now followed by the
  trace, `render-check` and the other render commands, and the terminal app. Links that leave
  the chart (also through a second link), loops, links to special files and folder links to a
  folder that contains them are still refused; the message names the link and the reason
  (`Link not followed: templates/x.yaml points outside the chart folder`). A pipe, socket or
  device in the chart is named too (`File not read: shared/pipe is a special file ...`), where
  it only said `UNSUPPORTED_INPUT_FILE: unsafe local chart input`. Each folder is read in name
  order, so the first refused entry, and its message, is the same on every file system (it
  used to depend on the order the file system lists a folder in). A folder with more entries
  than the whole file budget (4096 by default) is refused with `INPUT_FILE_LIMIT` before it is
  sorted; before, such a folder passed only if enough of its entries were links that
  `.helmignore` skips.
- **`-f a.yaml,b.yaml` and `-f -` (B3).** Both work as in Helm, in the main command, `diff` and
  the terminal app: commas separate files (quotes keep a comma in a name, as Helm's CSV
  reading does), and `-` reads standard input, shown as `<stdin>`. A second `-` is refused,
  because it would be empty. A file named with a comma must now be quoted, as in Helm.
  A URL after `-f` (which Helm downloads) is refused with "reads local files only".
- **`--set-json '{...}'` under Helm 4 (B2).** A whole JSON object was always refused. With Helm 4
  (detected, or `--helm-major-version 4`) it is now merged as Helm 4 merges it, in the main
  command, `diff` and the terminal app; tests compare thirteen cases with real Helm 4. Helm 3
  refuses this form, and so does ValueTrace under Helm 3 rules, with a message that says so.

- **Unknown keys and the schema (A3).** A key that is not in the chart's `values.yaml` is now
  reported as unknown unless `values.schema.json` allows it explicitly: listed under
  `properties`, matching `patternProperties`, or under `additionalProperties` that is `true` or
  a schema. Before, a schema that did not mention a key (no `additionalProperties`) silenced the
  warning, so typos such as `image.tga` passed `--strict-unknown`. Local `$ref` (`#/...`, with
  loop protection) and `allOf`/`anyOf`/`oneOf` are followed; a remote `$ref` is never fetched.
  **CI that passed before can now fail with `--strict-unknown`** when values use keys the schema
  does not list; add them to the schema or fix the typo.
- **`--usage` (A4, A5).** A switch inside a switch that is off is flipped again with its parent
  switches on, so `ing.tls.enabled` is `conditional` instead of NOT SEEN. A value that was not
  seen but is written as `.Values.path` in a template is "not sure", which `--fail-on-unused`
  does not count. Empty maps and lists are probed. Every value gets exactly one verdict; the
  summary gives the total, and "not tested" values are listed with the reason. The note about
  numbers (and empty maps) the chart refused is always printed. View 2 shows how many values
  were not tested.
- **Options that were ignored are refused (B9).** `vt` stops with exit status 1 and a message on
  `--usage --fail-on`, `--report --fail-on-unused`, `--fail-on` or `--fail-on-unused` alone, and
  on any two of `--report`, `--usage` and `--where`. Before, one option was silently ignored, so
  a CI step could pass without checking what it asked for.

### Security

- Redaction finds more secrets (A1): the names `passphrase`, `pwd`, `pass` (as the last word:
  `dbPass`), `dsn`, `connectionString`, and `key` inside a TLS or certificate section
  (`tls.key`); and, under any name, a URL with `user:password@`, a PEM private key, and
  `Password=`/`Pwd=` in a connection string. The terminal app checks the real value too, and
  its file view masks these from the text. `passive`, `bypass`, `compass`, `keyName` and
  `cache.key` stay visible.
- Env-style entries (A2): in `{name: DB_PASSWORD, value: ...}` the `value` is hidden because
  of the `name`, in every output, in `--explain 'env[0].value'`, with `--set 'env[0].value=...'`
  and in `diff`. `{name: LOG_LEVEL, value: info}` and `valueFrom` stay visible.
- Booleans are never hidden (B10), and neither are names that only refer to a Secret:
  `existingSecret`, `secretName`, `existingSecretName`, `secretKeyRef`. An explicit
  `--redact-path` or `--redact-pattern` still hides them. A whole mapping under a secret name
  stays hidden, keys included.
- `docs/THREAT-MODEL.md` describes the new redaction rules and their gaps, and the current
  `bandit` result (E3).

## 0.3.0rc6.dev18 (2026-12-22)

- The terminal app (`valuetrace-tui`, `vt`, `helm valuetrace tui`) accepts
  `--helm-major-version`, the same option name as `helm-valuetrace` and the README;
  `--helm-major` still works.
- When the engine is missing, the terminal app says `pip install helm-valuetrace`; the steps
  for a checkout stay for development.
- README: troubleshooting rows reproduced with the tool's exact messages (`vt`, the engine,
  Helm 4 `--verify=false`, old Python and more), "Check the install" for each install
  option, and exactly when Helm is needed.
- Docs agree with the programs: keys (`Ctrl+Q` on the first screen), supported systems,
  exit codes, the releases so far (`docs/versioning.md`), and this changelog now files
  published changes under dev15, dev16 and dev17. `docs/pilot/` says it is a record.
- `tests/test_docs_consistency.py` fails when versions differ between files, a link in the
  docs is broken, or the docs show an option that a command does not accept.
- `vt`: a short command for the terminal app. The Helm plugin install puts it in
  `~/.local/bin` (or `$VALUETRACE_BIN_DIR`); it runs `helm valuetrace tui` with every argument,
  from any folder. It never replaces a `vt` that is not its own; `./uninstall-local.sh` removes
  it, and after `helm plugin uninstall` (Helm runs no hook it could use) a leftover `vt` says
  how to remove it. pip and pipx installs of the terminal app get `vt` too.
  VirusTotal's command-line tool is also called `vt`: when any `vt` that is not ours is on PATH,
  the plugin does not create one and says so; the install still succeeds. When the folder is not
  on PATH, the install prints the line that adds it.
- README: a "Which command do I need?" table replaces the comparison with other tools.
- README: `pip install helm-valuetrace` is now install option 1, with a note that it installs
  only the `helm-valuetrace` command; the terminal app and `vt` come with the Helm plugin.
- CI: the plugin-from-GitHub job installs the commit being tested (`--version <commit>`), not
  the default branch, and checks `vt` after install and after uninstall.

## 0.3.0rc6.dev17 (2026-12-22)

GitHub pre-release `v0.3.0rc6.dev17`; on PyPI.

- `pip install helm-valuetrace` no longer installs the Helm plugin's own files. Its `valuetrace`
  launcher failed with `No module named 'helm_valuetrace'` outside an activated environment, and
  `plugin.yaml`, `requirements.txt` and `scripts/` were left in the environment. Use the
  `helm-valuetrace` command. The Helm plugin and the source archive are unchanged.

## 0.3.0rc6.dev16 (2026-12-22)

GitHub pre-release `v0.3.0rc6.dev16`; the first version on PyPI. No changelog entry was written
for it. Its commits added the Publish to PyPI workflow, Artifact Hub metadata, absolute image
links in the README, and CI on every push to `main`.

## 0.3.0rc6.dev15 (2026-12-22)

GitHub pre-release `v0.3.0rc6.dev15` (commit `9499125`); not uploaded to PyPI. The three sections
after this one are also part of it.

- `helm valuetrace tui [CHART] [-f FILE]...` opens the terminal app from the Helm plugin. The
  plugin installs its own copy of the terminal app and its dependency (`requirements-tui.txt`).
  A chart folder named `tui` is still reachable as `./tui`.
- Removed `tui/integration/` (the old optional `--ui` patch for engine 0.2.0, replaced by
  `helm valuetrace tui`), the terminal-app architecture diagram and the Arabic quick start.
- `helm valuetrace tui` also works when the plugin is installed with
  `helm plugin install <git URL>`, which keeps the repository layout (`tui/src/`). Helm 4
  needs `--verify=false` for a Git source (it has no signature); Helm 3 has no such flag.
- `helm valuetrace --help` lists `tui`. When the plugin's Python lacks the terminal app's
  packages (for example, no `.venv`), `helm valuetrace tui` says how to reinstall instead of
  showing a Python traceback.
- `tests/test_safety_gates.py` checks again that CI runs every supported Python and Helm, and
  installs `hypothesis` and the terminal app before the tests, so none skip silently.
- Removed the GitHub pull-request integration, which was switched off: the GitHub App, the
  Action (`action.yml`, `github_action/`), the PR report and publisher, the GitHub API
  clients, and the base/head snapshot analysis that only they used (`github_pr`,
  `pr_reporting`, `snapshot_analysis`, `git_analysis`, `_analysis_budget`), with their tests,
  simulators and the optional `github-security` dependency (`cryptography`). ValueTrace is a
  local Helm analysis tool; the CLI, the terminal app and the Helm plugin are unchanged.
  `tests/test_safety_gates.py` now asserts that none of it ships.
- CI installs the terminal app in the engine job, so `tests/test_plugin_tui.py` runs there
  (it refuses to skip under GitHub Actions), and checks `helm valuetrace tui` after the
  plugin install.

## 0.3.0rc6.dev15: merged lines

Two development lines were merged: the V3 engine (0.3.0rc6.dev15,
the base) and an earlier feature line, with the terminal app added on top. Every merge and fix
is its own commit.

### Merge decisions

- Engine base = the V3 engine. Its README moved to `docs/engine-cli.md`.
- From the feature line: `--path`, `--helm-major-version` and `diff` (subcommand; a chart folder named
  `diff` must be given as `./diff`). `docs/commands.md` and `docs/impact.md` describe it.
- `models.path_text` stays the V3 engine's (trace, explain, TUI). The feature line's escaping renderer is
  `models.canonical_path_text`, used by `diff` only.
- Also merged from the feature line: `template_diagnostics` (`--template-analysis`), grouped unknown-key
  warnings, causality bookkeeping (`assignment_causality`, superseded links; the
  "superseded" status text is not shown because it changes a V3 engine secret-canary test),
  versionless JSON Schema URI, the compatibility-matrix and static-analysis tests.
- Not merged from the feature line: normal-mode ignoring of packaged `charts/*.tgz` (they are now read, see
  below), the global `path_text` escaping and the tests that need it, its installer and
  `bin/valuetrace` (they need a package build/index; the V3 engine's installer tests fail).
- Safety gates (asserted in `tests/test_safety_gates.py`): no GitHub pull-request
  integration ships (see 0.3.0rc6.dev15 above), no network listener is shipped.

### Fixed during the merge

- Helm 3 reads only the first document of a multi-document values file (0.2.0, the feature line and the V3 engine).
- A missing `-f` file exits 1 with "Values file not found" (the V3 engine exited 3).
- Values-file errors named the private input snapshot instead of the user's file (V3 engine).
- Unknown keys below literal dotted keys were checked against the wrong schema path (V3 engine, TUI).
- Versionless JSON Schema URI was rejected (V3 engine).

### Helm parity and error messages

- Dependencies are resolved in Helm's own order, so values and their reported sources match
  Helm 3.21.4 and 4.3.0. New: packaged `.tgz` dependencies, tags, `import-values`, several or
  nested conditions, repeated aliases, `requirements.yaml`, number and Boolean YAML keys, and
  `https://` JSON Schema dialects. These were refused before.
- The TUI follows Helm 3's rule of reading only the first document of a values file.
- Without any Helm, all rules are those of Helm 3. Before, null defaults followed Helm 3 while
  files with several YAML documents followed Helm 4: a result no real Helm gives.
- Command-line and YAML errors say what to fix and suggest the closest option, command or key.
  They never repeat what was typed, because it can contain a password.
- `diff` always includes subcharts, like the main command. `--experimental-subcharts` is still
  accepted there and changes nothing. A chart with undownloaded dependencies now exits 3.
- Without `HELM_BIN`, the command line follows the version of the `helm` on `PATH` (before: always
  Helm 3). `--helm-major-version` still wins.

### Known limitations (fail closed)

- Null, list and mapping YAML keys are refused with a line number.
- Integers beyond 2^53 are refused.

### Verified on 2026-12-11 (Linux)

Commit 6003efd; Helm 4.3.0 and 3.21.4; temporary Helm data/config/cache homes.

These counts are of an internal tree. The public release does not contain 1338 of those
engine tests: 24 test files (1244 tests) and 94 tests in shared files belonged to private
pilot and GitHub App work that was never published. 411 tests were added later, and the PR
integration tests were removed afterwards (see 0.3.0rc6.dev15 above).

| Suite | Python 3.12.3 | Python 3.14.3 |
|---|---|---|
| Engine, Helm 4.3.0 | 4761 passed, 0 skipped | 4761 passed, 0 skipped |
| Engine, Helm 3.21.4 | 4761 passed, 0 skipped | 4761 passed, 0 skipped |
| TUI, Helm 4.3.0 | 247 passed | 247 passed |
| TUI, Helm 3.21.4 | 247 passed | 247 passed |

- Engine suite with networking disabled (`unshare -rn`): 4749 passed; 6 skipped (5 need PyPI,
  1 needs a non-root user).
- Every offline `scripts/simulate_*` and `scripts/benchmark_*` (19 runs) exits 0 without network.
- TUI sweep (`--report`, `--usage`) over 27 charts, both Helm versions: 0 tracebacks; 2 charts
  exit 1 because `helm template` itself cannot render them.
- Coverage: engine 94 %, TUI 94 %. The engine modules under 70 % run inside the sandbox or in
  `python -I` child processes, where coverage cannot measure them.
- `ruff` 0.16.8 (the CI version): clean. mypy: TUI clean; engine 153 errors, all present in
  the feature line or the V3 engine before the merge.

## 0.3.0rc6.dev15: engine + TUI in one repository (earlier staging step)

No engine behaviour changed in this step. The engine was still `helm-valuetrace` 0.2.0, commit `b498485`.

### Repository

- Added the terminal UI `valuetrace-tui` 0.2.0a3 (preview) as a sub-project in `tui/`, copied
  from `valuetrace-tui-v6.zip` without caches, build output or zips.
- Removed the TUI's `requirements-engine.txt` (a git-commit pin of this same engine). Development
  now installs both packages editable from this repository (`pip install -e .`, then
  `pip install -e "tui[dev]"`); users install the engine first, then `./tui`.
- Updated the TUI's missing-engine message, its test, `tui/scripts/install.sh`,
  `tui/scripts/run-tests.sh` and the TUI docs to the new layout. Kept the optional, unapplied
  `tui/integration/0001-add-ui-flag.patch` (`git apply --check` against `b498485`: applies cleanly).
- New root `README.md` covering both packages. The previous engine README moved unchanged to
  `docs/engine-cli.md` (only relative links were adjusted for the new folder).
- Removed untracked local leftovers: a stale copied `.venv/` and the vendored `.devdeps/`.

### Verified on 2026-12-11 (Linux, Python 3.12.3, fresh virtualenv)

- Engine tests: 641 passed with Helm 4.3.0 and 641 passed with Helm 3.21.4 (packaging tests
  need `build`, `setuptools` and `wheel` in the environment).
- TUI tests: 242 passed, 0 skipped, 0 failed with Helm 4.3.0 and with Helm 3.21.4 (about 4.5
  minutes per run, serial, including 4 pseudo-terminal tests).
- `ruff check` and `ruff format --check`: clean for the engine and the TUI.
- `mypy tui/src`: clean only when the `types-PyYAML` stubs are installed; without them mypy
  reports 3 missing-stub errors for `yaml`.
- Smoke tests: `valuetrace-tui --version` prints `0.2.0a3`; from a non-chart folder the chart
  picker shows "Try the built-in demo chart"; on the built-in demo with `prod.yaml`, `--report`
  lists 3 problems (type change on `country`, unknown key `imaage.pullPolicy`, "NO is read as
  false") and `--usage` reports `country`, `imaage.pullPolicy` and `legacyFlag` as NOT SEEN;
  `--fail-on warning` and `--fail-on-unused` exit with status 2 on that input.
- Read-only sweep with Helm 4.3.0 over 39 chart folders (all charts in this repository plus a
  private workspace's chart fixtures): 0 tracebacks; `--report` exited 0 on all 39; `--usage`
  exited 0 on 36 and 1 on 3 (`tests/fixtures/templates`, twice, and `static-analysis-corpus`),
  which plain `helm template` also fails to render with Helm 4.3.0 and 3.21.4.
- Not verified: Python 3.10/3.11/3.13, macOS, `helm plugin install`, and the tests of the
  optional `tui/integration` patch.

## 0.3.0rc6.dev15: engine work before the release (unapproved Task15B correctness candidate)

- Resolve VT15-001 at shared chart capture: apply bounded Helm directory ignore
  selection before both values/provenance resolution and rendering. Explicit
  values files stay separate; raw archive Trace retains archive loading semantics.
- Preserve genuine single-change VERIFIED evidence while correctly accounting
  for multiple changes when root or child defaults are ignored. Ignore dot/underscore
  dependency value scopes as Helm does while retaining parent-visible .prov bytes.
- Add real-Helm directory/archive, provenance, confidence and no-read regressions.
  No confidence gate, values coalescer, experiment algorithm or frozen artifact changes.

## 0.3.0rc5.dev14 (unapproved local dependency candidate)

- Add explicit validated one-level unpacked dependency mode for Trace, reference
  comparison, Impact and Diagnose using the existing provenance resolver and
  secure snapshots. Include exact local versions, aliases, flat scalar globals
  and simple Boolean conditions; exclude unverified dependency semantics.
- Charge logical aliases against the shared values budget before resolution.
  Keep WhyNot and Autopsy root-only with explicit dependency refusal reasons.
- Add versioned opt-in scope explanations and independent Helm differential tests.
  Frozen release artifacts are unchanged; this candidate requires release review.

## 0.3.0rc5.dev13 (unapproved hardening candidate)

- Preserve exact signed 64-bit rendered manifest integers independently of the
  Helm values float64 policy, including valid CRD schema bounds. Text and typed
  adapter observations share numeric bounds; identity checks remain unchanged.
- Add explicit private Autopsy reduction export with retained/removal overlays,
  proof references and local replay arguments. Default JSON remains unchanged;
  the algorithm and evidence thresholds are unchanged.
- Share the existing exclusive private-file publication controls with WhyNot.
  Frozen rc3/rc4 artifacts are not modified; this candidate requires release review.

All notable changes to Helm ValueTrace are documented in this file.

## 0.3.0rc3 (private validation candidate)

- Validate external API-version headers and custom group syntax at the shared
  resource boundary, preserving valid custom versions and rendered CRD scopes.
- Reject contradictory adapter success, fatal diagnostics and failed completion
  metadata before constructing trusted evidence; retain informational warnings.
- Preserve rc1/rc2 artifacts. Public release remains subject to the final
  independent gate and outstanding release-risk assessment.

## 0.3.0rc2 (unpublished remediation candidate)

- Reject unsafe implicit chart inputs through bounded descriptor-relative reads.
- Merge values documents recursively using the existing resolver and retain
  winning source locations; validate supported semantics against real Helm.
- Validate adapter resource documents, identities and rendering controls before
  accepting captured evidence.
- Publish complete private witness files without replacement and clean incomplete
  exports on handled errors and interrupts.
- Preserve frozen rc1 artifacts as pre-remediation evidence. Independent re-audit
  and a separate release gate are still required.

## 0.3.0rc1 (unpublished external pilot candidate)

- Freeze the existing V3 rendering, Impact, Diagnose, WhyNot and Autopsy engines
  alongside values provenance, reference comparison and validation.
- Ship a transferable offline pilot kit with runtime wheels, synthetic examples,
  beginner instructions, feedback template and independent first-run verifier.
- Python version: `0.3.0rc1`; equivalent Helm SemVer: `0.3.0-rc.1`.
  V3 names the internal generation; it does not mean package version 3.0.0.
- No tag, remote release or publication is created. See `docs/versioning.md`.

## v0.2.0

### Independent audit corrections (local candidate)

- Report all contributing container sources; attribute list padding and restored global values correctly, and index provenance lookup to avoid repeated whole-history scans.
- Correct nested null coalescing and indexed scalar/container transitions against Helm 3.21.4 and 4.3.0.
- Bound YAML composition, alias expansion and file reads; correct tested scalar resolution, alias/list source locations and CLI literal/JSON/overflow/escape semantics.
- Preserve literal dotted and bracketed sensitive names in redaction; use typed exact paths, escape terminal controls and add unambiguous paths to structured reports.
- Handle interleaved explanation arguments, absent paths and empty explanation options explicitly; retain policy exits across reporting modes.
- Isolate schema evaluation with resource limits; reject malformed/unknown-dialect schemas, validate local child schemas and require a schema for strict schema mode.
- Reject unsupported dependency metadata and ambiguous/multiple-root archives instead of silently returning partial or incorrect results.
- Remove implicit working-directory imports from plugin launch and installation; improve archive cleanup, streaming limits, signal rollback and uninstall error propagation.
- Verify installed wheel/sdist imports outside the checkout, ship the declared typing marker, declare referencing directly, and update vulnerable build-tool baselines.
- Add reproducible adversarial regressions, bounded deterministic generated cases and local audit evidence.

### Release-candidate corrections

- Track surviving sources independently from history, fixing attribution after parent replacement and chart-default restoration.
- Recursively redact mappings, arrays, sensitive ancestors and historical containers; add repeatable `--redact-path`.
- Remove instance values from schema errors and YAML snippets from parse errors.
- Add `--explain KEY`; use effective container values and preserve validation/source-policy exits in explain mode.
- Correct typed/empty brace lists, string brace lists, JSON comma parsing, empty JSON values and whitespace preservation; reject incompatible container writes and indexes beyond Helm's limit.
- Use schema validation instead of default-key guesses when a schema exists; reject remote schema resolution. Require jsonschema >=4.18 for the offline registry API.
- Stage local upgrades with rollback; fail dependency installation explicitly and preserve legacy plugins.
- Add a reproducible layered chart, security/provenance/installer regressions and a Python 3.10–3.12 × Helm 3/4 CI matrix with commit-pinned actions.

### New Features

- **`--set-string KEY=VALUE`** — Set a value as a string without type coercion
- **`--set-file KEY=PATH`** — Set a value to the contents of a file
- **`--set-json KEY=JSON`** — Set a value to a JSON-parsed object, array, or scalar
- **`--set-literal KEY=VALUE`** — Set a literal string value (backslashes/commas not special)
- **`.tgz` / `.tar.gz` chart support** — Pass a local Helm archive instead of a directory; secure extraction with path-traversal, symlink, and size protection
- **`explain KEY` subcommand** — Show full provenance history for a single key
- **Secret redaction (ON by default)** — Sensitive key values (passwords, tokens, keys, etc.) are automatically redacted in all output; disable with `--no-redact`; extend with `--redact-pattern GLOB`
- **JSON Schema validation** — Validates `values.schema.json` when present; `--strict-schema` exits 2 on failure; schema errors appear in structured output
- **`--template-analysis`** — Static scan of chart templates for `.Values.*` references; reports unused values (informational only)
- **`--experimental-subcharts`** — Experimental subchart/dependency support; processes `charts/` directory and propagates `.global` values per Helm semantics; prints warning and known limitations
- **Exit code scheme (0-4)** — Standardized exit codes: `0` (success), `1` (usage/input error), `2` (validation/policy failure), `3` (chart/dependency error such as missing Chart.yaml or corrupted archive), `4` (internal error)

### Breaking Changes

- Existing options are retained. Corrected semantics may change reports: `{}` via `--set` means `[""]` as in Helm; schema-aware unknown detection, recursive redaction, accurate restored sources and explain policy exits supersede earlier behavior.

### Security

- Redaction is **ON by default**. Detected sensitive values are masked; heuristic detection cannot identify every secret. Review reports before sharing.
- `.tgz` extraction rejects absolute paths, path traversal (`../`), symlinks, and archives exceeding 50 MiB.
- No network access — OCI registries and remote charts are unsupported.

### Known Limitations

- `--experimental-subcharts` does not run `helm dependency update`; pre-fetched charts must be present in `charts/`
- `--template-analysis` detects only static `.Values.*` references; dynamic patterns are not detected
- Schema array constraints are validated; external schema references and `format` assertions are unsupported.
- OCI chart references (`oci://`) are not supported

## v0.1.0

- Trace final Helm values to their source file and line number
- Preserve assignment history across chart defaults, values files, and `--set`
- Detect unknown keys and suggest likely corrections
- Compare values files against a non-merged reference structure
- Report additional and missing reference keys
- Support table, JSON, and YAML output
- Provide strict exit codes for CI/CD validation
- Support permanent local installation with Helm 3 and Helm 4
- Match Helm's scalar typing for supported `--set` values
- Coalesce chart defaults after merging user values, including map type changes
- Match Helm 3/4 null handling based on the invoking Helm major version
- Treat known mapping parents as valid override paths in strict validation
- Keep usage errors on exit code `1` and strict validation failures on exit code `2`
- Differentially test final values against Helm 3.21.4 and Helm 4.2.4
- Block forbidden values files with repeatable `--deny-source` filename or glob policies
- Ship as a focused tool-only repository with self-contained temporary test fixtures
- Provide grouped CLI help with examples, precedence rules, and exit-code documentation
