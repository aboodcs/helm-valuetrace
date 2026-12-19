"""Pinned real-Helm compatibility matrix for supported root-chart value resolution."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from helm_valuetrace.cli import main


def _configured_binaries() -> dict[str, str]:
    configured = {
        "Helm 3": os.environ.get("HELM3_BIN"),
        "Helm 4": os.environ.get("HELM4_BIN"),
    }
    if not any(configured.values()) and (
        helm_bin := os.environ.get("HELM_BIN") or shutil.which("helm")
    ):
        version = subprocess.run(
            [helm_bin, "version", "--template", "{{.Version}}"],
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
        )
        if version.returncode == 0:
            configured[f"Helm {version.stdout.strip().lstrip('v').split('.', 1)[0]}"] = helm_bin
    return {name: binary for name, binary in configured.items() if binary}


def _helm_environment(workspace: Path) -> dict[str, str]:
    environment = os.environ.copy()
    environment.update(
        {
            "HELM_CONFIG_HOME": str(workspace / "helm-config"),
            "HELM_CACHE_HOME": str(workspace / "helm-cache"),
            "HELM_DATA_HOME": str(workspace / "helm-data"),
            "HOME": str(workspace / "home"),
        }
    )
    return environment


def _write_chart(chart: Path, values: str, schema: str | None = None) -> None:
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: matrix\nversion: 0.1.0\n")
    (chart / "values.yaml").write_text(values)
    if schema is not None:
        (chart / "values.schema.json").write_text(schema)
    (chart / "templates" / "values.yaml").write_text(
        "apiVersion: v1\n"
        "kind: ConfigMap\n"
        "metadata:\n"
        "  name: values\n"
        "data:\n"
        "  values.json: {{ .Values | toJson | quote }}\n"
    )


def _set_path(target: dict, path: list[str | int], value: object) -> None:
    current: object = target
    for index, segment in enumerate(path):
        last = index == len(path) - 1
        next_is_list = not last and isinstance(path[index + 1], int)
        if isinstance(segment, int):
            assert isinstance(current, list)
            while len(current) <= segment:
                current.append(None)
            if last:
                current[segment] = value
            elif current[segment] is None:
                current[segment] = [] if next_is_list else {}
            current = current[segment]
        else:
            assert isinstance(current, dict)
            if last:
                current[segment] = value
            elif segment not in current:
                current[segment] = [] if next_is_list else {}
            current = current[segment]


def _report_values(report: dict) -> dict:
    result: dict = {}
    for row in report["values"]:
        _set_path(result, row["path"], row["value"])
    return result


def _assert_values_match(helm_values: dict, valuetrace_values: dict) -> None:
    """Keep structural comparison separate so a deliberate mismatch is detectable."""
    if valuetrace_values != helm_values:
        raise AssertionError(
            "ValueTrace final values differ from Helm\n"
            f"Helm: {json.dumps(helm_values, sort_keys=True)}\n"
            f"ValueTrace: {json.dumps(valuetrace_values, sort_keys=True)}"
        )


class HelmCompatibilityMatrix(unittest.TestCase):
    """Execute each supported root-chart scenario against every configured pinned Helm binary."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.binaries = _configured_binaries()
        if not cls.binaries:
            raise unittest.SkipTest("requires HELM3_BIN, HELM4_BIN, or HELM_BIN")
        cls.versions = {}
        for name, binary in cls.binaries.items():
            process = subprocess.run(
                [binary, "version", "--template", "{{.Version}}"],
                text=True,
                capture_output=True,
                check=False,
                timeout=10,
            )
            if process.returncode != 0:
                raise RuntimeError(f"{name} version check failed: {process.stderr}")
            cls.versions[name] = process.stdout.strip()

    def _helm_values(self, binary: str, chart: Path, arguments: list[str], workspace: Path) -> dict:
        process = subprocess.run(
            [binary, "template", "matrix", str(chart), *arguments],
            text=True,
            capture_output=True,
            check=False,
            timeout=20,
            env=_helm_environment(workspace),
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        manifest = yaml.safe_load(process.stdout)
        return json.loads(manifest["data"]["values.json"])

    def _valuetrace_values(
        self, binary: str, chart: Path, arguments: list[str], workspace: Path
    ) -> dict:
        stdout, stderr = io.StringIO(), io.StringIO()
        environment = _helm_environment(workspace)
        environment["HELM_BIN"] = binary
        with (
            patch.dict(os.environ, environment, clear=True),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            code = main([str(chart), *arguments, "--no-redact", "-o", "json"])
        self.assertEqual(code, 0, stderr.getvalue())
        return _report_values(json.loads(stdout.getvalue()))

    def _assert_matrix_match(
        self, values: str, arguments: list[str], *, schema: str | None = None
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            chart = workspace / "chart"
            _write_chart(chart, values, schema)
            for name, binary in self.binaries.items():
                with self.subTest(helm=name, version=self.versions[name]):
                    helm_values = self._helm_values(binary, chart, arguments, workspace / name)
                    valuetrace_values = self._valuetrace_values(
                        binary, chart, arguments, workspace / name
                    )
                    _assert_values_match(helm_values, valuetrace_values)

    def test_explicit_major_matches_helm_without_a_configured_binary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            chart = workspace / "chart"
            _write_chart(
                chart,
                "defaultNull: null\nnested:\n  defaultNull: null\n"
                "remove: present\nitems: [null, 1]\nempty: {}\nquoted: stable\n",
            )
            arguments = ["--set", "remove=null", "--set-string", "quoted=001"]
            for name, binary in self.binaries.items():
                with self.subTest(helm=name, version=self.versions[name]):
                    expected = self._helm_values(binary, chart, arguments, workspace / name)
                    major = self.versions[name].lstrip("v").split(".", 1)[0]
                    environment = _helm_environment(workspace / name)
                    environment["HELM_BIN"] = str(workspace / "missing-helm")
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with (
                        patch.dict(os.environ, environment, clear=True),
                        contextlib.redirect_stdout(stdout),
                        contextlib.redirect_stderr(stderr),
                    ):
                        code = main(
                            [
                                str(chart),
                                *arguments,
                                "--helm-major-version",
                                major,
                                "--no-redact",
                                "-o",
                                "json",
                            ]
                        )
                    self.assertEqual(code, 0, stderr.getvalue())
                    _assert_values_match(expected, _report_values(json.loads(stdout.getvalue())))

    def test_values_files_aliases_lists_nulls_and_quoted_scalars(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            chart = workspace / "chart"
            _write_chart(
                chart,
                "base: &base\n"
                "  enabled: true\n"
                "  count: 1\n"
                "service:\n"
                "  <<: *base\n"
                "  port: 80\n"
                "items:\n  - one\n  - two\n"
                "quoted: '001'\n"
                "floating: 1.25\n"
                "emptyString: ''\n"
                "emptyMap: {}\n"
                "emptyList: []\n"
                "special: 'a=b,c\\d'\n"
                "nullable: present\n"
                "defaultNull: null\n",
            )
            first = workspace / "first.yaml"
            second = workspace / "second.yaml"
            first.write_text("service:\n  port: 81\nitems:\n  - three\nnullable: null\n")
            second.write_text("service:\n  count: 2\n")
            arguments = ["-f", str(first), "-f", str(second)]
            for name, binary in self.binaries.items():
                with self.subTest(helm=name, version=self.versions[name]):
                    helm_values = self._helm_values(binary, chart, arguments, workspace / name)
                    valuetrace_values = self._valuetrace_values(
                        binary, chart, arguments, workspace / name
                    )
                    _assert_values_match(helm_values, valuetrace_values)

    def test_all_setters_precedence_and_escaped_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            chart = workspace / "chart"
            _write_chart(chart, "target: default\nitems:\n  - original\n")
            first = workspace / "first.yaml"
            second = workspace / "second.yaml"
            payload = workspace / "payload.txt"
            first.write_text("target: first\nmap:\n  first: true\n")
            second.write_text("target: second\nmap:\n  second: true\n")
            payload.write_text("from-file")
            arguments = [
                "-f",
                str(first),
                "-f",
                str(second),
                "--set-json",
                'target="json",jsonObject={"enabled":true},jsonArray=[1,2]',
                "--set",
                r"target=set,items[0]=indexed,literal\.dot=literal,metadata.labels.app\.kubernetes\.io/name=valuetrace,bracket\[key=value,comma\,key=value,equals\=key=value,slash\\key=value",
                "--set-string",
                "numeric=001,bool=true",
                "--set-file",
                f"fileValue={payload}",
                "--set-literal",
                "target=literal",
            ]
            for name, binary in self.binaries.items():
                with self.subTest(helm=name, version=self.versions[name]):
                    helm_values = self._helm_values(binary, chart, arguments, workspace / name)
                    valuetrace_values = self._valuetrace_values(
                        binary, chart, arguments, workspace / name
                    )
                    _assert_values_match(helm_values, valuetrace_values)

    def test_null_transitions_and_valid_schema_do_not_change_values(self) -> None:
        self._assert_matrix_match(
            "remove: present\nreplace: null\nmap: null\nlist: null\n",
            [
                "--set",
                "remove=null,replace=scalar",
                "--set-json",
                'map={"nested":true},list=[1,2]',
            ],
            schema=json.dumps(
                {
                    "type": "object",
                    "properties": {
                        "replace": {"type": "string"},
                        "map": {"type": "object"},
                        "list": {"type": "array"},
                    },
                }
            ),
        )

    def test_root_chart_archive_matches_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            chart = workspace / "chart"
            _write_chart(chart, "service:\n  port: 80\nitems:\n  - one\n")
            arguments = ["--set", "service.port=81,items[0]=two"]
            for name, binary in self.binaries.items():
                with self.subTest(helm=name, version=self.versions[name]):
                    package = subprocess.run(
                        [binary, "package", str(chart), "--destination", str(workspace)],
                        text=True,
                        capture_output=True,
                        check=False,
                        timeout=20,
                        env=_helm_environment(workspace / name),
                    )
                    self.assertEqual(package.returncode, 0, package.stderr)
                    archive = workspace / "matrix-0.1.0.tgz"
                    directory_values = self._helm_values(binary, chart, arguments, workspace / name)
                    archive_values = self._helm_values(binary, archive, arguments, workspace / name)
                    self.assertEqual(archive_values, directory_values)
                    self.assertEqual(
                        self._valuetrace_values(binary, archive, arguments, workspace / name),
                        directory_values,
                    )

    # Merge note: Line A's test_normal_mode_ignores_dependency_artifacts is not ported.
    # Line B rejects packaged dependency archives in trace (PACKAGED_DEPENDENCIES_UNSUPPORTED,
    # a decompression-bomb safeguard in rendering/inputs.py); that gate is kept.


class HarnessTests(unittest.TestCase):
    def test_structural_comparison_detects_a_known_mismatch(self) -> None:
        with self.assertRaises(AssertionError, msg="harness must not accept divergent values"):
            _assert_values_match({"key": "helm"}, {"key": "valuetrace"})
