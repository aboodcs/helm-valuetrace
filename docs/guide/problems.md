# Problems and CI

**What it is for.** Some mistakes in values files are accepted by Helm without any message.
The report lists them with a plain explanation, and can fail a CI job.

## Example

```bash
vt demo --report                                         # the built-in demo
vt CHART -f values-prod.yaml --report                    # your chart: values and problems as text
vt CHART -f values-prod.yaml --report --fail-on warning  # exit status 2 on any problem
helm-valuetrace CHART -f values-prod.yaml --strict-unknown  # exit status 2 on unknown keys
```

![--report on the demo: a type change, an unknown key and the NO trap](../images/report.svg)

| Problem | Example | Why it matters |
| --- | --- | --- |
| Unknown key | `imaage.pullPolicy` | Helm accepts it silently and nothing uses it |
| yes/no/on/off without quotes | `country: NO` | YAML reads it as `false` |
| Leading zero | `mode: 0755` | YAML reads it as the number 493 |
| Version-like number | `version: 1.10` | YAML reads it as `1.1` |
| Integer above 2^53 | `id: 12345678901234567890` | Helm rounds it to a float (`1.2345678901234567e+19`) |
| Type changed between files | `"3"` over `3` | often breaks the schema or a template |
| Schema errors, denied files | | shown with the reason |
| Key removed by `null` | `db: null` | Helm deletes `db` and everything under it; listed under "Removed by null" with the file and line, not counted as a problem |

The engine has the same checks as options: `--strict-unknown`, `--strict-schema`,
`--strict-reference`, `--deny-source PATTERN` and `--deny-cli-overrides` (exit status 2).
`--strict-schema` needs a `values.schema.json` in the chart and `--strict-reference` needs
`--reference-values FILE`; without them they stop with status 1 and say so.

## Common mistakes

- **A schema that allows extra keys.** A key that is not in the chart's `values.yaml` is
  allowed, with no warning, only when `values.schema.json` allows it explicitly: it is listed
  under `properties`, matches `patternProperties`, or `additionalProperties` is `true` or a
  schema. Local `$ref` (`#/$defs/...`) and `allOf`/`anyOf`/`oneOf` are followed; a remote
  `$ref` is never fetched. A schema that just does not mention the key (no
  `additionalProperties`, or `{"type": "object"}` with no properties) does not allow it, so
  the typo is reported.
- **Thinking that every misspelled key is reported.** When a template writes a key, or a key
  below it, that key is known. When a template only mentions the section around it
  (`with .Values.image`), the chart may read any key in there, so a new name is accepted;
  but a near miss of a key that the chart defines in the same place (`image.tagg` next to
  `image.tag`, `image.tga`, `env[0].nmae`) is reported with "did you mean". Allow such a key on
  purpose in `values.schema.json`. The other way round, a schema that allows any name hides a
  typo there: `ports.webx` in the traefik chart is a valid new port, for Helm too.
- **Expecting `--fail-on error` to catch typos.** Unknown keys are warnings; use
  `--fail-on warning`.
- **Quoting fixes.** `country: "NO"` keeps the text; the report shows the exact line to change.
