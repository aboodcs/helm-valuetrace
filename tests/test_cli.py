from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helm_valuetrace import __version__

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class CliTests(unittest.TestCase):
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
            "replicaCount: 1\nimage:\n  repository: nginx\n  tag: stable\n",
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

    def test_help_is_complete_and_uses_valuetrace_branding(self) -> None:
        process = self.run_cli("--help")

        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertIn("usage: helm valuetrace CHART [options]", process.stdout)
        self.assertIn("Required argument", process.stdout)
        self.assertIn("Value sources", process.stdout)
        self.assertIn("Validation", process.stdout)
        self.assertIn("--deny-source PATTERN", process.stdout)
        self.assertIn("Output", process.stdout)
        self.assertIn("VALUE PRECEDENCE", process.stdout)
        self.assertIn("EXIT CODES", process.stdout)
        self.assertNotIn("helm values-source", process.stdout)

    def test_version_uses_product_name(self) -> None:
        process = self.run_cli("--version")

        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(process.stdout.strip(), f"Helm ValueTrace {__version__}")

    def test_json_output_contains_final_source(self) -> None:
        process = self.run_cli(
            str(self.chart),
            "-f",
            str(self.development),
            "-f",
            str(self.production),
            "--set",
            "image.tag=manual",
            "-o",
            "json",
        )

        self.assertEqual(process.returncode, 0, process.stderr)
        document = json.loads(process.stdout)
        image_tag = next(item for item in document["values"] if item["key"] == "image.tag")
        self.assertEqual(image_tag["value"], "manual")
        self.assertEqual(image_tag["source"], "--set[1]")
        self.assertEqual(len(image_tag["assignments"]), 4)

    def test_strict_unknown_returns_status_two(self) -> None:
        process = self.run_cli(
            str(self.chart),
            "-f",
            str(self.typo),
            "--strict-unknown",
        )

        self.assertEqual(process.returncode, 2)
        self.assertIn("image.repostory", process.stderr)
        self.assertIn("image.repository", process.stderr)

    def test_structured_output_keeps_warnings_on_standard_error(self) -> None:
        process = self.run_cli(
            str(self.chart),
            "-f",
            str(self.typo),
            "--strict-unknown",
            "--output",
            "json",
        )

        self.assertEqual(process.returncode, 2)
        document = json.loads(process.stdout)
        self.assertEqual(document["unknown"][0]["key"], "image.repostory")
        self.assertIn("WARNINGS", process.stderr)
        self.assertIn("image.repository", process.stderr)

    def test_deny_source_blocks_a_matching_values_file(self) -> None:
        process = self.run_cli(
            str(self.chart),
            "-f",
            str(self.production),
            "-f",
            str(self.local_debug),
            "--deny-source",
            "values-local-debug.yaml",
            "--only-overridden",
        )

        self.assertEqual(process.returncode, 2)
        self.assertIn("1 denied source", process.stdout)
        self.assertIn("Denied source", process.stderr)
        self.assertIn(str(self.local_debug), process.stderr)
        self.assertIn("values-local-debug.yaml", process.stderr)

    def test_deny_source_supports_globs_and_structured_output(self) -> None:
        process = self.run_cli(
            str(self.chart),
            "-f",
            str(self.local_debug),
            "--deny-source",
            "*secrets*",
            "--deny-source",
            "*local-debug*",
            "--output",
            "json",
        )

        self.assertEqual(process.returncode, 2)
        document = json.loads(process.stdout)
        self.assertEqual(
            document["denied_sources"],
            [
                {
                    "source": str(self.local_debug),
                    "pattern": "*local-debug*",
                }
            ],
        )
        self.assertIn("WARNINGS", process.stderr)

    def test_deny_source_checks_every_supplied_file_not_only_the_winner(self) -> None:
        process = self.run_cli(
            str(self.chart),
            "-f",
            str(self.local_debug),
            "-f",
            str(self.production),
            "--deny-source",
            "values-local-debug.yaml",
            "--output",
            "json",
        )

        self.assertEqual(process.returncode, 2)
        document = json.loads(process.stdout)
        image_tag = next(item for item in document["values"] if item["key"] == "image.tag")
        self.assertEqual(image_tag["value"], "production")
        self.assertEqual(len(document["denied_sources"]), 1)

    def test_deny_source_allows_nonmatching_values_files(self) -> None:
        process = self.run_cli(
            str(self.chart),
            "-f",
            str(self.production),
            "--deny-source",
            "*local-debug*",
            "--output",
            "json",
        )

        self.assertEqual(process.returncode, 0, process.stderr)
        document = json.loads(process.stdout)
        self.assertEqual(document["denied_sources"], [])
        self.assertEqual(process.stderr, "")

    def test_deny_source_rejects_an_empty_pattern(self) -> None:
        process = self.run_cli(
            str(self.chart),
            "--deny-source",
            "",
        )

        self.assertEqual(process.returncode, 1)
        self.assertIn("--deny-source PATTERN must not be empty", process.stderr)

    def test_reference_comparison_reports_unknown_and_missing_keys(self) -> None:
        process = self.run_cli(
            str(self.reference_chart),
            "--reference-values",
            str(self.reference),
            "-f",
            str(self.actual),
            "--strict-reference",
            "-o",
            "json",
        )

        self.assertEqual(process.returncode, 2)
        document = json.loads(process.stdout)
        unknown = {item["key"] for item in document["unknown"]}
        missing = {item["key"] for item in document["missing"]}
        self.assertEqual(unknown, {"service.targetPort"})
        self.assertEqual(missing, {"service.port"})

    def test_strict_reference_requires_a_reference_file(self) -> None:
        process = self.run_cli(str(self.chart), "--strict-reference")

        self.assertEqual(process.returncode, 1)
        self.assertIn(
            "--strict-reference requires --reference-values FILE",
            process.stderr,
        )

    def test_missing_chart_returns_status_one_without_traceback(self) -> None:
        process = self.run_cli(str(self.workspace / "missing-chart"))

        self.assertEqual(process.returncode, 1)
        self.assertIn("Chart directory not found", process.stderr)
        self.assertNotIn("Traceback", process.stderr)

    def test_missing_required_chart_is_a_usage_error_with_status_one(self) -> None:
        process = self.run_cli()

        self.assertEqual(process.returncode, 1)
        self.assertIn("arguments are required: CHART", process.stderr)
        self.assertNotIn("Traceback", process.stderr)

    def test_invalid_output_format_is_a_usage_error_with_status_one(self) -> None:
        process = self.run_cli(str(self.chart), "--output", "xml")

        self.assertEqual(process.returncode, 1)
        self.assertIn("invalid choice", process.stderr)
        self.assertNotIn("Traceback", process.stderr)

    def test_missing_chart_yaml_returns_status_three(self) -> None:
        empty_dir = self.workspace / "empty-chart"
        empty_dir.mkdir()
        process = self.run_cli(str(empty_dir))

        self.assertEqual(process.returncode, 3)
        self.assertIn("Chart.yaml not found in", process.stderr)
        self.assertNotIn("Traceback", process.stderr)

    def test_cli_flexible_option_placement(self) -> None:
        proc1 = self.run_cli(str(self.chart), "-f", str(self.production), "explain", "image.tag")
        self.assertEqual(proc1.returncode, 0, proc1.stderr)
        self.assertIn("production", proc1.stdout)

        proc2 = self.run_cli(str(self.chart), "--set", "replicaCount=99", "explain", "replicaCount")
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertIn("99", proc2.stdout)

        proc3 = self.run_cli(str(self.chart), "--output", "json", "explain", "replicaCount")
        self.assertEqual(proc3.returncode, 0, proc3.stderr)
        doc = json.loads(proc3.stdout)
        self.assertEqual(doc["key"], "replicaCount")

        proc4 = self.run_cli("-o", "json", str(self.chart))
        self.assertEqual(proc4.returncode, 0, proc4.stderr)
        doc4 = json.loads(proc4.stdout)
        self.assertIn("values", doc4)


