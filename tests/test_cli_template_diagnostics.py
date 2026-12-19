"""Ported from Line A tests/test_cli.py: structured template_diagnostics (--template-analysis).
Line A fixture and tests copied unchanged."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class CliTemplateDiagnosticsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.workspace = Path(self.temporary_directory.name)

        self.chart = self.workspace / "chart"
        self.chart.mkdir()
        self._write(
            self.chart / "Chart.yaml",
            "apiVersion: v2\nname: test-chart\nversion: 0.1.0\n",
        )
        self._write(
            self.chart / "values.yaml",
            "replicaCount: 1\nimage:\n  repository: nginx\n  tag: stable\n"
            "servers:\n  - port: 80\n  - port: 443\n"
            "annotations:\n  example.com: enabled\n",
        )

        self.development = self.workspace / "values-development.yaml"
        self.production = self.workspace / "values-production.yaml"
        self.local_debug = self.workspace / "values-local-debug.yaml"
        self.typo = self.workspace / "values-typo.yaml"
        self.reference = self.workspace / "values-reference.yaml"
        self.actual = self.workspace / "values-actual.yaml"

        self._write(self.development, "replicaCount: 2\nimage:\n  tag: dev\n")
        self._write(self.production, "replicaCount: 4\nimage:\n  tag: production\n")
        self._write(self.local_debug, "replicaCount: 1\nimage:\n  tag: debug\n")
        self._write(self.typo, "image:\n  repostory: custom/nginx\n")
        self._write(
            self.reference,
            "image:\n  repository: nginx\n  tag: stable\nservice:\n  port: 80\n",
        )
        self._write(
            self.actual,
            "image:\n  repository: nginx\n  tag: staging\nservice:\n  targetPort: 8080\n",
        )

        self.reference_chart = self.workspace / "reference-chart"
        self.reference_chart.mkdir()
        self._write(
            self.reference_chart / "Chart.yaml",
            "apiVersion: v2\nname: reference-chart\nversion: 0.1.0\n",
        )

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    @staticmethod
    def _write(path: Path, content: str) -> None:
        path.write_text(content, encoding="utf-8")

    def run_cli(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        environment = os.environ.copy()
        environment["PYTHONPATH"] = str(PROJECT_ROOT / "src")
        return subprocess.run(
            [sys.executable, "-m", "helm_valuetrace.cli", *arguments],
            cwd=PROJECT_ROOT,
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )

    def test_template_diagnostics_are_additive_and_match_json_yaml(self) -> None:
        templates = self.chart / "templates"
        templates.mkdir()
        self._write(templates / "dump.yaml", "{{ .Values.image.tag }}\n")

        baseline = self.run_cli(str(self.chart), "--output", "json", "--no-redact")
        json_process = self.run_cli(
            str(self.chart), "--template-analysis", "--output", "json", "--no-redact"
        )
        yaml_process = self.run_cli(
            str(self.chart), "--template-analysis", "--output", "yaml", "--no-redact"
        )

        self.assertEqual(baseline.returncode, 0, baseline.stderr)
        self.assertEqual(json_process.returncode, 0, json_process.stderr)
        self.assertEqual(yaml_process.returncode, 0, yaml_process.stderr)
        baseline_document = json.loads(baseline.stdout)
        json_document = json.loads(json_process.stdout)
        yaml_document = yaml.safe_load(yaml_process.stdout)
        diagnostics = json_document.pop("template_diagnostics")
        self.assertEqual(json_document, baseline_document)
        self.assertEqual(json_document | {"template_diagnostics": diagnostics}, yaml_document)
        self.assertIn(
            "Dynamic indexing (index .Values.foo .bar) is not detected",
            diagnostics["limitations"],
        )
        self.assertEqual(
            diagnostics["findings"][0],
            {
                "rule": "static-values-reference",
                "severity": "info",
                "message": "Static .Values reference detected.",
                "path": "image.tag",
                "templates": ["templates/dump.yaml"],
                "locations": [{"template": "templates/dump.yaml", "line": 1}],
            },
        )
        self.assertEqual(
            [item["path"] for item in diagnostics["findings"] if item["rule"] == "unused-value"],
            sorted(
                item["path"] for item in diagnostics["findings"] if item["rule"] == "unused-value"
            ),
        )
        self.assertIn("TEMPLATE ANALYSIS", json_process.stderr)

    def test_template_diagnostics_cover_root_usage_and_do_not_expose_values(self) -> None:
        self._write(self.chart / "values.yaml", "apiToken: FAKE_TEMPLATE_SECRET\n")
        templates = self.chart / "templates"
        templates.mkdir()
        self._write(templates / "dump.yaml", "{{ .Values | toYaml }}\n")

        process = self.run_cli(str(self.chart), "--template-analysis", "--output", "json")

        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertNotIn("FAKE_TEMPLATE_SECRET", process.stdout + process.stderr)
        diagnostics = json.loads(process.stdout)["template_diagnostics"]
        self.assertEqual(
            diagnostics["findings"],
            [
                {
                    "rule": "root-values-consumed",
                    "severity": "info",
                    "message": (
                        "Root .Values is consumed wholesale; child usage cannot be determined "
                        "statically."
                    ),
                    "templates": ["templates/dump.yaml"],
                    "locations": [{"template": "templates/dump.yaml", "line": 1}],
                }
            ],
        )
        self.assertIn("Root .Values is consumed wholesale", process.stderr)

    def test_enabled_template_analysis_can_have_no_findings(self) -> None:
        self._write(self.chart / "values.yaml", "{}\n")

        process = self.run_cli(str(self.chart), "--template-analysis", "--output", "json")

        self.assertEqual(process.returncode, 0, process.stderr)
        diagnostics = json.loads(process.stdout)["template_diagnostics"]
        self.assertEqual(diagnostics["findings"], [])
        self.assertNotIn("Values not referenced", process.stderr)


if __name__ == "__main__":
    unittest.main()
