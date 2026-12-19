"""Private stable finding identity across comparisons with different opaque IDs."""

from .models import DiagnosticResult, FindingIdentity


def identified_findings(result: DiagnosticResult) -> tuple:
    if result.complete is not True:
        raise ValueError("COMPLETE_DIAGNOSTIC_RESULT_REQUIRED")
    resources = {r.id: r.identity for r in result.resources}
    if len(resources) != len(result.resources) or any(i is None for i in resources.values()):
        raise ValueError("DIAGNOSTIC_IDENTITIES_UNAVAILABLE")
    return tuple(
        (FindingIdentity(f.rule_id, tuple(resources[ref] for ref in f.resource_refs)), f)
        for f in result.findings
    )
