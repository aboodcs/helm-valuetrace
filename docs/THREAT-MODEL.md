# Threat model

What could go wrong when you run Helm ValueTrace, and what stops it. Every "checked" line
was run against version 0.3.0, with Helm 3.21.4 and 4.3.0.

## What we protect

1. **Secrets in values files** (passwords, tokens): they must not end up in output that you
   paste into a ticket or a pull request.
2. **Your machine and files**: analysing a chart must not change files, read files outside
   the chart, or run commands.

## Inputs we do not trust

Charts (folders and `.tgz`), values files, `--set` options, the output of `helm template`, and
Git repositories (commits, file names and configuration). The `helm` and `git` programs
themselves are trusted: `HELM_BIN` or the `helm` on `PATH`, and the `git` on `PATH`, are run as
they are.

## Threats and what stops them

| Threat | What stops it | Checked |
| --- | --- | --- |
| Values file with deep nesting or an alias bomb | Limit of 64 levels and 100,000 entries (aliases counted); a clear error | yes: both tools, exit 1, no traceback |
| Chart that loops over a number (`until`, `repeat`, nested loops) | The unused-values check changes a number by at most 9. Its Helm processes have limits: 400 MB of memory (Linux only), 16 MB of output, 60 seconds; 600 renders or 120 seconds together | yes: `tui/tests/test_usage_limits.py`, the largest process stayed under 60 MB |
| Values from a pipe (`-f <(command)`, `-f -`) left on disk | A private copy (file 600, folder 700), deleted on a normal exit, an error, Ctrl+C and SIGTERM. SIGKILL or a power loss can leave it in the temporary folder | yes: `tests/test_values_pipes.py` |
| Archive with `../` paths, links, special files, too many or too large entries | Every entry checked before extraction; size and count limits | yes: unit and property tests |
| Chart folder with a symlink out of the chart (also through a second link inside it), a link loop, a link to a special file or to a folder that contains it | Refused, naming the link and the reason. A link whose final target is a file or folder inside the same chart is followed, as Helm follows it: the target is opened from the chart's own folder descriptor, one part at a time without following links, so a link replaced meanwhile fails instead of leaving the chart | yes: `tests/test_chart_links.py`, both tools |
| Very long lines or many keys | Handled; 200,000 keys and a 5 MB line read fine | yes |
| Regular expressions with slow cases on hostile text | No nested repeats except the version pattern, which is linear | yes: 100,000 characters in under 10 ms; the secret rules read a hostile 1 MB text in under 1 second |
| Secret shown in output | Shown as `<redacted>` in tables, JSON, YAML, `--explain`, `diff`, the report, `--usage`, `--where`, the app's views and its file view: values under secret-like names (`password`, `token`, `passphrase`, `pwd`, `dsn`, `connectionString`, `tls.key`, `masterKey`, `JWT`...), the `value` of an entry whose `name` or `key` looks secret (`DB_PASSWORD`), command arguments (`--password x`, also as two list items; `mysql -pX`, `curl -u me:X` and the like for known programs), `ENV PASSWORD X`, `Bearer X`, `jwt.key`, registry login files and texts with a secret in base64, and texts that show a secret (a URL with `user:password@` or `TOKEN@`, a PEM private key, `password: x` or `token=x` anywhere in it, `AccountKey=`, a Slack webhook, a token with a known prefix such as GitHub's). Booleans, `existingSecret`-style names and settings about secrets (`authentication.type`, `tokenExpiry`, `maxTokens`) stay visible | yes: names, env entries and values in every output, nested, in lists, with `--set`; made-up secrets never reach stdout or stderr; errors give line and column only |
| Escape codes in values changing your terminal | Control characters are shown escaped | yes |
| Running a program by mistake | Every call is an argument list (never a shell); Helm and the short Git commands have a timeout, and reading a long history can be stopped at any commit; `yaml.safe_load` only | yes: code review and bandit |
| A repository that runs a program when Git reads it (hooks, `core.fsmonitor`, filters, `diff.external`, a signature check) or fetches from the network (partial clone) | `history` turns each of them off, uses only commands that read objects, and takes no locks | yes: `tests/test_history.py` plants all of them, and compares every file of the repository before and after |
| A commit with a huge, broken or hostile chart | 8 MB for each file, 4,096 files and 64 MB for `charts/`, and the same loaders as for files on disk. Such a commit is skipped and named | yes: `tests/test_history.py` |
| Old secrets in the Git history | Hidden by the same rules, with the names of both sides; a change is shown as changed | yes: `tests/test_history.py` and `tui/tests/test_history_view.py`, every output |
| Templates doing network lookups | Not stopped: `helm template` may run `getHostByName` (DNS) | **open**: use `--usage`, `--where` and the Unused view only on trusted charts |
| Posting to GitHub or another service | There is no GitHub integration and no network client: ValueTrace only reads local files and runs local Helm and Git | yes: `tests/test_safety_gates.py` |

## Known gaps

- **Redaction is by rule, not by meaning.** A plain secret under a harmless name (`db.pw`,
  a misspelled `passwrd`) is shown. So is a base64 text whose content does not say that it is a
  secret (only the password itself, encoded), and a password after a short option of a program
  that is not in the list (`mytool -p X`; the list is in `analysis/command_secrets.py`). Add
  `--redact-path` or `--redact-pattern` for such names.
- **A boolean is never a secret.** `password: true` is shown, because it is a switch. Your own
  `--redact-path` or `--redact-pattern` still hides it.
- **Rendering runs chart code** through Helm (see above).
- A Helm plugin or a modified `helm` binary runs with your rights; the tools do not check it.

## How files are read

- The chart is copied once into a private folder, with limits (32 MB, 4,096 files), and everything
  is read from that copy. `.helmignore` applies as in Helm. An ignored file is not opened.
- Files you name yourself (`-f`, `--set-file`, `--reference-values`) may be anywhere, also links.
  Links inside a chart are followed only when they stay inside it.
- A values file is at most 8 MB, 64 levels deep and 100,000 entries.
