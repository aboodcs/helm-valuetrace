"""Explicit local reduction recipes. Private values never enter default reports."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from helm_valuetrace.private_export import write_private_export
from helm_valuetrace.rendering.contracts import render_context
from helm_valuetrace.rendering.semantic import canonical
from helm_valuetrace.whynot.candidates import safe_path

from .changes import overlay, scalar
from .models import Outcome, Phase, Status
from .report import RULE_LABELS, report_json

_MAX_BYTES = 256 * 1024


class ExportFailure(Exception):
    def __init__(self):
        super().__init__("AUTOPSY_EXPORT_FAILED_DETAILS_WITHHELD")


def _proof(result, request):
    if (
        result.status != Status.MINIMIZED_1MINIMAL
        or not all(
            (
                result.baseline_validated,
                result.after_validated,
                result.full_set_reproduced,
                result.independently_validated,
                result.one_minimal,
            )
        )
        or result.rule != request.rule
        or result.target is None
        or not 0 < len(result.retained_change_refs) <= len(result.changes) <= 16
        or result.original_change_count != len(result.changes)
        or len(set(result.retained_change_refs)) != len(result.retained_change_refs)
    ):
        raise ExportFailure
    changes = {c.id: c for c in result.changes}
    if (
        len(changes) != len(result.changes)
        or not set(result.retained_change_refs) <= changes.keys()
    ):
        raise ExportFailure
    for change in result.changes:
        if (
            not re.fullmatch(r"change-[0-9]{6}", change.id)
            or not safe_path(change.path)
            or len(change.before_json) + len(change.after_json) > _MAX_BYTES
            or not scalar(json.loads(change.before_json))
            or not scalar(json.loads(change.after_json))
        ):
            raise ExportFailure
    evaluations = {e.id: e for e in result.evaluations}
    verified = evaluations[result.independent_evaluation_ref]
    retained = set(result.retained_change_refs)
    if (
        len(evaluations) != len(result.evaluations)
        or verified.phase != Phase.VERIFY
        or verified.outcome != Outcome.REPRODUCES
        or set(verified.change_refs) != retained
        or not verified.baseline_control_ref
        or len(result.removal_evaluation_refs) != len(retained)
        or not result.observations
        or any(
            o.context_json != canonical(render_context(request.impact.render))
            for o in result.observations
        )
    ):
        raise ExportFailure
    removals = {}
    for ref in result.removal_evaluation_refs:
        evaluation = evaluations[ref]
        removed = retained - set(evaluation.change_refs)
        if (
            evaluation.outcome != Outcome.DOES_NOT_REPRODUCE
            or len(removed) != 1
            or set(evaluation.change_refs) != retained - removed
            or evaluation.phase not in (Phase.REMOVAL, Phase.EMPTY)
            or (evaluation.phase == Phase.EMPTY and len(retained) != 1)
            or (evaluation.phase == Phase.REMOVAL and not evaluation.baseline_control_ref)
        ):
            raise ExportFailure
        removals[removed.pop()] = evaluation
    if set(removals) != retained:
        raise ExportFailure
    return changes, verified, removals


def export_reduction(result, destination: Path, request) -> None:
    """Export only a proven reduction, its removal recipes and confidential explanation.

    No experiment is executed here. Original chart/BEFORE files are referenced,
    not bundled. Their continued identity and the trusted Helm version are replay
    prerequisites. The public engine/report contracts and algorithm are unchanged.
    """
    try:
        changes, verified, removals = _proof(result, request)
        render = request.impact.render
        executable = shutil.which(render.helm_executable)
        if executable is None:
            raise ExportFailure
        base = [
            str(Path(executable).resolve()),
            "template",
            render.release_name,
            str(render.chart.absolute()),
            "--namespace",
            render.namespace,
            "--kube-version",
            render.kube_version,
            "--dry-run=client",
            "--include-crds",
            "--skip-schema-validation",
        ]
        for api in render.api_versions:
            base.extend(("--api-versions", api))
        if render.is_upgrade:
            base.append("--is-upgrade")
        for path in request.impact.before_values:
            base.extend(("-f", str(path.absolute())))
        directory = destination.absolute()
        retained = tuple(
            i for i, c in enumerate(result.changes) if c.id in result.retained_change_refs
        )
        payloads = [("retained.values.json", canonical(overlay(result.changes, retained)) + b"\n")]
        proof_removals = []
        for ref in result.retained_change_refs:
            filename = f"without-{ref}.values.json"
            indices = tuple(i for i in retained if result.changes[i].id != ref)
            payloads.append((filename, canonical(overlay(result.changes, indices)) + b"\n"))
            proof_removals.append(
                {
                    "removed_change_ref": ref,
                    "evaluation_ref": removals[ref].id,
                    "outcome": removals[ref].outcome.value,
                    "overlay_file": filename,
                    "helm_template_argv": [*base, "-f", str(directory / filename)],
                }
            )
        payloads.append(("evidence.json", report_json(result) + b"\n"))
        index = {
            "schema_version": "valuetrace.autopsy-export/v1",
            "status": result.status.value,
            "selected_regression": {
                "rule_id": result.rule.value,
                "label": RULE_LABELS[result.rule.value],
                "resources": [
                    {"group": r.group, "kind": r.kind, "namespace": r.namespace, "name": r.name}
                    for r in result.target.resources
                ],
            },
            "counts": {
                "original_changes": result.original_change_count,
                "retained_changes": len(retained),
                "eliminated_changes": result.original_change_count - len(retained),
                "render_calls": result.render_calls,
            },
            "retained_changes": [
                {
                    "id": ref,
                    "path": list(changes[ref].path),
                    "before": json.loads(changes[ref].before_json),
                    "after": json.loads(changes[ref].after_json),
                }
                for ref in result.retained_change_refs
            ],
            "proof": {
                "one_minimal": True,
                "independent_evaluation_ref": verified.id,
                "independent_observation_refs": list(verified.observation_refs),
                "baseline_control_ref": verified.baseline_control_ref,
                "removals": proof_removals,
                "explanation": "The retained subset independently reproduced the selected warning; "
                "every single retained-change removal reliably did not in the recorded controls. "
                "This is not global minimality, uniqueness or live root cause.",
            },
            "reproduction": {
                "overlay_file": "retained.values.json",
                "helm_template_argv": [*base, "-f", str(directory / "retained.values.json")],
                "observed_helm_version": result.observations[0].helm_version,
                "context": json.loads(result.observations[0].context_json),
                "inputs_bundled": False,
                "instructions": "Preserve the original chart, ordered BEFORE files and trusted "
                "Helm version. Apply this overlay last to BEFORE, never to AFTER. Commands are "
                "argument arrays for local rendering, not shell scripts or deployments. Changed "
                "inputs invalidate the earlier proof; re-run the selected diagnostic on replay.",
            },
            "evidence_file": "evidence.json",
            "confidentiality": "Explicit private export contains values, local input paths and "
            "resource names. Rendered output can contain secrets. "
            "Keep all files local and private.",
            "limitations": list(result.limitations),
        }
        payloads.append(
            (
                "index.json",
                json.dumps(
                    index, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False
                ).encode("ascii")
                + b"\n",
            )
        )
        write_private_export(
            destination,
            payloads,
            render.chart,
            (*request.impact.before_values, *request.impact.after_values),
            max_bytes=_MAX_BYTES,
        )
    except Exception:
        raise ExportFailure from None
