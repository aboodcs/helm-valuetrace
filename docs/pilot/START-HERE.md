# Start here — ValueTrace external pilot

> **History.** This page belongs to the rc1 pilot kit (`0.3.0rc1`), which was never released.
> It is kept as a record and does not describe the current version: see the
> [README](../../README.md).

For DevOps and Platform engineers debugging a **local Helm chart**: ValueTrace
shows where values came from and what changed in rendered resources. It can flag
two static risks, test a Boolean change, and reduce a reproducible warning.
It never deploys resources or proves live application health.

Use Linux x86_64, Python 3.12 with venv support, and an already installed Helm
4.3.0. This kit includes Python dependency wheels; it does not include Helm.
Enter the transferred bundle directory. No developer checkout is needed.

```sh
sha256sum --check SHA256SUMS
python3 -m venv /tmp/valuetrace-pilot-env
/tmp/valuetrace-pilot-env/bin/python -m pip install --no-index \
  --find-links ./wheelhouse ./dist/helm_valuetrace-0.3.0rc1-py3-none-any.whl
export PATH=/tmp/valuetrace-pilot-env/bin:$PATH
helm-valuetrace --version
cd examples/investigation
helm-valuetrace ./chart -f before.yaml --explain serviceTarget
helm-valuetrace impact ./chart --before-values before.yaml \
  --after-values after-selector.yaml --helm-major-version 4
```

The first command explains a winning value/source. Impact should say `VERIFIED`:
one controlled value change repeatedly changed one rendered Service field.
This is local manifest evidence, not a production safety check.

| Next question | Files needed; command from `examples/investigation` |
| --- | --- |
| What static warning appeared? | `diagnose ./chart --before-values before.yaml --after-values after-release.yaml --helm-major-version 4` |
| Can one Boolean produce Ingress? | `whynot ./chart -f before.yaml --expect-kind Ingress --helm-major-version 4` |
| Which change retains that warning? | `autopsy ./chart --before-values before.yaml --after-values after-release.yaml --rule SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH --helm-major-version 4` |

Prefix each row with `helm-valuetrace`. Add `--output json` for structured reports.
`after-selector.yaml` changes one value; `after-release.yaml` changes four. WhyNot
starts from baseline only. The example inputs are safe synthetic data.

`INFERRED` is a static risk derived from observations. `INCONCLUSIVE` means the
evidence is insufficient. Autopsy's `1-minimal` means no retained change could be
removed in the tested context; it is not a unique or globally smallest cause.

[Install/plugin/uninstall details](INSTALL.md) · [Expected results](EXPECTED-RESULTS.md)
· [Limits](LIMITATIONS.md) · [Feedback](FEEDBACK.md) · [Command guide](../commands.md)

For an independent smoke test from the bundle root:
`python3 verify_pilot.py --work-dir /tmp/valuetrace-pilot-check` (new directory).
It checks installation, real analyses, plugin dispatch and uninstallation, and
retains local receipts. This is engineering verification, not external user validation.
