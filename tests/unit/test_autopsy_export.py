"""Opt-in reduction recipes disclose private data locally and preserve proof semantics."""

import hashlib
import json
import os
import stat
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from helm_valuetrace.autopsy import AutopsyEngine, Status
from helm_valuetrace.autopsy.models import Outcome
from helm_valuetrace.autopsy.report import report_json
from helm_valuetrace.cli import main
from helm_valuetrace.diagnostics.models import RuleId

from .test_autopsy import FIXTURE, configured, request
from .test_impact import HELM, MAJOR, REAL_HELM


@pytest.fixture(scope="module")
def reduction():
    req = request("before-interacting.yaml", "after-interacting.yaml")
    result = AutopsyEngine().analyze(req)
    assert result.status == Status.MINIMIZED_1MINIMAL and len(result.retained_change_refs) == 2
    return req, result


@REAL_HELM
def test_cli_opt_in_private_reduction_recipe(tmp_path, capsys):
    destination = tmp_path / "private-reduction"
    code = main(
        [
            "autopsy",
            str(FIXTURE),
            "--before-values",
            str(FIXTURE / "before.yaml"),
            "--after-values",
            str(FIXTURE / "after-single.yaml"),
            "--rule",
            "SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH",
            "--helm-major-version",
            str(MAJOR),
            "--export-reduction",
            str(destination),
            "--output",
            "json",
        ]
    )
    assert code == 0
    public = json.loads(capsys.readouterr().out)
    assert public["schema_version"] == "valuetrace.autopsy/v1"
    assert public["private_export"] == {
        "schema_version": "valuetrace.autopsy-export-status/v1",
        "status": "CREATED_PRIVATE_REDUCTION",
    }
    assert str(destination) not in json.dumps(public)
    assert (destination / "retained.values.json").is_file()


def _warning(documents):
    services = [d for d in documents if d and d.get("kind") == "Service"]
    deployments = [d for d in documents if d and d.get("kind") == "Deployment"]
    return any(
        s.get("spec", {}).get("selector")
        and not any(
            s.get("metadata", {}).get("namespace", "default")
            == d.get("metadata", {}).get("namespace", "default")
            and all(
                d["spec"]["template"]["metadata"]["labels"].get(k) == v
                for k, v in s["spec"]["selector"].items()
            )
            for d in deployments
        )
        for s in services
    )


@REAL_HELM
def test_private_export_reproduces_retained_and_every_removal_with_real_helm(tmp_path, reduction):
    from helm_valuetrace.autopsy.export import export_reduction

    req, result = reduction
    before = {
        p: hashlib.sha256(p.read_bytes()).hexdigest() for p in FIXTURE.rglob("*") if p.is_file()
    }
    destination = tmp_path / "export"
    export_reduction(result, destination, req)
    assert stat.S_IMODE(destination.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in destination.iterdir())
    index = json.loads((destination / "index.json").read_text())
    assert index["schema_version"] == "valuetrace.autopsy-export/v1"
    assert index["counts"]["eliminated_changes"] == result.original_change_count - 2
    assert {tuple(c["path"]) for c in index["retained_changes"]} == {
        ("flags", "first"),
        ("flags", "second"),
    }
    assert index["proof"]["one_minimal"] is True
    recipes = [(index["reproduction"]["helm_template_argv"], True)] + [
        (check["helm_template_argv"], False) for check in index["proof"]["removals"]
    ]
    for argv, expected in recipes:
        assert argv[0] == str(Path(HELM).resolve()) and "template" in argv
        assert "--dry-run=client" in argv
        for _ in range(2):
            observed = subprocess.run(argv, capture_output=True, timeout=10, check=True)
            assert _warning(list(yaml.safe_load_all(observed.stdout))) == expected
    assert (destination / "evidence.json").read_bytes() == report_json(result) + b"\n"
    assert before == {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in before}


@REAL_HELM
def test_default_reports_do_not_disclose_private_change_or_source(tmp_path):
    req = configured(tmp_path, {}, {"serviceTarget": "PRIVATE_EXPORT_SECRET_CANARY"})
    result = AutopsyEngine().analyze(req)
    assert result.one_minimal
    payload = report_json(result)
    assert b"PRIVATE_EXPORT_SECRET_CANARY" not in payload and str(tmp_path).encode() not in payload
    assert "private_export" not in json.loads(payload)


