# Threat model

What could go wrong when you run Helm ValueTrace, and what stops it. Every "checked" line
was run against version 0.3.0rc6.dev18 with the fixes listed under "Unreleased" in
CHANGELOG.md / valuetrace-tui 0.2.0a3, with Helm 3.21.4 and 4.3.0.

## What we protect

1. **Secrets in values files** (passwords, tokens): they must not end up in output that you
   paste into a ticket or a pull request.
2. **Your machine and files**: analysing a chart must not change files, read files outside
   the chart, or run commands.

## Inputs we do not trust

Charts (folders and `.tgz`), values files, `--set` options, and the output of
`helm template`. The `helm` program itself is trusted: `HELM_BIN` or the `helm` on `PATH`
is run as it is.

## Threats and what stops them

| Threat | What stops it | Checked |
| --- | --- | --- |
| Values file with deep nesting or an alias bomb | Limit of 64 levels and 100,000 entries (aliases counted); a clear error | yes: both tools, exit 1, no traceback |
| Chart that renders very deep YAML (Helm accepts it) | The engine stops with INCONCLUSIVE; the terminal app reads it as text | yes: fixed in this version (f38c63d) |
| Archive with `../` paths, links, special files, too many or too large entries | Every entry checked before extraction; size and count limits | yes: unit and property tests |
| Chart folder with a symlink out of the chart (also through a second link inside it), a link loop, a link to a special file or to a folder that contains it | Refused, naming the link and the reason. A link whose final target is a file or folder inside the same chart is followed, as Helm follows it: the target is opened from the chart's own folder descriptor, one part at a time without following links, so a link replaced meanwhile fails instead of leaving the chart | yes: `tests/test_chart_links.py`, both tools |
| Very long lines or many keys | Handled; 200,000 keys and a 5 MB line read fine | yes |
| Regular expressions with slow cases on hostile text | No nested repeats except the version pattern, which is linear | yes: 100,000 characters in under 10 ms |
| Secret shown in output | Shown as `<redacted>` in tables, JSON, YAML, `--explain`, `diff`, the report, `--usage`, `--where`, the app's views and its file view: values under secret-like names (`password`, `token`, `passphrase`, `pwd`, `dsn`, `connectionString`, `tls.key`...), the `value` of an env entry whose `name` looks secret (`DB_PASSWORD`), and values that are secrets by themselves (a URL with `user:password@`, a PEM private key, `Password=` in a connection string). Booleans and `existingSecret`-style names stay visible | yes: names, env entries and values in every output, nested, in lists, with `--set`; made-up secrets never reach stdout or stderr; errors give line and column only |
| Escape codes in values changing your terminal | Control characters are shown escaped | yes |
| Running a program by mistake | Every call is an argument list (never a shell) with a timeout; `yaml.safe_load` only | yes: code review and bandit |
| Templates doing network lookups | Not stopped: `helm template` may run `getHostByName` (DNS) | **open**: use the render commands only on trusted charts |
| Posting to GitHub or another service | There is no GitHub integration and no network client: ValueTrace only reads local files and runs local Helm | yes: `tests/test_safety_gates.py` |

## Known gaps

- **Redaction is by rule, not by meaning.** A plain secret under a harmless name (`db.pw`,
  a misspelled `passwrd`), or one encoded so that it no longer looks like a URL or a key
  (base64), is shown. Add `--redact-path` or `--redact-pattern` for such names.
- **A boolean is never a secret.** `password: true` is shown, because it is a switch. Your own
  `--redact-path` or `--redact-pattern` still hides it.
- **Rendering runs chart code** through Helm (see above).
- A Helm plugin or a modified `helm` binary runs with your rights; the tools do not check it.

## Scans

`pip-audit` 2.10.1: no known vulnerabilities in the installed dependencies.
`bandit` 1.9.4 on `src`, `tui/src` and `scripts`: no high and no medium findings. The low
findings were read: process calls with argument lists (never a shell), `assert` in internal
checks, and two strings that only look like passwords (a test canary and a label).
