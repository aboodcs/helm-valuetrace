"""Ported from Line A (~/helm-valuetrace-workspace/helm-valuetrace tests/test_cli.py):
--path and --helm-major-version on the main command. Fixture and tests copied
unchanged; kept in their own file so Line B's tests/test_cli.py fixture stays as is.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class CliPathAndHelmMajorTests(unittest.TestCase):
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

    def test_standalone_defaults_to_helm3_without_probing_path(self) -> None:
        self._write(self.chart / "values.yaml", "nullable: null\npresent: true\n")
        with patch.dict(os.environ, {"PATH": ""}):
            os.environ.pop("HELM_BIN", None)
            process = self.run_cli(str(self.chart), "--output", "json")

        self.assertEqual(process.returncode, 0, process.stderr)
        values = {row["key"]: row["value"] for row in json.loads(process.stdout)["values"]}
        self.assertIsNone(values["nullable"])
        self.assertIs(values["present"], True)

    def test_explicit_helm_major_is_offline_and_overrides_configured_binary(self) -> None:
        self._write(self.chart / "values.yaml", "nullable: null\npresent: true\n")
        with patch.dict(os.environ, {"HELM_BIN": str(self.workspace / "missing-helm")}):
            for major in ("3", "4"):
                for output, loader in (("json", json.loads), ("yaml", yaml.safe_load)):
                    with self.subTest(major=major, output=output):
                        process = self.run_cli(
                            str(self.chart), "--helm-major-version", major, "--output", output
                        )
                        self.assertEqual(process.returncode, 0, process.stderr)
                        values = {
                            row["key"]: row["value"] for row in loader(process.stdout)["values"]
                        }
                        if major == "3":
                            self.assertIsNone(values["nullable"])
                        else:
                            self.assertNotIn("nullable", values)
                        self.assertIs(values["present"], True)

    def test_invoking_helm_major_is_detected_unless_explicitly_overridden(self) -> None:
        self._write(self.chart / "values.yaml", "nullable: null\npresent: true\n")
        fake_helm = self.workspace / "helm"
        for major in ("3", "4"):
            with self.subTest(major=major):
                self._write(fake_helm, f"#!/bin/sh\nprintf '%s\\n' 'v{major}.0.0'\n")
                fake_helm.chmod(0o755)
                with patch.dict(os.environ, {"HELM_BIN": str(fake_helm)}):
                    detected = self.run_cli(str(self.chart), "--output", "json")
                    overridden = self.run_cli(
                        str(self.chart), "--helm-major-version", "3", "--output", "json"
                    )
                self.assertEqual(detected.returncode, 0, detected.stderr)
                self.assertEqual(overridden.returncode, 0, overridden.stderr)
                keys = {row["key"] for row in json.loads(detected.stdout)["values"]}
                self.assertEqual("nullable" in keys, major == "3")
                self.assertIn(
                    "nullable", {row["key"] for row in json.loads(overridden.stdout)["values"]}
                )

    def test_invalid_helm_major_is_an_input_error_without_echoing_value(self) -> None:
        for major in ("5", "FAKE_SENSITIVE_VERSION"):
            with self.subTest(major=major):
                process = self.run_cli(str(self.chart), "--helm-major-version", major)
                self.assertEqual(process.returncode, 1)
                self.assertEqual(process.stdout, "")
                self.assertIn("--helm-major-version", process.stderr)
                self.assertNotIn(major, process.stderr)

    def test_path_limits_json_report_to_selected_subtree(self) -> None:
        process = self.run_cli(
            str(self.chart),
            "--path",
            "image",
            "--output",
            "json",
            "--no-redact",
        )

        self.assertEqual(process.returncode, 0, process.stderr)
        document = json.loads(process.stdout)
        self.assertEqual(document["selected_paths"], ["image"])
        self.assertEqual(
            [item["key"] for item in document["values"]],
            ["image.repository", "image.tag"],
        )

    def test_path_accepts_escaped_keys_and_indexed_list_paths(self) -> None:
        escaped = self.run_cli(
            str(self.chart), "--path", r"annotations.example\.com", "--output", "json"
        )
        self.assertEqual(escaped.returncode, 0, escaped.stderr)
        escaped_document = json.loads(escaped.stdout)
        # Merge note: Line A asserted the display key r"annotations.example\.com",
        # which relies on Line A's separate models.path_text escaping change (not
        # ported). The selected row is checked through its unambiguous "path" list.
        self.assertEqual(
            [item["path"] for item in escaped_document["values"]],
            [["annotations", "example.com"]],
        )

        indexed = self.run_cli(str(self.chart), "--path", "servers[0]", "--output", "json")
        self.assertEqual(indexed.returncode, 0, indexed.stderr)
        indexed_document = json.loads(indexed.stdout)
        self.assertEqual([item["key"] for item in indexed_document["values"]], ["servers"])

    def test_path_missing_or_explain_combination_is_a_usage_error(self) -> None:
        missing = self.run_cli(str(self.chart), "--path", "image.missing")
        self.assertEqual(missing.returncode, 1)
        self.assertIn("Selected path not found", missing.stderr)

        explain = self.run_cli(str(self.chart), "--explain", "image.tag", "--path", "image")
        self.assertEqual(explain.returncode, 1)
        self.assertIn("--path cannot be used with --explain", explain.stderr)

    def test_malformed_path_options_name_the_option_that_needs_fixing(self) -> None:
        for option, value, expected in (
            ("--path", "servers[", "Unclosed array index in --path"),
            ("--explain", "servers[", "Unclosed array index in --explain KEY"),
            ("--redact-path", "servers[", "Unclosed array index in --redact-path"),
        ):
            with self.subTest(option=option):
                process = self.run_cli(str(self.chart), option, value)
                self.assertEqual(process.returncode, 1)
                self.assertIn(expected, process.stderr)
                self.assertNotIn("--set key", process.stderr)

    def test_path_preserves_complete_validation_diagnostics_in_yaml(self) -> None:
        process = self.run_cli(
            str(self.chart),
            "-f",
            str(self.typo),
            "--path",
            "image",
            "--strict-unknown",
            "--output",
            "yaml",
        )

        self.assertEqual(process.returncode, 2)
        document = yaml.safe_load(process.stdout)
        self.assertEqual(document["selected_paths"], ["image"])
        self.assertEqual(document["unknown"][0]["key"], "image.repostory")
        self.assertIn("Unknown key", process.stderr)

    def test_structured_reports_have_json_yaml_parity_and_path_union(self) -> None:
        arguments = [
            str(self.chart),
            "--path",
            "image",
            "--path",
            "replicaCount",
            "--path",
            "image",
        ]
        json_process = self.run_cli(*arguments, "--output", "json", "--no-redact")
        yaml_process = self.run_cli(*arguments, "--output", "yaml", "--no-redact")

        self.assertEqual(json_process.returncode, 0, json_process.stderr)
        self.assertEqual(yaml_process.returncode, 0, yaml_process.stderr)
        json_document = json.loads(json_process.stdout)
        yaml_document = yaml.safe_load(yaml_process.stdout)
        self.assertEqual(json_document, yaml_document)
        self.assertEqual(json_document["selected_paths"], ["image", "replicaCount", "image"])
        self.assertEqual(
            [row["key"] for row in json_document["values"]],
            ["image.repository", "image.tag", "replicaCount"],
        )

    def test_structured_contract_optional_selection_and_value_redaction(self) -> None:
        self._write(
            self.chart / "values.yaml",
            "apiToken: FAKE_API_TOKEN\n"
            "nullable: null\n"
            "emptyMap: {}\n"
            "emptyList: []\n"
            'greeting: "\\u0645\\u0631\\u062d\\u0628\\u0627"\n',
        )
        for major, output, loader in (
            ("3", "json", json.loads),
            ("3", "yaml", yaml.safe_load),
            ("4", "json", json.loads),
            ("4", "yaml", yaml.safe_load),
        ):
            normal = self.run_cli(
                str(self.chart), "--helm-major-version", major, "--output", output
            )
            self.assertEqual(normal.returncode, 0, normal.stderr)
            normal_document = loader(normal.stdout)
            self.assertNotIn("selected_paths", normal_document)
            values = {row["key"]: row["value"] for row in normal_document["values"]}
            self.assertEqual(values["apiToken"], "<redacted>")
            if major == "3":
                self.assertIsNone(values["nullable"])
            else:
                self.assertNotIn("nullable", values)
            self.assertEqual(values["emptyMap"], {})
            self.assertEqual(values["emptyList"], [])
            self.assertEqual(values["greeting"], "مرحبا")

            selected = self.run_cli(
                str(self.chart),
                "--helm-major-version",
                major,
                "--path",
                "apiToken",
                "--output",
                output,
            )
            self.assertEqual(selected.returncode, 0, selected.stderr)
            selected_document = loader(selected.stdout)
            self.assertEqual(selected_document["selected_paths"], ["apiToken"])
            self.assertEqual(selected_document["values"][0]["value"], "<redacted>")

    def test_path_keeps_schema_and_policy_diagnostics_global(self) -> None:
        self._write(
            self.chart / "values.schema.json",
            '{"properties":{"replicaCount":{"type":"integer"}},"additionalProperties":false}',
        )
        bad_values = self.workspace / "values-bad.yaml"
        self._write(bad_values, "replicaCount: wrong\nunknownKey: true\n")

        process = self.run_cli(
            str(self.chart),
            "-f",
            str(bad_values),
            "--path",
            "image",
            "--deny-source",
            "values-bad.yaml",
            "--output",
            "json",
        )

        self.assertEqual(process.returncode, 2)
        document = json.loads(process.stdout)
        self.assertEqual(
            [row["key"] for row in document["values"]],
            ["image.repository", "image.tag"],
        )
        self.assertEqual(document["unknown"][0]["key"], "unknownKey")
        self.assertIn("replicaCount", {item["key"] for item in document["schema_errors"]})
        self.assertEqual(document["denied_sources"][0]["source"], str(bad_values))

    def test_equivalent_json_reports_are_byte_deterministic(self) -> None:
        first = self.run_cli(str(self.chart), "--output", "json", "--no-redact")
        second = self.run_cli(str(self.chart), "--output", "json", "--no-redact")

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(first.stdout, second.stdout)


if __name__ == "__main__":
    unittest.main()
