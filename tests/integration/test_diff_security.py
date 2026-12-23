"""Hostile local Diff inputs and public output boundaries."""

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
CANARY = "CANARY_HOSTILE_1ad04b765ea2"


@pytest.fixture
def chart(tmp_path):
    path = tmp_path / "chart"
    path.mkdir()
    (path / "Chart.yaml").write_text("apiVersion: v2\nname: hostile\nversion: 0.1.0\n")
    (path / "values.yaml").write_text("replicas: 1\noptional: null\nsettings: {}\n")
    return path


def invoke(chart, *extra):
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), PATH="")
    env.pop("HELM_BIN", None)
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "helm_valuetrace.cli",
            "diff",
            "--before-chart",
            str(chart),
            "--after-chart",
            str(chart),
            "--helm-major-version",
            "3",
            *extra,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
        env=env,
    )


@pytest.mark.parametrize(
    "payload",
    [
        f"password: [{CANARY}",
        json.dumps([CANARY]),
        json.dumps(CANARY),
        f"data: &cycle [{CANARY}, *cycle]\n",
        f"data: !!python/object/apply:os.system [{CANARY}]\n",
        "key: " + "[" * 70 + f'"{CANARY}"' + "]" * 70,
        f"? [{CANARY}]\n: {CANARY}\n",
        f"data: .nan\npassword: {CANARY}\n",
        "".join(
            f"layer{i}: &a{i} [" + ",".join([f"*a{i - 1}"] * 10) + "]\n"
            if i
            else f"layer0: &a0 [{CANARY}]\n"
            for i in range(7)
        ),
    ],
)
def test_hostile_yaml_json_and_alias_inputs_are_value_free_errors(chart, tmp_path, payload):
    values = tmp_path / f"{CANARY}.yaml"
    values.write_text(payload)
    completed = invoke(chart, "--after-values", str(values), "--fail-on-changes", "-o", "json")
    assert completed.returncode == 1
    assert completed.stdout == ""
    assert "AFTER: configuration input is invalid" in completed.stderr
    assert CANARY not in completed.stderr


@pytest.mark.parametrize(
    "extra",
    [
        ("--after-set", CANARY),
        ("--after-set", f"items[-1]={CANARY}"),
        ("--after-set", f"items[100000000]={CANARY}"),
        ("--after-set-json", f'data={{"password":"{CANARY}"'),
        ("--after-set-file", f"password=/missing/{CANARY}"),
        ("--path", f"{CANARY}["),
        ("--path", CANARY),
        ("--redact-path", f"{CANARY}["),
        ("--unsupported", CANARY),
    ],
)
def test_setters_paths_missing_files_and_arguments_do_not_leak(chart, extra):
    completed = invoke(chart, *extra, "--fail-on-changes")
    assert completed.returncode == 1
    assert CANARY not in completed.stdout + completed.stderr


def test_missing_values_file_names_only_its_path_and_side(chart):
    # B8: a missing values file is named, with its side; it was "details omitted". A path
    # the user typed is not a secret, and a missing file has no content to leak.
    completed = invoke(chart, "--after-values", f"/missing/{CANARY}", "--fail-on-changes")
    assert completed.returncode == 1 and completed.stdout == ""
    assert completed.stderr == (
        f"Error: AFTER: values file not found: /missing/{CANARY} (--after-values)\n"
    )


@pytest.mark.parametrize("output", ["table", "json", "yaml"])
@pytest.mark.parametrize("filtered", [False, True])
def test_overwritten_secrets_aliases_paths_sources_and_diagnostics_are_safe(
    chart,
    tmp_path,
    output,
    filtered,
):
    old, new, historical = CANARY + "_OLD", CANARY + "_NEW", CANARY + "_HISTORY"
    (chart / "values.yaml").write_text(yaml.safe_dump({"password": historical, "items": []}))
    before = tmp_path / f"before-{historical}.yaml"
    after = tmp_path / f"after-{historical}.yaml"
    before.write_text(f"password: {old}\nitems: &shared\n  - token: {old}\ncopy: *shared\n")
    after.write_text(f"password: {new}\nitems: &shared\n  - token: {new}\ncopy: *shared\n")
    extra = [
        "--before-values",
        str(before),
        "--after-values",
        str(after),
        "-o",
        output,
        "--fail-on-changes",
    ]
    if filtered:
        extra.extend(("--path", "items[0].token"))
    completed = invoke(chart, *extra)
    assert completed.returncode == 5
    assert all(
        secret not in completed.stdout + completed.stderr for secret in (old, new, historical)
    )
    assert "<redacted>" in completed.stdout
    if output != "table":
        doc = json.loads(completed.stdout) if output == "json" else yaml.safe_load(completed.stdout)
        assert doc["summary"]["changed_paths"] == (1 if filtered else 3)
        assert all("MODIFIED" in entry["changes"] for entry in doc["changes"])
        assert all(entry["before"]["winning_source"]["redacted"] for entry in doc["changes"])


