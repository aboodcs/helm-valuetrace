# Pilot version identity

Task15B's unapproved correctness candidate is `0.3.0rc6.dev15` in Python and
`0.3.0-rc.6.dev15` in Helm metadata. It advances the rc after the dev14 release
blocker; older rc3/rc4 and development artifacts remain immutable. This is a
private release-requalification candidate, not a published release. The pilot
identities below are historical.

The local history has `v0.1.0` and `v0.2.0` changelog entries; HEAD is the
`v0.2.0` preparation commit. There are no local tags and no separate versioning
policy. This inspection did not query or change remote tags.

The additive experimental engines warrant the next minor candidate:

| Surface | Identifier |
| --- | --- |
| Python metadata, module and console | `0.3.0rc3` (PEP 440) |
| Helm plugin metadata | `0.3.0-rc.3` (SemVer) |
| Internal product generation | V3 |

These package/plugin strings describe the same candidate using their respective
version grammars. V3 does not imply semantic version 3.0.0 or stable APIs. No
publication, tag, commit or compatibility promise is created by this local bump.

The first frozen pilot used rc1; the first remediation candidate used rc2.
Shared API-header and adapter-state corrections advance the working candidate
to rc3, pending the final independent release gate. Preserve rc1 and rc2 bundles
as prior evidence; they are not approved public release artifacts.

Each pilot bundle records the base Git commit **and** a digest of the working-tree
source inputs, including uncommitted files. Its `BUILD-INFO.json` and `SHA256SUMS`
identify the exact transferred build; Git HEAD or `--version` alone cannot do so.
Keep old pilot directories intact. Any later source change requires a new build
identity, and a changed candidate intended for testers should advance the rc.
