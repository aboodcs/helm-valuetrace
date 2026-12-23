# Unused values

**What it is for.** A value that the chart never reads is dead weight or a mistake: an old
setting, or a typo that Helm accepts without a word.

## Example

```bash
cd tui/src/valuetrace_tui/demo/shop
valuetrace-tui . -f prod.yaml --usage                   # every value: where it ends up
valuetrace-tui . -f prod.yaml --where image.tag         # one value: who set it, where it goes
valuetrace-tui . -f prod.yaml --usage --fail-on-unused  # exit status 2 if one is NOT SEEN
```

![--usage on the demo chart: seven values used, three NOT SEEN](../images/usage.svg)

How it works: the chart is rendered with `helm template`, each value replaced by a unique
marker, and the markers are looked for in the output. On/off switches are flipped one by one
(the first 60); a switch inside a switch that is off is flipped again with its parents on.
In the terminal app this is view 2, Unused.

Each value gets one verdict, and the counts add up:

| Verdict | Meaning | `--fail-on-unused` |
| --- | --- | --- |
| used | the marker reached a rendered field | no |
| conditional | it reaches a field only when a switch is flipped | no |
| NOT SEEN | no rendered field changed, and no template names it | **yes** |
| not sure | not seen, but a template names it directly, or a test render failed | no |
| not tested | null, empty text or a decimal; or a number or empty map the chart refused | no |

## Common mistakes

- **Deleting a value because it is NOT SEEN.** It means the marker never reached the output.
  The chart can still use the value in a way that hides it: a hash, `tpl`, or a condition that
  was not on. Check before you delete.
- **A chart that prints all of `.Values`.** If a template contains `{{ toJson .Values }}`,
  every value reaches the output, typos included, so nothing is reported as unused.
- **Running it on a chart you do not trust.** Rendering runs the chart's templates; functions
  such as `getHostByName` can make DNS lookups. No cluster is contacted.
- **No Helm installed.** Then this check cannot run and says so; the other commands still work.
