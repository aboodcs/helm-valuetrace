"""C7: compared or shortened values are never NOT SEEN, and resources keep their real name."""

from __future__ import annotations

from pathlib import Path

import pytest

from valuetrace_tui.core.analysis import run_analysis
from valuetrace_tui.core.config import AnalysisRequest
from valuetrace_tui.core.helm import detect_helm
from valuetrace_tui.core.usage import UNUSED, USED, build_usage

TEMPLATE = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: {{ .Values.name | trunc 5 }}
spec:
  template:
    metadata:
      labels:
        short: {{ .Values.prefix | trunc 3 | quote }}
        app: {{ .Values.app | quote }}
{{- if eq .Values.mode "simple" }}
    spec:
      containers: [{name: a, image: x}]
{{- end }}
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: {{ .Values.full }}
data:
  owner: {{ .Values.owner | quote }}
"""


@pytest.fixture
def report(tmp_path):
    if not detect_helm().binary:
        pytest.skip("finding unused values renders with Helm")
    chart = tmp_path / "c"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text(
        "mode: simple\nname: webapp\nprefix: abcdefgh\napp: shop\nfull: settings\nowner: me\n"
    )
    (chart / "templates" / "a.yaml").write_text(TEMPLATE)
    return build_usage(run_analysis(AnalysisRequest(Path(chart))))


def test_compared_and_shortened_values_are_not_not_seen(report):
    for key in ("mode", "name", "prefix"):
        assert report.of((key,)) != UNUSED, key


def test_resources_named_from_values_keep_their_real_name(report):
    assert report.of(("app",)) == USED
    assert [u.resource for u in report.uses[("app",)]] == ["Deployment/webap"]
    assert [u.resource for u in report.uses[("owner",)]] == ["ConfigMap/settings"]
    shown = " ".join(u.text for uses in report.uses.values() for u in uses)
    assert "VTZ" not in shown.upper() and "{value}" not in shown
