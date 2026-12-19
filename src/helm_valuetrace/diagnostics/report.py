"""Explicit confidential export of fixed diagnostic policy and opaque references."""

from .models import ACTIONS, EXPLANATIONS, LIMITATIONS, RULE_LIMITATIONS, DiagnosticResult


def safe_report(result: DiagnosticResult) -> dict:
    return {
        "schema_version": result.schema_version,
        "advisory": True,
        "status": result.status.value,
        "complete": result.complete,
        "counts": {
            "rules": len(result.rules),
            "findings": len(result.findings),
            "inconclusive_checks": sum(len(r.inconclusive_checks) for r in result.rules),
        },
        "resources": [
            {"id": r.id, "kind": r.kind, "impact_resource_ref": r.impact_resource_ref}
            for r in result.resources
        ],
        "observation_refs": list(result.observation_refs),
        "impact_evidence_refs": list(result.impact_evidence_refs),
        "impact_evidence": [
            {"id": e.id, "kind": e.kind.value, "observation_refs": list(e.observation_refs)}
            for e in result.evidence_records
        ],
        "rules": [
            {
                "rule_id": r.rule_id.value,
                "status": r.status.value,
                "applicable_checks": r.applicable_checks,
                "finding_refs": list(r.finding_refs),
                "inconclusive_checks": [
                    {
                        "reason": c.reason.value,
                        "classification": c.classification.value,
                        "resource_refs": list(c.resource_refs),
                    }
                    for c in r.inconclusive_checks
                ],
            }
            for r in result.rules
        ],
        "findings": [
            {
                "schema_version": f.schema_version,
                "id": f.id,
                "rule_id": f.rule_id.value,
                "severity": f.severity.value,
                "classification": f.classification.value,
                "resource_refs": list(f.resource_refs),
                "observation_refs": list(f.observation_refs),
                "field_change_refs": list(f.field_change_refs),
                "impact_evidence_refs": list(f.impact_evidence_refs),
                "observed_facts": [
                    {
                        "code": fact.code.value,
                        "classification": fact.classification.value,
                        "resource_refs": list(fact.resource_refs),
                        "observation_refs": list(fact.observation_refs),
                        "field_change_refs": list(fact.field_change_refs),
                        "impact_evidence_refs": list(fact.impact_evidence_refs),
                    }
                    for fact in f.facts
                ],
                "explanation": EXPLANATIONS[f.rule_id],
                "limitations": list(RULE_LIMITATIONS[f.rule_id]),
                "suggested_verification": ACTIONS[f.rule_id],
            }
            for f in result.findings
        ],
        "limitations": list(LIMITATIONS),
    }
