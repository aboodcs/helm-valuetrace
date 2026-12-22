# Supported scope and limitations

> **History.** This page belongs to the rc1 pilot kit (`0.3.0rc1`), which was never released.
> It is kept as a record and does not describe the current version: see the
> [README](../../README.md).

- Tested pilot: Linux x86_64, CPython 3.12.3, Helm 4.3.0. Other Python versions,
  Helm 3, platforms and architectures were not tested for this handoff. The
  package declares Python >=3.10; the bundled dependency wheels target 3.12/Linux.
- Use one supported local chart and explicit values files. The experimental
  impact/diagnostic/experiment engines reject dependencies, unsupported structures
  and ambiguous observations. They do not silently approximate unsupported inputs.
- No deployment, cluster inspection, dependency downloads or automatic remediation.
  Missing files, limits or unstable rendering can make analysis inconclusive.
- Diagnostics cover environment references without Pod Template refresh and new
  Service-selector mismatch within rendered Deployment scope. Other controllers,
  workloads, releases and actual endpoints may differ.
- WhyNot tests bounded existing Boolean mapping leaves. A witness is one repeated
  local experiment; no witness is not proof of impossibility.
- Autopsy minimizes supported scalar changes for one unambiguous existing rule.
  1-minimal is neither globally smallest nor a unique runtime root cause.
- Finite repeated renders do not guarantee determinism. Trusted Helm runs with
  process/output limits and private inputs, not an OS sandbox or syscall isolation.
- Trace/explain show source paths and heuristically redacted values; keep those
  reports local. V3 reports omit raw values, dynamic identities, paths, fingerprints
  and raw Helm stderr. Explicit witness export discloses private local overlays.
- The source archive contains tests and fixtures for reproducibility, not private
  development environments. Its payload/modes are verified; archive timestamps
  are not promised byte-reproducible. Verify the supplied checksums after transfer.

Checksums detect changed bytes; they do not authenticate a sender. Obtain this
unpublished bundle and checksum through your agreed trusted handoff channel.
