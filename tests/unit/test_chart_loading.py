"""Helm directory/archive selection, separate from values coalescing/provenance."""

import json
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest
import yaml

from helm_valuetrace.cli import main
from helm_valuetrace.impact import Classification, ImpactEngine, ImpactRequest
from helm_valuetrace.rendering import ExecutionLimits, RenderRequest
from helm_valuetrace.rendering.inputs import capture_inputs

from .test_impact import HELM, MAJOR, REAL_HELM


def chart(tmp_path, *, dependency=False, ignore="values.yaml\n", stem="worker"):
    root = tmp_path / "chart"
    (root / "templates").mkdir(parents=True)
    meta = {"apiVersion": "v2", "name": "parent", "version": "1.0.0"}
    if dependency:
        meta["dependencies"] = [{"name": stem, "version": "1.0.0"}]
        child = root / "charts" / stem
        (child / "templates").mkdir(parents=True)
        (child / "Chart.yaml").write_text(
            yaml.safe_dump({"apiVersion": "v2", "name": stem, "version": "1.0.0"})
        )
        (child / "values.yaml").write_text("first: phantom\n")
        (child / "templates/config.yaml").write_text(
            "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: child}\ndata:\n"
            '  first: {{ .Values.first | default "missing" | quote }}\n'
        )
        defaults = {stem: {}, "second": "old"}
        template = '  second: {{ .Values.second | default "missing" | quote }}\n'
    else:
        defaults = {"first": "phantom", "second": "old"}
        template = (
            '  first: {{ .Values.first | default "missing" | quote }}\n'
            '  second: {{ .Values.second | default "missing" | quote }}\n'
        )
    (root / "Chart.yaml").write_text(yaml.safe_dump(meta))
    (root / "values.yaml").write_text(yaml.safe_dump(defaults, sort_keys=False))
    (root / "templates/config.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: parent}\ndata:\n" + template
    )
    if ignore is not None:
        (root / ".helmignore").write_text(ignore)
    return root


def overlay(tmp_path, data, name="after.yaml"):
    p = tmp_path / name
    p.write_text(yaml.safe_dump(data, sort_keys=False))
    return p


def helm_values(root, tmp_path, files=(), archive=False, extra=()):
    observer = tmp_path / "observer"
    shutil.copytree(root, observer)
    (observer / "templates/observer.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: observer}\n"
        "data:\n  effective: {{ toJson .Values | quote }}\n"
    )
    selected = observer
    if archive:
        selected = tmp_path / "chart.tgz"
        with tarfile.open(selected, "w:gz") as t:
            t.add(observer, arcname="parent")
    p = subprocess.run(
        [
            HELM,
            "template",
            "valuetrace-check",
            str(selected),
            "--dry-run=client",
            *[a for f in files for a in ("-f", str(f))],
            *extra,
        ],
        capture_output=True,
        check=True,
        timeout=10,
    )
    doc = next(d for d in yaml.safe_load_all(p.stdout) if d and d["metadata"]["name"] == "observer")
    return json.loads(doc["data"]["effective"])


def flat(v, prefix=()):
    if isinstance(v, dict) and v:
        return {p: x for k, child in v.items() for p, x in flat(child, (*prefix, k)).items()}
    return {prefix: v} if prefix else {}


@REAL_HELM
@pytest.mark.parametrize("dependency", [False, True])
def test_ignored_defaults_two_changes_not_singleton_verified(tmp_path, dependency):
    root = chart(
        tmp_path,
        dependency=dependency,
        ignore="charts/worker/values.yaml\n" if dependency else "values.yaml\n",
    )
    after = overlay(
        tmp_path,
        {"worker": {"first": "phantom"}, "second": "new"}
        if dependency
        else {"first": "phantom", "second": "new"},
    )
    expected_before = helm_values(root, tmp_path / "before")
    expected_after = helm_values(root, tmp_path / "after", (after,))
    result = ImpactEngine().analyze(
        ImpactRequest(
            RenderRequest(root, helm_executable=HELM),
            MAJOR,
            after_values=(after,),
            samples=2,
            local_dependencies=dependency,
        )
    )
    assert result.complete
    assert json.loads(result.before_values_json) == expected_before
    assert json.loads(result.after_values_json) == expected_after
    assert len(result.graph.values) == 2
    assert result.classification == Classification.ASSOCIATED
    assert not any(e.kind.value == "VALUE_IMPACT_VERIFIED" for e in result.graph.edges)


