# Validated local dependencies (unapproved development candidate)

`--local-dependencies` enables a narrow, checked configuration scope for Trace,
reference-structure comparison, Impact and Diagnose. Dependencies must already
exist in `charts/` as unpacked directories. Nothing is downloaded or deployed.

```sh
helm-valuetrace ./parent --local-dependencies -f environment.yaml --explain api.image.tag
helm-valuetrace ./parent --local-dependencies --reference-values allowed.yaml -f environment.yaml
helm-valuetrace impact ./parent --local-dependencies --helm-major-version 4 \
  --before-values before.yaml --after-values after.yaml -o json
helm-valuetrace diagnose ./parent --local-dependencies --helm-major-version 4 \
  --before-values before.yaml --after-values after.yaml
```

The validated subset requires v2 application charts, matching child directory and
chart names, at most 16 logical child instances, and one dependency level. Pin
declarations to each child's exact local version. Undeclared vendored children
are also included, as in Helm. Repeated instances of one physical child may use
distinct aliases. Each alias gets independent defaults, overrides and provenance.

Child defaults are filled by the existing resolver; parent defaults, ordered
values files and supported Trace `--set*` inputs override them. Parent global
values propagate into each enabled child, taking precedence over child globals.
Globals must be flat mappings of non-null scalars. Child scopes must remain
mappings; nested mapping leaves and atomic lists are supported, while nulls and
mapping/list/scalar container transitions in child scopes are refused. Indexed
CLI mutations in dependency mode are excluded. Root-only resolver behavior is
unchanged when the flag is absent.

One simple dotted Boolean condition per declaration is supported. Missing paths
leave the child enabled; false removes its defaults and templates while retaining
explicit parent/user configuration at that path. A disabled dependency must still
be locally present, valid and within the supported subset. The whole chart is
validated before it is considered usable evidence.

Tags, import-values, nested children, library charts, version ranges, packages,
legacy requirements.yaml and ambiguous identities are excluded. Fixed diagnostic
codes describe the limitation without disclosing dependency identities or values.
Use `render-check` for broader rendering-only inspection where its secure input
adapter accepts the chart. Packaged dependencies remain refused by that adapter;
prepare an unpacked, reviewed local copy separately if appropriate. Never assume
unpacking makes excluded semantics supported.

WhyNot and Autopsy retain their root-only mutation boundary and return
`LOCAL_DEPENDENCIES_UNSUPPORTED_FOR_CONTROLLED_MUTATION`. They cannot use this
flag. No witness or 1-minimal reduction is established for dependency charts.

Trace prints enabled/disabled instance counts on stderr. Its existing report
continues to show requested source labels and line history; redact sensitive
paths before sharing it. Secret-key redaction is heuristic; `--no-redact` explicitly
discloses values. Impact and Diagnose continue to withhold source paths, values
and resource identities. Their opt-in JSON adds `configuration_scope`, versioned
`valuetrace.local-dependencies/v1`; existing report schema versions are unchanged.
The nested mode is `NOT_ESTABLISHED` when analysis is incomplete, and safe
`next_steps` explain dependency refusals.

Secure snapshots reject implicit symlinks, special files and chart archives.
Existing limits apply: default 32 MiB captured inputs, 4096 entries and depth64;
value processing also charges logical aliases before coalescing (100000 nodes,
8 MiB cumulative values budget). Rendering and graph/evidence limits remain in
force. Process deadlines and output limits are not a hard memory sandbox.

A singleton effective value change may receive VERIFIED only under the existing
controlled, repeated observations. Global propagation can create several effective
changes; these remain a group association. No-change and disabled-child edits do
not manufacture observed effects. Three matching samples establish a finite
observation, not universal determinism or runtime safety.

The development slice was differentially tested against Helm4.3.0. Broader Helm
versions and excluded combinations require separate validation and release review.
