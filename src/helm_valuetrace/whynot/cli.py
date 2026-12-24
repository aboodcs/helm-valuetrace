"""WhyNot presentation over the existing value-source/context argument helpers."""

from dataclasses import replace
from pathlib import Path

from helm_valuetrace.cli import (
    add_value_source_arguments,
    helm_major_for_program,
    parse_cli_args,
)
from helm_valuetrace.cli_errors import SafeArgumentParser
from helm_valuetrace.rendering.cli import add_render_context_arguments, render_request
from helm_valuetrace.rendering.contracts import HelmOverride
from helm_valuetrace.status_help import explain_status
from helm_valuetrace.values_args import refuse_piped_export

from .engine import WhyNotEngine
from .export import ExportFailure, export_witnesses
from .models import GoalSpec, SearchLimits, Status, WhyNotRequest
from .report import confidential_report


def build_whynot_parser() -> SafeArgumentParser:
    parser = SafeArgumentParser(
        prog="helm-valuetrace whynot",
        description="Bounded Boolean experiments for an absent rendered Kubernetes resource.",
        epilog="Exit codes: 0 goal satisfied or witness found; "
        "2 no witness observed in bounded set; 3 inconclusive/export failed; "
        "1 usage; 4 internal error. No deployment or automatic fixes.",
    )
    parser.add_argument(
        "chart", type=Path, metavar="CHART", help="Chart folder (the one with Chart.yaml)"
    )
    add_value_source_arguments(parser, reference=False)
    add_render_context_arguments(parser)
    parser.add_argument(
        "--helm-major-version",
        type=int,
        choices=(3, 4),
        help="Helm rules to follow (default: the version of the Helm program that renders, "
        "--helm-executable)",
    )
    parser.add_argument(
        "--expect-kind",
        required=True,
        metavar="KIND",
        help="Kubernetes kind that should appear, for example Ingress",
    )
    parser.add_argument("--expect-name", metavar="NAME", help="Also require this resource name")
    parser.add_argument(
        "--candidate",
        action="append",
        default=[],
        metavar="DOTTED_PATH",
        help="Restrict to an existing eligible Boolean mapping path; repeatable",
    )
    parser.add_argument(
        "--samples", type=int, default=3, help="Samples per configuration, 2-5 (default: 3)"
    )
    parser.add_argument(
        "--max-candidates", type=int, default=12, help="Candidate budget, 1-32 (default: 12)"
    )
    parser.add_argument(
        "--max-renders", type=int, default=60, help="Overall render budget, 1-200 (default: 60)"
    )
    parser.add_argument(
        "--total-timeout", type=float, default=120, help="Overall seconds, up to 300 (default: 120)"
    )
    parser.add_argument(
        "--export-witnesses",
        type=Path,
        metavar="NEW_DIRECTORY",
        help="Explicitly disclose witness paths as private local overlays in a new directory",
    )
    parser.add_argument(
        "-o",
        "--output",
        choices=("table", "json"),
        default="table",
        help="Output format (default: table)",
    )
    return parser


def run_whynot(argv: list[str]) -> int:
    args = parse_cli_args(build_whynot_parser(), argv)
    if args.export_witnesses:
        refuse_piped_export("--export-witnesses", args.values)
    overrides = tuple(
        HelmOverride(flag, value)
        for flag, values in (
            ("--set", args.set_values),
            ("--set-string", args.set_string_values),
            ("--set-json", args.set_json_values),
            ("--set-file", args.set_file_values),
            ("--set-literal", args.set_literal_values),
        )
        for value in values
    )
    request = WhyNotRequest(
        replace(render_request(args), values_files=tuple(args.values), overrides=overrides),
        helm_major_for_program(args.helm_major_version, args.helm_executable),
        GoalSpec(args.expect_kind, args.expect_name),
        tuple(tuple(path.split(".")) for path in args.candidate),
        args.samples,
        SearchLimits(args.max_candidates, args.max_renders, args.total_timeout),
    )
    result = WhyNotEngine().analyze(request)
    export_status = "NOT_REQUESTED"
    if args.export_witnesses:
        export_status = "NO_VERIFIED_WITNESS_TO_EXPORT"
        if result.status == Status.WITNESS_FOUND:
            try:
                export_witnesses(result, args.export_witnesses, request)
                export_status = "CREATED_PRIVATE_WITNESS_OVERLAYS"
            except ExportFailure:
                export_status = "EXPORT_FAILED_DETAILS_WITHHELD"
    serialized = confidential_report(result, witness_export=export_status)
    report = serialized.to_dict()
    if args.output == "json":
        print(serialized.payload_json.decode("ascii"))
    else:
        kind = report["goal"]["kind"]
        print(f"WHYNOT: {report['status']}")
        print(
            f"Expected: at least one rendered {kind}"
            + (" (explicit name withheld)" if args.expect_name else "")
        )
        print(
            "Baseline: "
            + (
                "goal already present"
                if result.status == Status.GOAL_ALREADY_SATISFIED
                else "goal absent; repeated baseline validated"
                if result.baseline_validated
                else "not reliably established"
            )
        )
        counts = report["counts"]
        print(
            f"Experiments: {counts['experiments_executed']}; "
            f"verified witnesses: {counts['verified_witnesses']}; "
            f"render calls: {counts['render_calls']}"
        )
        print(
            f"Candidates: {counts['candidates_selected']}/{counts['eligible_candidates']} eligible;"
            " "
            f"budget exhausted: {str(result.budget_exhausted).lower()}"
        )
        if result.status == Status.NO_WITNESS_OBSERVED:
            print(
                "No tested Boolean flip produced a verified witness. "
                "Other configurations may still work."
            )
        if result.witnesses:
            print(
                "A controlled Boolean flip repeatedly achieved the goal. "
                "Paths are withheld by default."
            )
            print("Use --export-witnesses NEW_DIRECTORY for private, reproducible values overlays.")
        print(f"Witness export: {export_status}")
        for diagnostic in report["diagnostics"]:
            print(f"Inconclusive: {explain_status(diagnostic, 'whynot')}")
        for limitation in report["limitations"]:
            print(f"Limitation: {limitation}")
    if export_status == "EXPORT_FAILED_DETAILS_WITHHELD":
        return 3
    return {
        Status.WITNESS_FOUND: 0,
        Status.GOAL_ALREADY_SATISFIED: 0,
        Status.NO_WITNESS_OBSERVED: 2,
        Status.INCONCLUSIVE: 3,
    }[result.status]
