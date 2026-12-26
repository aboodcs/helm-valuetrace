# Versions

One version for everything: the package, the Helm plugin, the commands and the terminal app are
`0.3.0`. `helm-valuetrace --version`, `helm valuetrace --version` and `vt --version` print it.

Versions follow [SemVer](https://semver.org). Before 1.0 a new minor version (0.4.0) can change an
option or the output, and the [changelog](../CHANGELOG.md) says so; a patch version (0.3.1) only
fixes. A script should read `-o json`, not the text.

| Version | Date | |
| --- | --- | --- |
| 0.3.0 | 2026-12-26 | the first stable release |
| 0.3.0rc8 | 2026-12-24 | preview |
| 0.3.0rc7 | 2026-12-23 | preview, yanked: its unused-values check could use all memory |
| 0.3.0rc6.dev15 to dev18 | 2026-12-22 | previews |

Earlier versions were never released.
