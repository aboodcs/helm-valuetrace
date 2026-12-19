"""Real offline processes, Helm major semantics, plugin dispatch, and archive safety."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def fixture_chart(tmp_path):
    chart = tmp_path / "chart"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: diff-cli\nversion: 0.1.0\n")
    (chart / "values.yaml").write_text(
        "replicas: 1\noptional: null\nitems:\n  - name: worker\n    token: DEFAULT_CANARY_6ab62\n"
    )
    (chart / "templates" / "dump.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: values\ndata:\n"
        "  values.json: {{ .Values | toJson | quote }}\n"
    )
    (chart / "old.yaml").write_text(
        "replicas: 2\nitems:\n  - name: worker\n    token: OLD_CANARY_283d9\n"
    )
    (chart / "new.yaml").write_text(
        "replicas: 3\noptional: configured\nitems:\n  - name: worker\n    token: NEW_CANARY_01c25\n"
    )
    return chart


def environment(tmp_path):
    env = dict(os.environ)
    env.pop("HELM_BIN", None)
    env["PYTHONPATH"] = str(ROOT / "src")
    env.update(
        {
            "HELM_CONFIG_HOME": str(tmp_path / "helm-config"),
            "HELM_CACHE_HOME": str(tmp_path / "helm-cache"),
            "HELM_DATA_HOME": str(tmp_path / "helm-data"),
            "HELM_PLUGINS": str(tmp_path / "plugins"),
        }
    )
    return env


def process(arguments, env, cwd=ROOT):
    return subprocess.run(
        [sys.executable, "-m", "helm_valuetrace.cli", *arguments],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def options(before, after):
    return ["diff", "--before-chart", str(before), "--after-chart", str(after)]


@pytest.mark.parametrize("major,variable", [(3, "HELM3_BIN"), (4, "HELM4_BIN")])
def test_real_cli_detects_invoking_version_and_matches_helm_inputs(
    fixture_chart, tmp_path, major, variable
):
    binary = os.environ.get(variable)
    if not binary:
        pytest.skip(f"requires locally configured {variable}")
    env = environment(tmp_path)
    env["HELM_BIN"] = binary
    cli = process(
        [
            *options(fixture_chart, fixture_chart),
            "--before-values",
            str(fixture_chart / "old.yaml"),
            "--after-values",
            str(fixture_chart / "new.yaml"),
            "--fail-on-changes",
            "-o",
            "json",
        ],
        env,
    )
    assert cli.returncode == 5, cli.stderr
    report = json.loads(cli.stdout)
    assert (
        report["metadata"]["before_helm_major_version"]
        == report["metadata"]["after_helm_major_version"]
        == major
    )
    entries = {entry["key"]: entry for entry in report["changes"]}
    assert entries["items"]["before"]["value"] == [{"name": "worker", "token": "<redacted>"}]
    for label, filename in (("before", "old.yaml"), ("after", "new.yaml")):
        helm = subprocess.run(
            [binary, "template", "diff", str(fixture_chart), "-f", str(fixture_chart / filename)],
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        )
        values = json.loads(yaml.safe_load(helm.stdout)["data"]["values.json"])
        assert entries["replicas"][label]["value"] == values["replicas"]
        assert entries["optional"][label]["present"] == ("optional" in values)
    assert entries["optional"]["changes"] == (
        ["MODIFIED", "TYPE_CHANGED", "WINNING_SOURCE_CHANGED", "CONTRIBUTING_SOURCES_CHANGED"]
        if major == 3
        else ["ADDED"]
    )
    for canary in ("DEFAULT_CANARY_6ab62", "OLD_CANARY_283d9", "NEW_CANARY_01c25"):
        assert canary not in cli.stdout + cli.stderr


@pytest.mark.parametrize("major,variable", [(3, "HELM3_BIN"), (4, "HELM4_BIN")])
def test_real_plugin_dispatch_detection_and_explicit_override(
    fixture_chart, tmp_path, major, variable
):
    binary = os.environ.get(variable)
    if not binary:
        pytest.skip(f"requires locally configured {variable}")
    env = environment(tmp_path)
    plugins = Path(env["HELM_PLUGINS"])
    plugins.mkdir()
    (plugins / "valuetrace").symlink_to(ROOT, target_is_directory=True)
    for extra, expected in (
        ([], major),
        (["--helm-major-version", "3"], 3),
        (["--before-helm-major-version", "3", "--after-helm-major-version", "4"], None),
    ):
        completed = subprocess.run(
            [binary, "valuetrace", *options(fixture_chart, fixture_chart), *extra, "-o", "json"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert completed.returncode == 0, completed.stderr
        report = json.loads(completed.stdout)
        if expected is not None:
            assert (
                report["metadata"]["before_helm_major_version"]
                == report["metadata"]["after_helm_major_version"]
                == expected
            )
            assert report["changes"] == []
        else:
            assert report["metadata"]["before_helm_major_version"] == 3
            assert report["metadata"]["after_helm_major_version"] == 4
            assert report["changes"][0]["changes"] == ["REMOVED"]
    changed = subprocess.run(
        [
            binary,
            "valuetrace",
            *options(fixture_chart, fixture_chart),
            "--after-set",
            "replicas=3",
            "--fail-on-changes",
            "-o",
            "json",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert changed.returncode == 5, changed.stderr
    assert json.loads(changed.stdout)["summary"]["changed_paths"] == 1


@pytest.mark.parametrize("major", [3, 4])
def test_standalone_explicit_selection_works_with_no_helm_executable(
    fixture_chart, tmp_path, major
):
    env = environment(tmp_path)
    env["PATH"] = ""
    env["HELM_BIN"] = "/CANARY_MISSING/helm"
    cli = process(
        [*options(fixture_chart, fixture_chart), "--helm-major-version", str(major), "-o", "yaml"],
        env,
    )
    assert cli.returncode == 0 and cli.stderr == ""
    assert yaml.safe_load(cli.stdout)["metadata"]["before_helm_major_version"] == major


def archive(path, chart):
    with tarfile.open(path, "w:gz") as stream:
        stream.add(chart, arcname="packaged-chart")


def test_archives_are_compared_without_extraction_path_source_noise(fixture_chart, tmp_path):
    before_archive, after_archive = tmp_path / "old.tgz", tmp_path / "new.tgz"
    archive(before_archive, fixture_chart)
    archive(after_archive, fixture_chart)
    env = environment(tmp_path)
    cli = process(
        [
            *options(before_archive, after_archive),
            "--helm-major-version",
            "3",
            "-o",
            "json",
            "--fail-on-changes",
        ],
        env,
    )
    assert cli.returncode == 0, cli.stderr
    report = json.loads(cli.stdout)
    assert report["changes"] == []
    assert "helm-valuetrace-" not in cli.stdout
    mixed = process(
        [*options(fixture_chart, before_archive), "--helm-major-version", "3", "-o", "json"], env
    )
    assert mixed.returncode == 0 and json.loads(mixed.stdout)["changes"] == []
    bare_archive = tmp_path / "diff"
    archive(bare_archive, fixture_chart)
    # Merge: B-style dispatch makes bare "diff" the subcommand; an archive named diff uses ./diff.
    legacy = process(["./diff", "--helm-major-version", "3", "-o", "json"], env, cwd=tmp_path)
    assert legacy.returncode == 0, legacy.stderr
    assert "values" in json.loads(legacy.stdout)


@pytest.mark.parametrize("side", ["before", "after"])
@pytest.mark.parametrize(
    "kind,expected",
    [
        ("directory", 1),
        ("metadata", 3),
        ("missing-metadata", 3),
        ("corrupt-archive", 3),
        ("traversal", 3),
        ("symlink", 3),
    ],
)
def test_chart_and_archive_errors_keep_exit_contract_and_do_not_echo_payload(
    fixture_chart, tmp_path, side, kind, expected
):
    invalid = tmp_path / "CANARY_PATH"
    if kind == "metadata":
        invalid.mkdir()
        (invalid / "Chart.yaml").write_text("name: [CANARY_CONTENT\n")
    elif kind == "missing-metadata":
        invalid.mkdir()
    elif kind == "corrupt-archive":
        invalid = invalid.with_suffix(".tgz")
        invalid.write_bytes(b"CANARY_CONTENT")
    elif kind in ("traversal", "symlink"):
        invalid = invalid.with_suffix(".tgz")
        with tarfile.open(invalid, "w:gz") as stream:
            member = tarfile.TarInfo(
                "../CANARY_CONTENT" if kind == "traversal" else "packaged-chart/CANARY_CONTENT"
            )
            if kind == "symlink":
                member.type, member.linkname = tarfile.SYMTYPE, "/CANARY_TARGET"
                stream.addfile(member)
            else:
                member.size = 1
                stream.addfile(member, io.BytesIO(b"x"))
    before, after = (invalid, fixture_chart) if side == "before" else (fixture_chart, invalid)
    cli = process(
        [*options(before, after), "--helm-major-version", "3", "--fail-on-changes", "-o", "json"],
        environment(tmp_path),
    )
    assert cli.returncode == expected and cli.stdout == ""
    assert side.upper() in cli.stderr
    assert "CANARY" not in cli.stderr
    assert not (tmp_path / "CANARY_CONTENT").exists()


def test_experimental_local_subcharts_reuse_existing_dependency_pipeline(fixture_chart, tmp_path):
    child = fixture_chart / "charts" / "worker"
    child.mkdir(parents=True)
    (child / "Chart.yaml").write_text("apiVersion: v2\nname: worker\nversion: 0.1.0\n")
    (child / "values.yaml").write_text("port: 80\n")
    env = environment(tmp_path)
    cli = process(
        [
            *options(fixture_chart, fixture_chart),
            "--after-set",
            "worker.port=443",
            "--experimental-subcharts",
            "--helm-major-version",
            "3",
            "--path",
            "worker",
            "-o",
            "json",
        ],
        env,
    )
    assert cli.returncode == 0, cli.stderr
    report = json.loads(cli.stdout)
    assert report["changes"][0]["key"] == "worker.port"
    assert (
        report["changes"][0]["before"]["winning_source"]["source"]
        == "chart/charts/worker/values.yaml"
    )
    assert report["diagnostics"]["before"]["subcharts"] == 1
    assert cli.stderr == ""  # the option changes nothing any more


def test_diff_includes_subcharts_without_any_option(fixture_chart, tmp_path):
    """Same scope as the main command; the old option is accepted and changes nothing."""
    child = fixture_chart / "charts" / "worker"
    child.mkdir(parents=True)
    (child / "Chart.yaml").write_text("apiVersion: v2\nname: worker\nversion: 0.1.0\n")
    (child / "values.yaml").write_text("port: 80\n")
    arguments = [
        *options(fixture_chart, fixture_chart),
        *("--after-set", "worker.port=443", "--helm-major-version", "3", "-o", "json"),
    ]
    plain = process(arguments, environment(tmp_path))
    flagged = process([*arguments, "--experimental-subcharts"], environment(tmp_path))
    assert plain.returncode == 0, plain.stderr
    report = json.loads(plain.stdout)
    change = next(c for c in report["changes"] if c["key"] == "worker.port")
    assert change["before"]["winning_source"]["source"] == "chart/charts/worker/values.yaml"
    assert report["diagnostics"]["before"]["subcharts"] == 1
    assert (flagged.stdout, flagged.stderr) == (plain.stdout, plain.stderr)


def test_a_chart_with_missing_dependencies_says_how_to_see_the_problem(fixture_chart, tmp_path):
    with (fixture_chart / "Chart.yaml").open("a") as stream:
        stream.write(
            "dependencies:\n  - {name: redis, version: 1.x, repository: https://example.com}\n"
        )
    env = environment(tmp_path)
    cli = process([*options(fixture_chart, fixture_chart), "--helm-major-version", "3"], env)
    assert cli.returncode == 3
    assert "BEFORE" in cli.stderr and "run helm-valuetrace on this side's chart" in cli.stderr
    alone = process([str(fixture_chart), "--helm-major-version", "3"], env)
    assert alone.returncode == 3 and "helm dependency update" in alone.stderr


def test_set_file_secret_does_not_escape_any_real_process_format(fixture_chart, tmp_path):
    old, new = tmp_path / "old.txt", tmp_path / "new.txt"
    old.write_text("FILE_CANARY_38497")
    new.write_text("FILE_CANARY_52866")
    env = environment(tmp_path)
    for output in ("table", "json", "yaml"):
        cli = process(
            [
                *options(fixture_chart, fixture_chart),
                "--helm-major-version",
                "3",
                "--before-set-file",
                f"password={old}",
                "--after-set-file",
                f"password={new}",
                "-o",
                output,
            ],
            env,
        )
        assert cli.returncode == 0, cli.stderr
        assert "FILE_CANARY" not in cli.stdout + cli.stderr
        assert "<redacted>" in cli.stdout
