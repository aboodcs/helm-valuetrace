"""Advisory presentation over the shared impact input parser and renderer."""

import json

from helm_valuetrace.impact.cli import local_scope_report, parse_impact_request
from helm_valuetrace.impact.engine import ImpactEngine
from helm_valuetrace.status_help import explain_status

from .engine import DiagnosticEngine
from .report import safe_report


def run_diagnose(argv: list[str]) -> int:
    request, output = parse_impact_request(argv, command="diagnose")
    impact = ImpactEngine().analyze(request)
    result = DiagnosticEngine().analyze(impact)
    report = safe_report(result)
    if request.local_dependencies:
        report["configuration_scope"] = local_scope_report(
            result.complete, [d.value for d in impact.diagnostics]
        )
    if output == "json":
        print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False))
    else:
        print(f"DIAGNOSTICS: {report['status']} (advisory)")
        if request.local_dependencies:
            print("Scope: root and validated one-level local subcharts; identities withheld.")
            for step in report["configuration_scope"]["next_steps"]:
                print(step)
        counts = report["counts"]
        print(
            f"Rules: {counts['rules']}; findings: {counts['findings']}; "
            f"inconclusive checks: {counts['inconclusive_checks']}"
        )
        for rule in report["rules"]:
            print(f"  {rule['rule_id']}: {rule['status']}")
            for check in rule["inconclusive_checks"]:
                reason = explain_status(check["reason"], "diagnose").replace("\n", "\n    ")
                print(f"    INCONCLUSIVE: {reason}")
        for finding in report["findings"]:
            print(f"{finding['id']}: {finding['classification']} {finding['rule_id']}")
            print(f"  Resources: {', '.join(finding['resource_refs'])}")
            print(f"  {finding['explanation']}")
            print(f"  Action: {finding['suggested_verification']}")
            for limitation in finding["limitations"]:
                print(f"  Limitation: {limitation}")
        for limitation in report["limitations"]:
            print(f"Limitation: {limitation}")
    return 0 if result.complete else 3
