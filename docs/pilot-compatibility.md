# Pilot compatibility

This matrix records what was tested for the historical rc1 pilot kit (Python version
`0.3.0rc1`, Helm plugin version `0.3.0-rc.1`); artifact hashes identify that build. For the
current version, CI runs every test on Python 3.10 to 3.14 with Helm 3.21.4 and 4.3.0; see
[version identity](versioning.md).

| Profile | Task 06 scope |
| --- | --- |
| Linux x86_64, Python 3.12.3, Helm 4.3.0 | Clean wheel and source installs, isolated plugin lifecycle, real analysis workflow |
| Python 3.10, 3.11, 3.13+ | Declared minimum 3.10; not executed in this environment |
| Helm 3 | Supported selection exists; no local binary available, not tested here |
| macOS / other Linux architectures | Not tested here; need compatible Python dependency wheels |
| Windows | Not validated; POSIX launcher/process-group assumptions apply |
| Cluster/runtime behavior | Deliberately outside offline analysis scope |

Available offline dependency wheels in this verification environment target
CPython 3.12 on Linux. The universal Python wheel still requires runtime
dependencies; it is not a self-contained executable. Executed results and
blockers are kept privately, outside this repository.

Helm is a separate trusted executable, not a Python dependency. Default trace
does not render templates, but can probe the Helm version; experiments render. Select matching
`--helm-major-version` semantics explicitly. No Helm binary is bundled/downloaded.

Plugin tests use only isolated `HELM_PLUGINS`, data/config/cache directories and
the supplied source archive. Global Helm plugins and cluster credentials are not
needed. Installation uses a provided wheelhouse with `PIP_NO_INDEX=1`.
For Helm 4.3.0 set `HELM_PLUGINS=$HELM_DATA_HOME/plugins`: observed local installation
uses the data directory even when a different `HELM_PLUGINS` is supplied; discovery
uses the latter. Mismatched paths can produce a successful install with no visible
plugin. The README uses aligned isolated paths.
