"""Explicit bounded confidential report, with no values, paths or actual identities."""

import json

from helm_valuetrace.rendering.contracts import RenderFailure

from .models import LIMITATIONS, SCHEMA_VERSION, AutopsyResult, Outcome, Phase

RULE_LABELS = {
    "ENV_CONFIG_CHANGE_WITHOUT_POD_TEMPLATE_UPDATE": "Environment configuration refresh risk",
    "SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH": "Service selector mismatch",
}


def safe_report(result: AutopsyResult) -> dict:
    before_refs = tuple(o.id for o in result.observations if o.phase == "before")
    evaluations = []
    for evaluation in result.evaluations:
        aliases = {
            **{f"before-{i + 1:06d}": ref for i, ref in enumerate(before_refs)},
            **{f"after-{i + 1:06d}": ref for i, ref in enumerate(evaluation.observation_refs)},
        }
        fields = evaluation.impact.graph.fields if evaluation.impact else ()
        evaluations.append(
            {
                "id": evaluation.id,
                "phase": evaluation.phase.value,
                "change_refs": list(evaluation.change_refs),
                "outcome": evaluation.outcome.value,
                "observation_refs": list(evaluation.observation_refs),
                "baseline_control_ref": evaluation.baseline_control_ref,
                "impact_evidence": [
                    {
                        "id": record.id,
                        "kind": record.kind.value,
                        "observation_refs": [aliases[ref] for ref in record.observation_refs],
                    }
                    for record in evaluation.impact.graph.evidence
                ]
                if evaluation.impact
                else [],
                "semantic_field_change_count": len(fields),
                "semantic_field_change_refs": [f.id for f in fields[:64]],
                "field_reference_display_complete": len(fields) <= 64,
                "diagnostics": [d.value for d in evaluation.diagnostics],
            }
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "status": result.status.value,
        "selected_regression": {
            "rule_id": result.rule.value,
            "label": RULE_LABELS[result.rule.value],
            "target_ref": "target-000001" if result.target is not None else None,
        },
        "baseline_validated": result.baseline_validated,
        "after_validated": result.after_validated,
        "full_set_reproduced": result.full_set_reproduced,
        "independently_validated": result.independently_validated,
        "one_minimal": result.one_minimal,
        "empty_set_validated": any(
            e.phase == Phase.EMPTY and e.outcome == Outcome.DOES_NOT_REPRODUCE
            for e in result.evaluations
        ),
        "budget_exhausted": result.budget_exhausted,
        "counts": {
            "original_changes": result.original_change_count,
            "supported_changes": len(result.changes),
            "retained_changes": len(result.retained_change_refs),
            "experiments": len(result.evaluations),
            "render_calls": result.render_calls,
            "cache_hits": result.cache_hits,
        },
        "changes": [{"id": c.id, "category": "scalar_modified"} for c in result.changes],
        "retained_change_refs": list(result.retained_change_refs),
        "best_evaluation_ref": result.best_evaluation_ref,
        "independent_evaluation_ref": result.independent_evaluation_ref,
        "removal_evaluation_refs": list(result.removal_evaluation_refs),
        "initial_observation_refs": list(result.initial_observation_refs),
        "observations": [
            {"id": o.id, "phase": o.phase, "resource_count": len(o.resources)}
            for o in result.observations
        ],
        "evaluations": evaluations,
        "diagnostics": [d.value for d in result.diagnostics],
        "render_diagnostics": [RenderFailure.safe_code(d) for d in result.render_diagnostics],
        "limitations": list(LIMITATIONS),
    }


def report_json(result: AutopsyResult, *, private_export: str | None = None) -> bytes:
    report = safe_report(result)
    if private_export is not None:
        if private_export not in {
            "CREATED_PRIVATE_REDUCTION",
            "NO_PROVEN_REDUCTION_TO_EXPORT",
            "EXPORT_FAILED_DETAILS_WITHHELD",
        }:
            raise ValueError("INVALID_PRIVATE_EXPORT_STATUS")
        report["private_export"] = {
            "schema_version": "valuetrace.autopsy-export-status/v1",
            "status": private_export,
        }
    payload = json.dumps(
        report, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False
    ).encode("ascii")
    if len(payload) + 1 > 2 * 1024 * 1024:
        raise ValueError("AUTOPSY_REPORT_LIMIT")
    return payload
