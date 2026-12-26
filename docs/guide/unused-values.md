# Unused values

**What it is for.** A value that the chart never reads is dead weight or a mistake: an old
setting, or a typo that Helm accepts without a word.

## Example

```bash
vt demo --usage                                      # the built-in demo: where each value ends up
vt CHART -f values-prod.yaml --usage                   # your chart
vt CHART -f values-prod.yaml --where image.tag         # one value: who set it, where it goes
vt CHART -f values-prod.yaml --usage --fail-on-unused  # exit status 2 if one is NOT SEEN
```

![--usage on the demo chart: seven values used, three NOT SEEN](../images/usage.svg)

How it works: the chart is rendered with `helm template`, each text replaced by a unique
marker, and the markers are looked for in the output. A number is never replaced by a marker or
a large number, because a chart may loop over it: it is changed by a few units (at most 9), and
the manifests are compared. On/off switches are flipped one by one (the first 200); a switch
that changes nothing is flipped again with its parents, or all other switches, on.
In the terminal app this is view 2, Unused.

Each value gets one verdict, and the counts add up:

| Verdict | Meaning | `--fail-on-unused` |
| --- | --- | --- |
| used | the value reached a rendered field, or changes what is rendered | no |
| conditional | it reaches a field only when a switch is flipped | no |
| NOT SEEN | no rendered field changed, and no template names it | **yes** |
| not sure | not seen, but a template names it directly, or a test render failed | no |
| not tested | null or a decimal; an empty text that did not show up; a value the chart refused; or a limit was reached | no |

When the chart refuses a test value, the others are still tested: the group is split in halves
until the refused values are found.

An empty text (`""`) is tried last: it gets a marker, together with the other empty texts, because
one of them (a license, a token) can turn a part of the chart on. So "used" can mean "used when
other empty texts are set too". One that does not show up is "not tested", never NOT SEEN: a
check in the chart can be the reason.

`global` is reported once, where you set it, not again for each subchart that Helm copies it to.

**Limits.** Each Helm process of this check may use 400 MB of memory (on Linux), print 16 MB and
run for 60 seconds, and the whole check ends after 600 renders or 120 seconds. What a limit
leaves out is "not tested", with the reason, never NOT SEEN.

## Common mistakes

- **Deleting a value because it is NOT SEEN.** It means the marker never reached the output.
  The chart can still use the value in a way that hides it: a hash, `tpl`, or a condition that
  was not on. Check before you delete.
- **A chart that prints all of `.Values`.** If a template contains `{{ toJson .Values }}`,
  every value reaches the output, typos included, so nothing is reported as unused.
- **Running it on a chart you do not trust.** Rendering runs the chart's templates; functions
  such as `getHostByName` can make DNS lookups. No cluster is contacted.
- **No Helm installed.** Then this check cannot run and says so; the other commands still work.
