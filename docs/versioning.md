# Version identity

The current version is a **preview** of V3: `0.3.0rc8` in Python and
`0.3.0-rc.8` in the Helm plugin metadata. The terminal app is in the same package and has
its own version, `0.2.0a5`. Every 0.3.0 version so far is a pre-release: keys, output and
wording may still change before 1.0. On PyPI the package is marked
`Development Status :: 4 - Beta` (a release candidate); the terminal app in it is still an
alpha version.

| Surface | Identifier |
| --- | --- |
| Python metadata, module and console | `0.3.0rc8` (PEP 440) |
| Helm plugin metadata | `0.3.0-rc.8` (SemVer) |
| Terminal app (`valuetrace-tui`) | `0.2.0a5` |
| Product generation | V3 |

These package and plugin strings describe the same build in their own version grammars.
V3 does not mean semantic version 3.0.0 or stable APIs. `helm-valuetrace --version`,
`helm valuetrace --version` and `valuetrace-tui --version` print the installed versions.

## Releases

From 0.3.0rc7 on, previews are plain release candidates (`0.3.0rc7`, `0.3.0rc8`, ...),
without `.devN`.

| Version | Git tag | GitHub | PyPI |
| --- | --- | --- | --- |
| 0.3.0rc8 | `v0.3.0rc8` | pre-release, 2026-12-24 | yes |
| 0.3.0rc7 | `v0.3.0rc7` | pre-release, 2026-12-23 | yes, yanked |
| 0.3.0rc6.dev18 | `v0.3.0rc6.dev18` | pre-release, 2026-12-22 | yes |
| 0.3.0rc6.dev17 | `v0.3.0rc6.dev17` | pre-release, 2026-12-22 | yes |
| 0.3.0rc6.dev16 | `v0.3.0rc6.dev16` | pre-release, 2026-12-22 | yes |
| 0.3.0rc6.dev15 | `v0.3.0rc6.dev15` | pre-release, 2026-12-22 | no |

Versions before 0.3.0rc6.dev15, including 0.2.0, were never tagged or published as releases.
See the [changelog](../CHANGELOG.md).

**Do not stay on 0.3.0rc7.** Its unused-values check can use all memory, also when you only
open the app, and `--strict-unknown` misses many typos. Both are fixed in 0.3.0rc8.

## Historical pilot builds

Earlier pilot kits used `0.3.0rc1` (the first frozen pilot), `0.3.0rc2` and `0.3.0rc3`
(remediation candidates). They were never released; the [pilot guides](pilot/START-HERE.md)
still describe the rc1 kit.

Each pilot bundle records the base Git commit **and** a digest of the working-tree
source inputs, including uncommitted files. Its `BUILD-INFO.json` and `SHA256SUMS`
identify the exact transferred build; Git HEAD or `--version` alone cannot do so.
Keep old pilot directories intact. Any later source change requires a new build
identity, and a changed candidate intended for testers should advance the rc.
