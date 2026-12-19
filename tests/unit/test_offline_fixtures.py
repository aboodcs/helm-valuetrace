"""Dependency-free upstream-inspired charts for offline regression coverage."""

from __future__ import annotations

import contextlib
import io
import json
import unittest
from pathlib import Path

import yaml

from helm_valuetrace.analysis.templates import (
    find_value_reference_locations,
    find_value_references,
)
from helm_valuetrace.cli import main

FIXTURES = Path(__file__).parent.parent / "fixtures" / "offline-charts"


def _run(chart: Path, *args: str) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = main([str(chart), *args])
    return code, stdout.getvalue(), stderr.getvalue()


class OfflineFixtureTests(unittest.TestCase):
    def test_static_reference_patterns_are_small_and_explicit(self) -> None:
        expected = {
            "basic-values": {"image.repository", "image.tag", "service.port"},
            "helpers": {"nameOverride", "labels"},
            "context-variables": {"", "config", "image.tag", "items", "service.port"},
            "comments": {"inline", "mixed", "real"},
            "complex-values": {"falseValue", "list", "map.nested", "zeroValue"},
        }

        for name, paths in expected.items():
            with self.subTest(fixture=name):
                self.assertEqual(set(find_value_references(FIXTURES / name)), paths)

    def test_comment_fixture_omits_plain_yaml_text_and_preserves_action_lines(self) -> None:
        locations = find_value_reference_locations(FIXTURES / "comments")

        self.assertEqual(
            locations,
            {
                "real": [("templates/comments.yaml", 5), ("templates/comments.yaml", 16)],
                "inline": [("templates/comments.yaml", 7)],
                "mixed": [("templates/comments.yaml", 15)],
            },
        )

    def test_basic_fixture_structured_output_is_deterministic_and_parity_preserving(self) -> None:
        chart = FIXTURES / "basic-values"
        args = ("--template-analysis", "--output", "json", "--no-redact")
        first = _run(chart, *args)
        second = _run(chart, *args)
        yaml_result = _run(chart, "--template-analysis", "--output", "yaml", "--no-redact")

        self.assertEqual(first[0], 0, first[2])
        self.assertEqual(second[0], 0, second[2])
        self.assertEqual(yaml_result[0], 0, yaml_result[2])
        self.assertEqual(first[1], second[1])
        self.assertEqual(json.loads(first[1]), yaml.safe_load(yaml_result[1]))
        findings = json.loads(first[1])["template_diagnostics"]["findings"]
        self.assertEqual(
            findings[0]["locations"],
            [{"template": "templates/configmap.yaml", "line": 4}],
        )
        self.assertIn("unused", [item.get("path") for item in findings])

    def test_complex_fixture_preserves_values_and_analysis_is_opt_in(self) -> None:
        chart = FIXTURES / "complex-values"
        for major in ("3", "4"):
            with self.subTest(major=major):
                code, raw, stderr = _run(
                    chart, "--helm-major-version", major, "--output", "json", "--no-redact"
                )

                self.assertEqual(code, 0, stderr)
                document = json.loads(raw)
                self.assertNotIn("template_diagnostics", document)
                values = {row["key"]: row["value"] for row in document["values"]}
                if major == "3":
                    self.assertIsNone(values["nullable"])
                else:
                    self.assertNotIn("nullable", values)
                self.assertEqual(values["emptyMap"], {})
                self.assertEqual(values["emptyList"], [])
                self.assertIs(values["falseValue"], False)
                self.assertEqual(values["zeroValue"], 0)
                # Merge: Line A's display key r"special\.key" relies on global path_text
                # escaping, which stays Line B's; the same row is found by its path.
                by_path = {tuple(row["path"]): row["value"] for row in document["values"]}
                self.assertEqual(by_path[("special.key",)], "literal")


if __name__ == "__main__":
    unittest.main()