def test_unicode_controls_escaped_paths_and_duplicate_filters_are_deterministic(chart):
    changes = {
        "literal.dot": "new",
        "literal": {"dot": "nested"},
        "日本語🔥": "مرحبا",
        "terminal\x1b[31m": "control\x1b[0m",
        "items": [True, {"port": 443}],
    }
    setter = json.dumps(changes, ensure_ascii=False)
    extra = (
        "--after-set-json",
        "config=" + setter,
        "--path",
        r"config.literal\.dot",
        "--path",
        r"config.literal\.dot",
        "--path",
        "config.items[1].port",
    )
    first = invoke(chart, *extra, "-o", "json", "--fail-on-changes")
    second = invoke(chart, *extra, "-o", "yaml", "--fail-on-changes")
    assert first.returncode == second.returncode == 5
    doc = json.loads(first.stdout)
    assert doc == yaml.safe_load(second.stdout)
    assert {tuple(entry["path"]) for entry in doc["changes"]} == {
        ("config", "literal.dot"),
        ("config", "items"),
    }
    assert first.stdout == invoke(chart, *extra, "-o", "json", "--fail-on-changes").stdout
    table = invoke(chart, "--after-set-json", "config=" + setter)
    assert table.returncode == 0 and "\x1b" not in table.stdout
    assert "\\x1b" in table.stdout or "\\u001b" in table.stdout


def test_explicit_source_root_rejects_values_symlink_escape(chart, tmp_path):
    outside = tmp_path / f"{CANARY}.yaml"
    outside.write_text(f"password: {CANARY}\n")
    link = chart / "link.yaml"
    link.symlink_to(outside)
    completed = invoke(chart, "--after-values", str(link), "--after-source-root", str(chart))
    assert completed.returncode == 1
    assert CANARY not in completed.stdout + completed.stderr


@pytest.mark.parametrize(
    "kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, "traversal", "absolute", "corrupt"]
)
def test_archives_never_write_outside_extraction_or_echo_attacker_metadata(chart, tmp_path, kind):
    archive = tmp_path / f"{CANARY}.tgz"
    marker = tmp_path / f"outside-{CANARY}"
    if kind == "corrupt":
        archive.write_bytes(CANARY.encode())
    else:
        with tarfile.open(archive, "w:gz") as stream:
            entry = tarfile.TarInfo(
                "../" + marker.name
                if kind == "traversal"
                else str(marker)
                if kind == "absolute"
                else f"chart/{CANARY}",
            )
            if isinstance(kind, bytes):
                entry.type = kind
                entry.linkname = str(marker)
                stream.addfile(entry)
            else:
                entry.size = len(CANARY)
                stream.addfile(entry, io.BytesIO(CANARY.encode()))
    completed = invoke(chart, "--after-chart", str(archive), "--fail-on-changes")
    assert completed.returncode == 3
    assert completed.stdout == "" and CANARY not in completed.stderr
    assert not marker.exists()


def test_help_never_repeats_supplied_secret_arguments(chart):
    completed = invoke(chart, "--after-set", f"password={CANARY}", "--help")
    assert completed.returncode == 0
    assert CANARY not in completed.stdout + completed.stderr


def test_large_secret_cli_reports_are_small_and_safe(chart, tmp_path):
    secret = CANARY + "x" * (1024 * 1024)
    values = tmp_path / "large.yaml"
    values.write_text("password: " + secret + "\nreplicas: 2\n")
    completed = invoke(chart, "--after-values", str(values), "-o", "json", "--fail-on-changes")
    assert completed.returncode == 5
    assert CANARY not in completed.stdout + completed.stderr
    assert len(completed.stdout) < 10_000
    assert json.loads(completed.stdout)["summary"]["changed_paths"] == 2


@pytest.mark.parametrize("output", ["table", "json", "yaml"])
def test_numeric_secret_copies_are_masked_in_all_cli_formats(chart, output):
    secret = 927481763201
    (chart / "values.yaml").write_text(
        (ROOT / "tests/fixtures/diff-security/numeric-secret-copy.yaml").read_text()
    )
    completed = invoke(chart, "--after-set", "public_copy=0,items[0].copied=0", "-o", output)
    assert completed.returncode == 0
    assert str(secret) not in completed.stdout + completed.stderr
    if output != "table":
        doc = json.loads(completed.stdout) if output == "json" else yaml.safe_load(completed.stdout)
        entry = next(item for item in doc["changes"] if item["key"] == "public_copy")
        assert entry["before"]["value"] == "<redacted>"
        assert entry["before"]["value_type"] == "integer"
        assert "MODIFIED" in entry["changes"]