@REAL_HELM
@pytest.mark.parametrize(
    "ignore",
    ["values.yaml\n", "/values.yaml\n", "value?.yaml\n", "[v]alues.yaml\n", "!*\nvalues.yaml\n"],
)
def test_trace_implicit_selection_matches_helm_not_physical_default(tmp_path, capsys, ignore):
    root = chart(tmp_path, ignore=ignore)
    expected = helm_values(root, tmp_path / "oracle")
    assert main([str(root), "-o", "json", "--no-redact"]) == 0
    rows = json.loads(capsys.readouterr().out)["values"]
    assert {tuple(r["path"]): r["value"] for r in rows} == flat(expected)
    assert not any(r["source_type"] == "default" for r in rows)


@REAL_HELM
def test_explicit_ignored_file_keeps_file_provenance_and_precedence(tmp_path, capsys):
    root = chart(tmp_path)
    original = root / "values.yaml"
    second = overlay(tmp_path, {"second": "user"}, "second.yaml")
    expected = helm_values(root, tmp_path / "oracle", (original, second))
    assert main([str(root), "-f", str(original), "-f", str(second), "-o", "json"]) == 0
    rows = json.loads(capsys.readouterr().out)["values"]
    assert {tuple(r["path"]): r["value"] for r in rows} == flat(expected)
    first = next(r for r in rows if r["key"] == "first")
    assert first["source_type"] == "values-file" and len(first["assignments"]) == 1
    assert first["source"] == str(original) + ":1"


@REAL_HELM
def test_real_single_change_remains_verified_with_accurate_before(tmp_path):
    root = chart(tmp_path)
    after = overlay(tmp_path, {"second": "changed"})
    result = ImpactEngine().analyze(
        ImpactRequest(
            RenderRequest(root, helm_executable=HELM),
            MAJOR,
            after_values=(after,),
            samples=2,
        )
    )
    assert result.complete and result.classification == Classification.VERIFIED
    assert json.loads(result.before_values_json) == helm_values(root, tmp_path / "oracle")
    assert len(result.graph.values) == 1


@REAL_HELM
def test_archive_does_not_apply_directory_ignore_rules(tmp_path, capsys):
    root = chart(tmp_path)
    expected = helm_values(root, tmp_path / "oracle", archive=True)
    archive = tmp_path / "raw.tgz"
    with tarfile.open(archive, "w:gz") as t:
        t.add(root, arcname="parent")
    assert main([str(archive), "-o", "json"]) == 0
    rows = json.loads(capsys.readouterr().out)["values"]
    assert {tuple(r["path"]): r["value"] for r in rows} == flat(expected)


def test_ignored_large_file_is_not_opened_or_charged(tmp_path, monkeypatch):
    root = chart(tmp_path, ignore="private/\n")
    private = root / "private"
    private.mkdir()
    with (private / "large").open("wb") as f:
        f.truncate(64 * 1024 * 1024)
    from helm_valuetrace.rendering.inputs import InputSnapshot

    real = InputSnapshot.read
    opened = []

    def track(self, fd):
        opened.append(str(Path(f"/proc/self/fd/{fd}").readlink()))
        return real(self, fd)

    monkeypatch.setattr(InputSnapshot, "read", track)
    with capture_inputs(root, ((),), ExecutionLimits(max_input_bytes=4096)) as inputs:
        assert not (inputs.chart / "private").exists()
    assert not any("/private/" in p for p in opened)


@REAL_HELM
@pytest.mark.parametrize("child_rule", ["values.yaml\n", "[broken\n", "!Chart.yaml\n"])
def test_child_ignore_file_is_not_reapplied_during_parent_load(tmp_path, capsys, child_rule):
    root = chart(tmp_path, dependency=True, ignore="")
    (root / "charts/worker/.helmignore").write_text(child_rule)
    expected = helm_values(root, tmp_path / "oracle")
    assert main([str(root), "--local-dependencies", "--no-redact", "-o", "json"]) == 0
    rows = json.loads(capsys.readouterr().out)["values"]
    assert {tuple(r["path"]): r["value"] for r in rows} == flat(expected)


