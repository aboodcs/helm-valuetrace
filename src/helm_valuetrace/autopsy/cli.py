"""Presentation only, sharing the existing before/after argument contract."""

from pathlib import Path

from helm_valuetrace.cli import parse_cli_args
from helm_valuetrace.cli_errors import SafeArgumentParser
from helm_valuetrace.diagnostics.models import RuleId
from helm_valuetrace.impact.cli import build_impact_parser, impact_request_from_args
from helm_valuetrace.status_help import explain_status
from helm_valuetrace.values_args import refuse_piped_export

from .engine import AutopsyEngine
from .export import ExportFailure, export_reduction
from .models import AutopsyLimits, AutopsyRequest, Status
from .report import report_json, safe_report


def build_autopsy_parser() -> SafeArgumentParser:
    parser = build_impact_parser("autopsy")
    parser.description = (
        "Reduce one reproducible offline diagnostic regression using controlled scalar subsets."
    )
    parser.epilog = (
        "Advisory exit codes: 0 reliable minimized/no-regression result; "
        "2 reduction without proven minimality; 3 inconclusive/not reproduced; "
        "1 usage; 4 internal failure. No live root-cause claim or automatic fix."
    )
    parser.add_argument(
        "--rule",
        choices=tuple(rule.value for rule in RuleId),
        required=True,
        help="The diagnose rule to investigate",
    )
    parser.add_argument(
        "--max-changes", type=int, default=16, help="Effective-change budget, 1-16 (default: 16)"
    )
    parser.add_argument(
        "--max-evaluations",
        type=int,
        default=64,
        help="Subset-evaluation budget, 1-128 (default: 64)",
    )
    parser.add_argument(
        "--max-renders", type=int, default=300, help="Overall render budget, 1-512 (default: 300)"
    )
    parser.add_argument(
        "--total-timeout", type=float, default=180, help="Overall seconds, up to 300 (default: 180)"
    )
    parser.add_argument(
        "--export-reduction",
        type=Path,
        metavar="NEW_DIRECTORY",
        help="Explicitly disclose proven retained values, input paths and resource names "
        "in private local reproduction files",
    )
    return parser


def run_autopsy(argv: list[str]) -> int:
    args = parse_cli_args(build_autopsy_parser(), argv)
    if args.export_reduction is not None:
        refuse_piped_export("--export-reduction", (*args.before_values, *args.after_values))
    request = AutopsyRequest(
        impact_request_from_args(args),
        RuleId(args.rule),
        AutopsyLimits(args.max_changes, args.max_evaluations, args.max_renders, args.total_timeout),
    )
    result = AutopsyEngine().analyze(request)
    export_status = None
    if args.export_reduction is not None:
        export_status = "NO_PROVEN_REDUCTION_TO_EXPORT"
        if result.status == Status.MINIMIZED_1MINIMAL:
            try:
                export_reduction(result, args.export_reduction, request)
                export_status = "CREATED_PRIVATE_REDUCTION"
            except ExportFailure:
                export_status = "EXPORT_FAILED_DETAILS_WITHHELD"
    if args.output == "json":
        print(report_json(result, private_export=export_status).decode("ascii"))
    else:
        report = safe_report(result)
        print("CONFIGURATION AUTOPSY")
        print(f"Selected regression: {report['selected_regression']['label']}")
        print(f"Result: {report['status']}")
        counts = report["counts"]
        original = counts["original_changes"]
        print(
            f"Original changes: {original if original is not None else 'not established'}; "
            f"retained changes: {counts['retained_changes']}"
        )
        print(
            f"Experiments: {counts['experiments']}; render calls: {counts['render_calls']}; "
            f"cache hits: {counts['cache_hits']}"
        )
        print("Complete change set reproduced: " + str(result.full_set_reproduced).lower())
        print("Independent reduction validation: " + str(result.independently_validated).lower())
        if result.independently_validated:
            print("The selected warning was reproduced using only the retained changes.")
        elif result.status == Status.NO_REGRESSION_TO_ISOLATE:
            print("No new selected warning was observed in the complete AFTER configuration.")
        if result.status == Status.REDUCED_NOT_PROVEN_MINIMAL:
            if result.budget_exhausted:
                print("The budget stopped verification; the best verified set was retained.")
            else:
                print("At least one removal check was inconclusive; minimality remains uncertain.")
        print(
            "1-minimality: "
            + (
                "established within supported changes and verified render context"
                if result.one_minimal
                else "not established"
            )
        )
        if result.retained_change_refs:
            print("Retained references: " + ", ".join(result.retained_change_refs))
        if result.one_minimal:
            print(f"Eliminated changes: {original - counts['retained_changes']}")
            print("Use --export-reduction NEW_DIRECTORY for private retained/removal recipes.")
        if export_status is not None:
            print(f"Private reduction export: {export_status}")
        for diagnostic in report["diagnostics"]:
            print(f"Diagnostic: {explain_status(diagnostic, 'autopsy')}")
        print("Important: this does not establish a unique production root cause.")
        print("Values and paths are withheld; JSON contains the bounded experiment ledger.")
    if export_status == "EXPORT_FAILED_DETAILS_WITHHELD":
        return 3
    return {
        Status.MINIMIZED_1MINIMAL: 0,
        Status.NO_REGRESSION_TO_ISOLATE: 0,
        Status.REDUCED_NOT_PROVEN_MINIMAL: 2,
        Status.NOT_REPRODUCED: 3,
        Status.INCONCLUSIVE: 3,
    }[result.status]
