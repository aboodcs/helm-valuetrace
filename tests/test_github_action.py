from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from github_action import run


class GitHubActionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.temp.name)
        self.chart = self.workspace / "chart"
        self.chart.mkdir()
        (self.chart / "Chart.yaml").write_text("apiVersion: v2\nname: sample\nversion: 0.1.0\n")
        (self.chart / "values.yaml").write_text("image:\n  tag: v1\n")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def environment(self, **values: str) -> dict[str, str]:
        result = {
            "GITHUB_WORKSPACE": str(self.workspace),
            "RUNNER_TEMP": str(self.workspace),
            "INPUT_CHART": "chart",
            "INPUT_VALUES": "",
            "INPUT_SET": "",
            "INPUT_POLICY": "",
            "INPUT_HELM_MAJOR_VERSION": "",
            "INPUT_FAIL_ON_VIOLATION": "true",
            "INPUT_POST_COMMENT": "false",
        }
        result.update(values)
        return result

    def test_paths_cannot_escape_workspace(self) -> None:
        with patch.dict(os.environ, self.environment(), clear=False), self.assertRaises(ValueError):
            run._workspace_path("../outside", required=True)

    def test_policy_file_maps_only_to_existing_cli_flags(self) -> None:
        policy = self.workspace / "policy.yaml"
        policy.write_text("deny_sources: ['*debug*']\nstrict_unknown: true\n")
        with patch.dict(os.environ, self.environment(INPUT_POLICY="policy.yaml"), clear=False):
            self.assertEqual(run._policy_args(), ["--deny-source", "*debug*", "--strict-unknown"])
        policy.write_text("arbitrary_shell: nope\n")
        with (
            patch.dict(os.environ, self.environment(INPUT_POLICY="policy.yaml"), clear=False),
            self.assertRaises(ValueError),
        ):
            run._policy_args()

    def test_action_uses_argv_json_output_and_preserves_native_failure(self) -> None:
        output_path = self.workspace / "output.txt"
        report = {"values": [{"key": "image.tag", "value": "v2", "source": "values.yaml:1"}]}
        completed = subprocess.CompletedProcess(
            args=[], returncode=2, stdout=json.dumps(report), stderr="policy failed"
        )
        with (
            patch.dict(
                os.environ,
                self.environment(GITHUB_OUTPUT=str(output_path)),
                clear=False,
            ),
            patch.object(run.subprocess, "run", return_value=completed) as execute,
        ):
            self.assertEqual(run.main(), 2)
        command = execute.call_args.args[0]
        self.assertIsInstance(command, list)
        self.assertIn("--output", command)
        self.assertIn("json", command)
        self.assertNotIn("shell", execute.call_args.kwargs)
        self.assertIn("exit-code=2", output_path.read_text())

    def test_comment_is_marker_owned_and_redacted_report_remains_safe(self) -> None:
        body = run._report_markdown(
            {"values": [{"key": "apiToken", "value": "<redacted>", "source": "values.yaml:1"}]},
            0,
        )
        self.assertTrue(body.startswith(run.MARKER))
        self.assertIn("<redacted>", body)
        self.assertNotIn("github-token", body)

    def test_advisory_mode_suppresses_only_validation_exit_and_preserves_native_output(
        self,
    ) -> None:
        for advisory in (False, True):
            for native_code in range(5):
                with self.subTest(advisory=advisory, native_code=native_code):
                    output_path = self.workspace / "output.txt"
                    output_path.write_text("")
                    report = {"values": [], "denied_sources": []}
                    completed = subprocess.CompletedProcess(
                        args=[], returncode=native_code, stdout=json.dumps(report), stderr=""
                    )
                    stdout = io.StringIO()
                    with (
                        patch.dict(
                            os.environ,
                            self.environment(
                                INPUT_FAIL_ON_VIOLATION="false" if advisory else "true",
                                GITHUB_OUTPUT=str(output_path),
                            ),
                        ),
                        patch.object(run.subprocess, "run", return_value=completed),
                        contextlib.redirect_stdout(stdout),
                    ):
                        code = run.main()
                    self.assertEqual(code, 0 if advisory and native_code == 2 else native_code)
                    self.assertIn(f"exit-code={native_code}\n", output_path.read_text())
                    self.assertEqual(
                        json.loads((self.workspace / "valuetrace-report.json").read_text()), report
                    )

    def test_explicit_helm_major_is_validated_and_forwarded_as_argv(self) -> None:
        for major in ("3", "4"):
            with self.subTest(major=major):
                completed = subprocess.CompletedProcess(
                    args=[], returncode=0, stdout="{}", stderr=""
                )
                with (
                    patch.dict(os.environ, self.environment(INPUT_HELM_MAJOR_VERSION=major)),
                    patch.object(run.subprocess, "run", return_value=completed) as execute,
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    self.assertEqual(run.main(), 0)
                command = execute.call_args.args[0]
                index = command.index("--helm-major-version")
                self.assertEqual(command[index + 1], major)

    def test_invalid_configuration_fails_before_analysis_in_advisory_mode(self) -> None:
        for name, value in (
            ("INPUT_HELM_MAJOR_VERSION", "4; FAKE_SECRET"),
            ("INPUT_FAIL_ON_VIOLATION", "FAKE_SECRET"),
            ("INPUT_POST_COMMENT", "FAKE_SECRET"),
        ):
            with self.subTest(name=name):
                stderr = io.StringIO()
                environment = self.environment(INPUT_FAIL_ON_VIOLATION="false")
                environment[name] = value
                with (
                    patch.dict(os.environ, environment),
                    patch.object(run.subprocess, "run") as execute,
                    contextlib.redirect_stderr(stderr),
                ):
                    self.assertEqual(run.main(), 1)
                execute.assert_not_called()
                self.assertNotIn("FAKE_SECRET", stderr.getvalue())

    def test_real_cli_advisory_chart_and_policy_failures_are_distinct(self) -> None:
        root = Path(__file__).resolve().parents[1]
        policy = self.workspace / "policy.yaml"
        policy.write_text("strict_unknown: true\n")
        malformed_values = self.workspace / "bad.yaml"
        malformed_values.write_text("replicas: [\n")
        cases = (
            ({}, 0, 0),
            ({"INPUT_POLICY": "policy.yaml", "INPUT_SET": "unknown=1"}, 2, 0),
            ({"INPUT_VALUES": "bad.yaml"}, 1, 1),
            ({"INPUT_SET": "broken[=1"}, 1, 1),
        )
        for inputs, native_code, action_code in cases:
            with self.subTest(inputs=inputs):
                environment = os.environ.copy()
                environment.update(
                    self.environment(
                        INPUT_FAIL_ON_VIOLATION="false",
                        INPUT_HELM_MAJOR_VERSION="4",
                        PYTHONPATH=str(root / "src"),
                        GITHUB_OUTPUT=str(self.workspace / "output.txt"),
                        **inputs,
                    )
                )
                result = subprocess.run(
                    [sys.executable, str(root / "github_action/run.py")],
                    env=environment,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=20,
                )
                self.assertEqual(result.returncode, action_code, result.stderr)
                self.assertIn(
                    f"exit-code={native_code}\n", (self.workspace / "output.txt").read_text()
                )

        (self.chart / "Chart.yaml").write_text("apiVersion: v2\n")
        result = subprocess.run(
            [sys.executable, str(root / "github_action/run.py")],
            env=environment | {"INPUT_SET": "", "INPUT_POLICY": "", "INPUT_VALUES": ""},
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("Malformed Chart.yaml", result.stderr)

    def test_real_cli_version_selection_is_offline_and_keeps_reports_redacted(self) -> None:
        root = Path(__file__).resolve().parents[1]
        (self.chart / "values.yaml").write_text("nullable: null\napiToken: FAKE_API_TOKEN_CANARY\n")
        for major in ("", "3", "4"):
            with self.subTest(major=major):
                environment = os.environ.copy()
                environment.update(
                    self.environment(
                        INPUT_HELM_MAJOR_VERSION=major,
                        HELM_BIN=str(self.workspace / "missing-helm") if major else "",
                        PATH="",
                        PYTHONPATH=str(root / "src"),
                        INPUT_GITHUB_TOKEN="FAKE_GITHUB_TOKEN_CANARY",
                    )
                )
                result = subprocess.run(
                    [sys.executable, str(root / "github_action/run.py")],
                    env=environment,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=20,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                document = json.loads(result.stdout)
                values = {row["key"]: row["value"] for row in document["values"]}
                if major == "4":
                    self.assertNotIn("nullable", values)
                else:
                    self.assertIsNone(values["nullable"])
                self.assertEqual(values["apiToken"], "<redacted>")
                artifact = (self.workspace / "valuetrace-report.json").read_text()
                self.assertEqual(json.loads(artifact), document)
                for canary in ("FAKE_API_TOKEN_CANARY", "FAKE_GITHUB_TOKEN_CANARY"):
                    self.assertNotIn(canary, result.stdout + result.stderr + artifact)