@REAL_HELM
def test_environment_export_keeps_sensitive_data_private_until_explicit_request(tmp_path):
    from helm_valuetrace.autopsy.export import export_reduction

    canary = "PRIVATE_ENV_REFRESH_EXPORT_CANARY"
    req = configured(tmp_path, {}, {"configText": canary}, rule=RuleId.ENV_REFRESH)
    result = AutopsyEngine().analyze(req)
    assert result.one_minimal and canary.encode() not in report_json(result)
    export_reduction(result, tmp_path / "export", req)
    index = json.loads((tmp_path / "export/index.json").read_text())
    assert index["selected_regression"]["rule_id"] == RuleId.ENV_REFRESH.value
    assert index["retained_changes"][0]["path"] == ["configText"]
    assert index["retained_changes"][0]["after"] == canary
    observed = subprocess.run(
        index["reproduction"]["helm_template_argv"], capture_output=True, timeout=10, check=True
    )
    assert canary.encode() in observed.stdout
    assert len(index["proof"]["removals"]) == 1


def test_public_export_status_cannot_disclose_arbitrary_input(reduction):
    with pytest.raises(ValueError, match="INVALID_PRIVATE_EXPORT_STATUS"):
        report_json(reduction[1], private_export="SECRET_INJECTED_STATUS")


@REAL_HELM
@pytest.mark.parametrize("unsafe", ["existing", "symlink-parent", "dotdot", "inside-chart"])
def test_export_refuses_unsafe_destinations(tmp_path, reduction, unsafe):
    from helm_valuetrace.autopsy.export import ExportFailure, export_reduction

    req, result = reduction
    destination = tmp_path / "export"
    if unsafe == "existing":
        destination.mkdir()
        (destination / "keep").write_text("untouched")
    elif unsafe == "symlink-parent":
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "link"
        link.symlink_to(real, target_is_directory=True)
        destination = link / "export"
    elif unsafe == "dotdot":
        destination = tmp_path / "a/../export"
    else:
        destination = FIXTURE / "never-created-export"
    with pytest.raises(ExportFailure, match="AUTOPSY_EXPORT_FAILED_DETAILS_WITHHELD"):
        export_reduction(result, destination, req)
    assert not (FIXTURE / "never-created-export").exists()
    if unsafe == "existing":
        assert (destination / "keep").read_text() == "untouched"


@REAL_HELM
@pytest.mark.parametrize("mutation", ["unproven", "missing-removal", "wrong-outcome", "duplicate"])
def test_export_never_promotes_incomplete_or_inconsistent_proofs(tmp_path, reduction, mutation):
    from helm_valuetrace.autopsy.export import ExportFailure, export_reduction

    req, result = reduction
    if mutation == "unproven":
        result = replace(result, one_minimal=False, status=Status.REDUCED_NOT_PROVEN_MINIMAL)
    elif mutation == "missing-removal":
        result = replace(result, removal_evaluation_refs=())
    elif mutation == "wrong-outcome":
        ref = result.removal_evaluation_refs[0]
        result = replace(
            result,
            evaluations=tuple(
                replace(e, outcome=Outcome.INCONCLUSIVE) if e.id == ref else e
                for e in result.evaluations
            ),
        )
    else:
        result = replace(result, retained_change_refs=result.retained_change_refs * 2)
    with pytest.raises(ExportFailure):
        export_reduction(result, tmp_path / "export", req)
    assert not (tmp_path / "export").exists()


@REAL_HELM
@pytest.mark.parametrize("failure", [OSError, KeyboardInterrupt])
def test_interrupted_export_removes_published_and_pending_files(
    tmp_path, reduction, monkeypatch, failure
):
    from helm_valuetrace.autopsy.export import ExportFailure, export_reduction

    req, result = reduction
    original = os.link
    calls = 0

    def interrupted(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise failure("PRIVATE_EXPORT_INTERRUPT_CANARY")
        return original(*args, **kwargs)

    monkeypatch.setattr(os, "link", interrupted)
    with pytest.raises(ExportFailure if failure is OSError else KeyboardInterrupt):
        export_reduction(result, tmp_path / "export", req)
    assert calls == 2 and not (tmp_path / "export").exists()
