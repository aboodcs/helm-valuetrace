"""Classification corpus for the deliberately conservative static scanner."""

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

CORPUS = Path(__file__).parent.parent / "fixtures" / "offline-charts" / "static-analysis-corpus"


def _run(*args: str) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = main([str(CORPUS), *args])
    return code, stdout.getvalue(), stderr.getvalue()


class StaticAnalysisCorpusTests(unittest.TestCase):
    def test_supported_direct_references_and_locations(self) -> None:
        locations = find_value_reference_locations(CORPUS)

        self.assertEqual(
            locations["foo"],
            [("templates/actions.yaml", line) for line in range(1, 6)]
            + [("templates/context.yaml", 2), ("templates/context.yaml", 3)],
        )
        self.assertEqual(locations["yamlAction"], [("templates/comments.yaml", 5)])
        self.assertEqual(locations["blockAction"], [("templates/scalars.yaml", 6)])
        self.assertEqual(
            locations["service"],
            [("templates/context.yaml", 5), ("templates/includes.yaml", 4)],
        )
        self.assertEqual(locations["global.foo"], [("templates/context.yaml", 7)])
        self.assertEqual(locations["items"], [("templates/context.yaml", 9)])
        self.assertEqual(locations["helperFoo"], [("templates/helpers.tpl", 1)])
        self.assertEqual(locations["helperBar"], [("templates/helpers.tpl", 2)])
        self.assertEqual(locations["helperOther"], [("templates/helpers-other.tpl", 1)])
        self.assertEqual(locations["template"], [("templates/tpl.yaml", 1)])

    def test_comments_and_plain_scalar_text_are_correctly_ignored(self) -> None:
        references = find_value_references(CORPUS)

        self.assertNotIn("bar", references)
        self.assertNotIn("port", references)
        self.assertNotIn("name", references)
        self.assertNotIn("block", references)
        self.assertNotIn("folded", references)

    def test_dynamic_expressions_are_root_evidence_not_fabricated_paths(self) -> None:
        locations = find_value_reference_locations(CORPUS)

        self.assertEqual(
            locations[""],
            [
                ("templates/dynamic.yaml", 1),
                ("templates/dynamic.yaml", 2),
                ("templates/dynamic.yaml", 3),
                ("templates/dynamic.yaml", 4),
            ],
        )
        self.assertEqual(locations["key"], [("templates/dynamic.yaml", 2)])
        self.assertNotIn("service.port", locations)

    def test_json_yaml_parity_and_determinism(self) -> None:
        first = _run("--template-analysis", "--output", "json", "--no-redact")
        second = _run("--template-analysis", "--output", "json", "--no-redact")
        yaml_result = _run("--template-analysis", "--output", "yaml", "--no-redact")

        self.assertEqual(first[0], 0, first[2])
        self.assertEqual(second[0], 0, second[2])
        self.assertEqual(yaml_result[0], 0, yaml_result[2])
        self.assertEqual(first[1], second[1])
        self.assertEqual(json.loads(first[1]), yaml.safe_load(yaml_result[1]))

    def test_path_filter_does_not_filter_global_template_diagnostics(self) -> None:
        code, raw, stderr = _run(
            "--template-analysis", "--path", "foo", "--output", "json", "--no-redact"
        )

        self.assertEqual(code, 0, stderr)
        document = json.loads(raw)
        self.assertEqual(document["selected_paths"], ["foo"])
        paths = {finding.get("path") for finding in document["template_diagnostics"]["findings"]}
        self.assertIn("helperFoo", paths)
        self.assertIn("global.foo", paths)


if __name__ == "__main__":
    unittest.main()