@REAL_HELM
def test_hidden_dependency_scope_omitted_but_parent_prov_bytes_preserved(tmp_path):
    root = chart(tmp_path, ignore=None)
    child = root / "charts/_shadow"
    child.mkdir(parents=True)
    (child / "Chart.yaml").write_text("apiVersion: v2\nname: _shadow\nversion: 1.0.0\n")
    (child / "values.yaml").write_text("ghost: phantom\n")
    (child / "proof.prov").write_text("visible-to-parent")
    (root / "values.yaml").write_text("_shadow: {}\nsecond: old\n")
    (root / "templates/config.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: parent}\ndata:\n"
        '  first: {{ .Values._shadow.ghost | default "missing" | quote }}\n'
        "  second: {{ .Values.second | quote }}\n"
        '  proof: {{ .Files.Get "charts/_shadow/proof.prov" | quote }}\n'
    )
    after = overlay(tmp_path, {"_shadow": {"ghost": "phantom"}, "second": "new"})
    result = ImpactEngine().analyze(
        ImpactRequest(
            RenderRequest(root, helm_executable=HELM),
            MAJOR,
            after_values=(after,),
            samples=2,
            local_dependencies=True,
        )
    )
    assert result.complete and result.classification == Classification.ASSOCIATED
    assert len(result.graph.values) == 2
    assert json.loads(result.before_values_json) == helm_values(root, tmp_path / "before")
    assert json.loads(result.after_values_json) == helm_values(root, tmp_path / "after", (after,))
    for observation in result.observations:
        body = json.loads(observation.resources[0].manifest_json)
        assert body["data"]["proof"] == "visible-to-parent"


@REAL_HELM
def test_explicit_multidocument_and_cli_remain_independent_of_ignored_defaults(tmp_path, capsys):
    root = chart(tmp_path)
    file = tmp_path / "layers.yaml"
    file.write_text("nested: {a: 1, b: 2}\n---\nnested: {a: 3}\n")
    expected = helm_values(root, tmp_path / "oracle", (file,), extra=("--set-string", "first=cli"))
    assert main([str(root), "-f", str(file), "--set-string", "first=cli", "-o", "json"]) == 0
    rows = json.loads(capsys.readouterr().out)["values"]
    assert {tuple(r["path"]): r["value"] for r in rows} == flat(expected)
    assert next(r for r in rows if r["key"] == "first")["source_type"] == "set-string"


@REAL_HELM
def test_ignored_templates_do_not_manufacture_an_effect(tmp_path):
    root = chart(tmp_path, ignore="templates/\n")
    after = overlay(tmp_path, {"second": "new"})
    for files in ((), ("-f", str(after))):
        h = subprocess.run(
            [HELM, "template", "test", str(root), *files],
            check=True,
            capture_output=True,
            timeout=10,
        )
        assert not h.stdout.strip()
    result = ImpactEngine().analyze(
        ImpactRequest(
            RenderRequest(root, helm_executable=HELM),
            MAJOR,
            after_values=(after,),
            samples=2,
        )
    )
    assert result.complete and not result.manifest_difference_observed
    assert result.classification == Classification.ASSOCIATED


@REAL_HELM
@pytest.mark.parametrize("rule", ["**\n", "[broken\n"])
def test_invalid_ignore_is_explicit_and_content_free(tmp_path, capsys, rule):
    root = chart(tmp_path, ignore=rule)
    h = subprocess.run([HELM, "template", "test", str(root)], capture_output=True, timeout=10)
    assert h.returncode != 0
    assert main([str(root), "-o", "json"]) == 3
    captured = capsys.readouterr()
    assert "INVALID_HELMIGNORE_PATTERN" in captured.err and not captured.out
    result = ImpactEngine().analyze(ImpactRequest(RenderRequest(root), MAJOR, samples=2))
    assert not result.complete and not result.observations and not result.graph.values


@REAL_HELM
def test_ignored_metadata_is_not_parsed(tmp_path, capsys):
    root = chart(tmp_path, ignore="Chart.yaml\n")
    (root / "Chart.yaml").write_text("PRIVATE_METADATA_CANARY: [\n")
    assert main([str(root), "-o", "json"]) == 3
    captured = capsys.readouterr()
    assert "Chart.yaml not found" in captured.err and "PRIVATE_METADATA_CANARY" not in captured.err


@REAL_HELM
def test_raw_archive_invalid_ignore_remains_inert(tmp_path, capsys):
    root = chart(tmp_path, ignore="**\n")
    expected = helm_values(root, tmp_path / "oracle", archive=True)
    archive = tmp_path / "raw.tgz"
    with tarfile.open(archive, "w:gz") as t:
        t.add(root, arcname="parent")
    assert main([str(archive), "-o", "json"]) == 0
    rows = json.loads(capsys.readouterr().out)["values"]
    assert {tuple(r["path"]): r["value"] for r in rows} == flat(expected)
