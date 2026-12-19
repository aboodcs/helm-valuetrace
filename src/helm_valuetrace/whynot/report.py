"""Confidential WhyNot reports: no values, identities, paths or fingerprints."""

import json

from helm_valuetrace.rendering.contracts import RenderFailure
from helm_valuetrace.rendering.report import safe_field_path
from helm_valuetrace.rendering.semantic import safe_kind, safe_kind_name

from .models import GOAL_SCHEMA, LIMITATIONS, SCHEMA_VERSION, ConfidentialReport, WhyNotResult


def confidential_report(
    result: WhyNotResult, *, witness_export="NOT_REQUESTED"
) -> ConfidentialReport:
    if witness_export not in {
        "NOT_REQUESTED",
        "NO_VERIFIED_WITNESS_TO_EXPORT",
        "CREATED_PRIVATE_WITNESS_OVERLAYS",
        "EXPORT_FAILED_DETAILS_WITHHELD",
    }:
        raise ValueError("INVALID_REPORT_METADATA")
    report = safe_report(result)
    report["witness_export"] = witness_export
    payload = json.dumps(
        report, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False
    ).encode("ascii")
    if len(payload) + 1 > 1024 * 1024:
        raise ValueError("REPORT_SIZE_LIMIT")
    return ConfidentialReport(payload)


def safe_report(result: WhyNotResult) -> dict:
    observations = {o.id: o for o in result.observations}
    witnesses = []
    for witness in result.witnesses:
        aliases = {
            **{
                f"before-{i + 1:06d}": ref
                for i, ref in enumerate(witness.baseline_observation_refs)
            },
            **{f"after-{i + 1:06d}": ref for i, ref in enumerate(witness.observation_refs)},
        }
        witnesses.append(
            {
                "id": witness.id,
                "candidate_ref": witness.candidate_ref,
                "observation_refs": list(witness.observation_refs),
                "baseline_observation_refs": list(witness.baseline_observation_refs),
                "baseline_control_ref": witness.baseline_control_ref,
                "matched_resources": len(observations[witness.observation_refs[0]].goal_matches),
                "resource_changes": [
                    {"id": r.id, "kind": safe_kind(r.identity), "category": r.category.value}
                    for r in witness.graph.resources
                ],
                "field_changes": [
                    {
                        "id": f.id,
                        "resource_ref": f.resource_id,
                        "path": safe_field_path(f.path),
                        "category": f.category.value,
                    }
                    for f in witness.graph.fields
                ],
                "impact_evidence": [
                    {
                        "id": e.id,
                        "kind": e.kind.value,
                        "observation_refs": [aliases[ref] for ref in e.observation_refs],
                    }
                    for e in witness.graph.evidence
                ],
            }
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "status": result.status.value,
        "goal": {
            "schema_version": GOAL_SCHEMA,
            "type": "RESOURCE_EXISTS",
            "kind": safe_kind_name(result.goal.kind),
            "explicit_name_filter": result.goal.name is not None,
        },
        "baseline_validated": result.baseline_validated,
        "counts": {
            "candidates_considered": result.candidates_considered,
            "eligible_candidates": result.eligible_candidates,
            "candidates_selected": len(result.candidates),
            "experiments_executed": len(result.experiments),
            "verified_witnesses": len(result.witnesses),
            "render_calls": result.render_calls,
        },
        "budget_exhausted": result.budget_exhausted,
        "eligible_search_complete": result.search_complete,
        "excluded_candidates": [
            {"reason": reason.value, "count": count} for reason, count in result.exclusions
        ],
        "candidates": [
            {
                "id": c.id,
                "mutation": "BOOLEAN_FLIP",
                "static_reference_observed": c.template_reference_observed,
            }
            for c in result.candidates
        ],
        "experiments": [
            {
                "id": e.id,
                "candidate_ref": e.candidate_ref,
                "status": e.status.value,
                "observation_refs": list(e.observation_refs),
                "baseline_control_ref": e.baseline_control_ref,
                "semantic_resource_changes": e.semantic_resource_changes,
                "diagnostics": [d.value for d in e.diagnostics],
            }
            for e in result.experiments
        ],
        "observations": [
            {
                "id": o.id,
                "phase": o.phase,
                "candidate_ref": o.candidate_ref,
                "goal_match_count": len(o.goal_matches),
                "resource_count": len(o.resources),
            }
            for o in result.observations
        ],
        "witnesses": witnesses,
        "diagnostics": [d.value for d in result.diagnostics],
        "render_diagnostics": [RenderFailure.safe_code(d) for d in result.render_diagnostics],
        "limitations": list(LIMITATIONS),
    }
