# Install and uninstall this pilot

> **History.** This page belongs to the rc1 pilot kit (`0.3.0rc1`), which was never released.
> It is kept as a record and does not describe the current version: see the
> [README](../../README.md).

Run from the transferred bundle root. Use new directories; leave existing Python
environments and global Helm plugins alone. The tested runtime profile is Linux
x86_64, CPython 3.12.3, Helm 4.3.0. Python/venv and Helm must already be installed.

## Console installation

```sh
sha256sum --check SHA256SUMS
python3 -m venv /tmp/valuetrace-pilot-env
/tmp/valuetrace-pilot-env/bin/python -m pip install --no-index \
  --find-links ./wheelhouse ./dist/helm_valuetrace-0.3.0rc1-py3-none-any.whl
/tmp/valuetrace-pilot-env/bin/python -m pip check
/tmp/valuetrace-pilot-env/bin/helm-valuetrace --help
```

No editable install, source `PYTHONPATH`, network or checkout is needed. The
wheelhouse contains only runtime dependencies, including compiled CPython 3.12
Linux wheels. It is not a universal offline dependency set.

## Optional isolated Helm plugin

Run from the bundle root, choosing a new work directory:

```sh
PILOT_BUNDLE=$(pwd)
PILOT_WORK=/tmp/valuetrace-pilot-plugin
mkdir "$PILOT_WORK"
tar -xzf "$PILOT_BUNDLE/dist/helm_valuetrace-0.3.0rc1.tar.gz" -C "$PILOT_WORK"
export HELM_DATA_HOME="$PILOT_WORK/data"
export HELM_CONFIG_HOME="$PILOT_WORK/config"
export HELM_CACHE_HOME="$PILOT_WORK/cache"
export HELM_PLUGINS="$HELM_DATA_HOME/plugins"
export PIP_NO_INDEX=1
export PIP_FIND_LINKS="$PILOT_BUNDLE/wheelhouse"
helm plugin install "$PILOT_WORK/helm_valuetrace-0.3.0rc1"
helm plugin list
helm valuetrace --version
helm valuetrace impact "$PILOT_BUNDLE/examples/investigation/chart" \
  --before-values "$PILOT_BUNDLE/examples/investigation/before.yaml" \
  --after-values "$PILOT_BUNDLE/examples/investigation/after-selector.yaml" \
  --helm-major-version 4
```

Helm 4.3.0's local installer and discovery need the aligned plugin/data paths
shown above. Keep the extracted source until uninstall: local installation may
symlink it. No signature bypass is needed for a local source directory.

## Uninstall

In the same shell, with the isolated Helm variables still set:

```sh
helm plugin uninstall valuetrace
helm plugin list
/tmp/valuetrace-pilot-env/bin/python -m pip uninstall -y helm-valuetrace
```

The plugin must disappear and `helm-valuetrace` must no longer exist inside that
venv. Pip leaves shared runtime dependencies installed. You can later remove only
your own disposable venv/work directories; these instructions do not delete them.
Unset the pilot `HELM_*` variables or start a new shell to return to normal Helm.

The source archive is included for inspection and plugin installation. Rebuilding
or pip-installing it additionally requires offline build tools (`build`,
`setuptools>=77.0.3`, `wheel`); those development tools are not in the runtime kit.