if __name__ == "__main__":
    unittest.main()


def test_values_folder_is_named_as_a_folder(tmp_path, capsys):
    # C9: -f DIRECTORY said "Unsafe or changing local input".
    from helm_valuetrace.cli import main

    chart = tmp_path / "c"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    assert main([str(chart), "-f", str(chart / "templates")]) == 1
    err = capsys.readouterr().err
    assert f"{chart / 'templates'} is a folder; -f needs a values file" in err
    assert "Unsafe" not in err


def test_table_never_shortens_key_names_and_wide_shows_values(tmp_path, capsys):
    # C3: names were cut at 46 characters; values only with --wide.
    from helm_valuetrace.cli import main

    chart = tmp_path / "c"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    long_key = "controller.admissionWebhooks.patchWebhookJob.securityContext.allowPrivilege"
    parts = long_key.split(".")
    text = "".join(f"{'  ' * i}{part}:\n" for i, part in enumerate(parts[:-1]))
    text += f"{'  ' * (len(parts) - 1)}{parts[-1]}: false\nshort: {'v' * 80}\n"
    (chart / "values.yaml").write_text(text)
    assert main([str(chart)]) == 0
    out = capsys.readouterr().out
    assert long_key in out and "v" * 80 not in out
    assert main([str(chart), "--wide"]) == 0
    out = capsys.readouterr().out
    assert long_key in out and "v" * 80 in out
