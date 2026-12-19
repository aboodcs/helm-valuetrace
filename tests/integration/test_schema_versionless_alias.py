"""End-to-end: a chart whose values.schema.json uses the versionless $schema URI.

Helm 3.21.4 and 4.3.0 both validate such a chart with Draft 7 semantics. ValueTrace
used to exit 1 with "Unsupported JSON Schema dialect".
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from helm_valuetrace.analysis.schema import validate_values
from helm_valuetrace.exceptions import ValueTraceError

ROOT = Path(__file__).resolve().parents[2]


def _chart(tmp_path: Path, uri: str) -> Path:
    chart = tmp_path / "chart"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: alias\nversion: 0.1.0\n")
    (chart / "values.yaml").write_text("replicas: 1\n")
    (chart / "values.schema.json").write_text(
        json.dumps(
            {"$schema": uri, "type": "object", "properties": {"replicas": {"type": "integer"}}}
        )
    )
    return chart


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "helm_valuetrace.cli", *args],
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=120,
        check=False,
    )


@pytest.mark.parametrize(
    "uri", ["http://json-schema.org/schema#", "https://json-schema.org/schema"]
)
def test_versionless_schema_uri_is_validated_like_helm(tmp_path: Path, uri: str) -> None:
    chart = _chart(tmp_path, uri)
    ok = _run(str(chart), "-o", "json")
    assert ok.returncode == 0, ok.stderr
    assert "Unsupported JSON Schema dialect" not in ok.stderr

    bad = _run(str(chart), "-o", "json", "--set", "replicas=wrong")
    assert "Unsupported JSON Schema dialect" not in bad.stderr
    document = json.loads(bad.stdout)
    assert [error["key"] for error in document["schema_errors"]] == ["replicas"]


def test_unknown_schema_dialect_is_still_rejected(tmp_path: Path) -> None:
    chart = _chart(tmp_path, "https://example.invalid/not-a-dialect")
    result = _run(str(chart), "-o", "json")
    assert result.returncode != 0
    assert "Unsupported JSON Schema dialect" in result.stderr


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("draft", ["draft-07/schema#", "draft/2020-12/schema"])
def test_official_dialects_are_accepted_with_http_and_https(scheme, draft):
    """Loki ships ``https://json-schema.org/draft-07/schema#``; Helm reads both spellings."""
    schema = {
        "$schema": f"{scheme}://json-schema.org/{draft}",
        "properties": {"port": {"type": "integer"}},
    }
    assert validate_values({"port": 80}, schema) == []
    assert [error.key for error in validate_values({"port": "x"}, schema)] == ["port"]


def test_unknown_dialects_are_still_refused():
    with pytest.raises(ValueTraceError, match="Unsupported JSON Schema dialect"):
        validate_values({}, {"$schema": "https://example.invalid/draft-07/schema#"})
