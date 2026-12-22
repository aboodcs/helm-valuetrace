# Problems and CI

**What it is for.** Some mistakes in values files are accepted by Helm without any message.
The report lists them with a plain explanation, and can fail a CI job.

## Example

```bash
cd tui/src/valuetrace_tui/demo/shop
valuetrace-tui . -f prod.yaml --report                    # values and problems as text
valuetrace-tui . -f prod.yaml --report --fail-on warning  # exit status 2 on any problem
helm-valuetrace . -f prod.yaml --strict-unknown           # exit status 2 on unknown keys
```

![--report on the demo: a type change, an unknown key and the NO trap](../images/report.svg)

| Problem | Example | Why it matters |
| --- | --- | --- |
| Unknown key | `imaage.pullPolicy` | Helm accepts it silently and nothing uses it |
| yes/no/on/off without quotes | `country: NO` | YAML reads it as `false` |
| Leading zero | `mode: 0755` | YAML reads it as the number 493 |
| Version-like number | `version: 1.10` | YAML reads it as `1.1` |
| Type changed between files | `"3"` over `3` | often breaks the schema or a template |
| Schema errors, explicit `null`, denied files | | shown with the reason |

The engine has the same checks as options: `--strict-unknown`, `--strict-schema`,
`--strict-reference`, `--deny-source PATTERN` and `--deny-cli-overrides` (exit status 2).
`--strict-schema` needs a `values.schema.json` in the chart and `--strict-reference` needs
`--reference-values FILE`; without them they stop with status 1 and say so.

## Common mistakes

- **A schema that allows extra keys.** If `values.schema.json` says
  `"additionalProperties": true`, an unknown key is allowed, so no warning is given. Without
  a schema, or with `false`, the typo is reported.
- **Expecting `--fail-on error` to catch typos.** Unknown keys are warnings; use
  `--fail-on warning`.
- **Quoting fixes.** `country: "NO"` keeps the text; the report shows the exact line to change.
