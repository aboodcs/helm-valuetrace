"""Ported from Line A tests/test_cli.py: grouped unknown-key warnings (human stderr only).
Line A fixture and test copied unchanged."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class CliGroupedUnknownWarningTests(unittest.TestCase):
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

    def test_repeated_unknown_key_sets_are_grouped_only_in_human_warnings(self) -> None:
        layers = []
        for index in range(3):
            layer = self.workspace / f"values-environment-{index}.yaml"
            self._write(layer, "unexpectedOne: true\nunexpectedTwo: false\n")
            layers.extend(("-f", str(layer)))

        process = self.run_cli(
            str(self.chart),
            *layers,
            "--path",
            "image",
            "--output",
            "json",
        )

        self.assertEqual(process.returncode, 0, process.stderr)
        document = json.loads(process.stdout)
        self.assertEqual(document["selected_paths"], ["image"])
        self.assertEqual(len(document["unknown"]), 6)
        self.assertEqual(
            [(item["key"], item["source"]) for item in document["unknown"]],
            [
                (key, str(self.workspace / f"values-environment-{index}.yaml"))
                for index in range(3)
                for key in ("unexpectedOne", "unexpectedTwo")
            ],
        )
        self.assertIn("2 unknown keys in each of 3 sources:", process.stderr)
        for index in range(3):
            self.assertIn(f"values-environment-{index}.yaml", process.stderr)
        self.assertIn("'unexpectedOne'", process.stderr)
        self.assertIn("'unexpectedTwo'", process.stderr)


if __name__ == "__main__":
    unittest.main()
