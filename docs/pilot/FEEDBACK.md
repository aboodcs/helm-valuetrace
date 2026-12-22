# Pilot feedback — one copy per engineer

> **History.** This page belongs to the rc1 pilot kit (`0.3.0rc1`), which was never released.
> It is kept as a record and does not describe the current version: see the
> [README](../../README.md).

Suggested cohort: 3–5 DevOps or Platform engineers. No external testing has yet
been performed or claimed. Try the synthetic chart first, then optionally a
supported local chart you are authorized to inspect. Do not upload company
charts, values, manifests, credentials, source paths or unreviewed command output.

Return this text through the handoff channel agreed with the pilot coordinator.
If discussing a bug, use the bundled example or a small synthetic reproduction.

- Anonymous tester label and build ID (`BUILD-INFO.json`):
- OS/architecture, Python and Helm versions (no hostnames or environment dumps):
- Installation succeeded? Which step failed, if any? Safe error/status only:
- Minutes from opening the kit to the first useful result:
- Which command gave that result? What question did it answer?
- CLI/report clarity (1 unclear–5 clear), and the most confusing phrase:
- Did it solve a real configuration problem? Brief sanitized description:
- Any misleading finding or certainty claim? Use opaque references/statuses:
- Features tried: Trace / Impact / Diagnose / WhyNot / Autopsy
- Most useful feature, least useful feature, and why:
- Performance: approximate seconds; file/resource count or size range, not content:
- Missing capability that would most improve your workflow:
- Would you use it again? What must change first?

The coordinator should summarize installation success rate, median time to first
useful result, clarity scores, usefulness, false/misleading findings and performance
for the cohort. Do not infer user validation from the engineering smoke test.
