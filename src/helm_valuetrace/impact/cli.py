"""CLI presentation only. ImpactEngine is usable without importing this module."""

from __future__ import annotations

import json
from pathlib import Path

from helm_valuetrace.cli import parse_cli_args
from helm_valuetrace.cli_errors import SafeArgumentParser
from helm_valuetrace.rendering.cli import add_render_context_arguments, render_request
from helm_valuetrace.status_help import explain_status
from helm_valuetrace.subcharts import LOCAL_DEPENDENCY_HINTS
from helm_valuetrace.values_args import ValuesFile

from .engine import ImpactEngine
from .models import Classification, ImpactRequest
from .report import safe_report


def build_impact_parser(command: str = "impact"):
    if command not in {"impact", "diagnose", "autopsy"}:
        raise ValueError("Unsupported analysis command")
    parser = SafeArgumentParser(
        prog=f"helm-valuetrace {command}",
        description=(
            "Experimental evidence-backed local configuration impact graph."
            if command == "impact"
            else "Advisory offline diagnostics from repeatable rendered observations."
        ),
        epilog="Exit codes: 0 complete advisory analysis; 1 usage error; "
        "3 incomplete/inconclusive; 4 internal error. Local observations do not "
        "verify runtime behavior or deployment safety.",
    )
    parser.add_argument(
        "chart", type=Path, metavar="CHART", help="Chart folder (the one with Chart.yaml)"
    )
    parser.add_argument(
        "--before-values",
        action=ValuesFile,
        default=[],
        metavar="FILE",
        help="Values file of the old configuration; repeatable, later files win",
    )
    parser.add_argument(
        "--after-values",
        action=ValuesFile,
        default=[],
        metavar="FILE",
        help="Values file of the new configuration; repeatable, later files win",
    )
    parser.add_argument(
        "--helm-major-version",
        type=int,
        choices=(3, 4),
        help="Helm rules to follow (default: the version of the Helm program that renders, "
        "--helm-executable)",
    )
    if command in {"impact", "diagnose"}:
        parser.add_argument(
            "--local-dependencies",
            action="store_true",
            help="Validate one-level unpacked local application subcharts, exact versions, "
            "aliases, flat globals and simple Boolean conditions; no dependency downloads",
        )
    parser.add_argument(
        "--samples",
        type=int,
        default=3,
        help=f"Samples per side, 2-{'5' if command == 'autopsy' else '10'} (default: 3)",
    )
    add_render_context_arguments(parser)
    parser.add_argument(
        "-o",
        "--output",
        choices=("table", "json"),
        default="table",
        help="Output format (default: table)",
    )
    return parser


def impact_request_from_args(args) -> ImpactRequest:
    from helm_valuetrace.cli import helm_major_for_program

    return ImpactRequest(
        render=render_request(args),
        helm_major_version=helm_major_for_program(args.helm_major_version, args.helm_executable),
        before_values=tuple(args.before_values),
        after_values=tuple(args.after_values),
        samples=args.samples,
        local_dependencies=getattr(args, "local_dependencies", False),
    )


def parse_impact_request(argv: list[str], *, command: str = "impact") -> tuple[ImpactRequest, str]:
    args = parse_cli_args(build_impact_parser(command), argv)
    return impact_request_from_args(args), args.output


def local_scope_report(complete: bool, diagnostics) -> dict:
    """Additive, explicitly versioned opt-in explanation without private identities."""
    return {
        "schema_version": "valuetrace.local-dependencies/v1",
        "mode": "ROOT_AND_VALIDATED_ONE_LEVEL_SUBCHARTS" if complete else "NOT_ESTABLISHED",
        "next_steps": [
            LOCAL_DEPENDENCY_HINTS[d] for d in diagnostics if d in LOCAL_DEPENDENCY_HINTS
        ],
    }


def run_impact(argv: list[str]) -> int:
    request, output = parse_impact_request(argv)
    result = ImpactEngine().analyze(request)
    report = safe_report(result)
    if request.local_dependencies:
        report["configuration_scope"] = local_scope_report(result.complete, report["diagnostics"])
    if output == "json":
        print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=True, allow_nan=False))
    else:
        print(f"CONFIGURATION IMPACT: {report['classification']}")
        if request.local_dependencies:
            print("Scope: root and validated one-level local subcharts; identities withheld.")
        counts = report["counts"]
        print(
            f"Values: {counts['value_changes']}; resources: {counts['resource_changes']}; "
            f"fields: {counts['field_changes']}"
        )
        sampling = report["sampling"]
        print(
            f"Samples completed: before {sampling['before']}/{sampling['requested_per_side']}, "
            f"after {sampling['after']}/{sampling['requested_per_side']}"
        )
        for value in report["graph"]["value_changes"]:
            print(f"  {value['id']}: {value['category']}, {value['effect']}")
        for field in report["graph"]["field_changes"]:
            print(f"  {field['resource_id']} {field['path']}: {field['category']}")
        for edge in report["graph"]["edges"]:
            if edge["kind"] == "VALUE_IMPACT_VERIFIED":
                print(
                    f"Verified relation: {', '.join(edge['source_ids'])} -> "
                    f"{', '.join(edge['target_ids'])}"
                )
        if counts["value_changes"] > 1:
            print("Group association only. Individual attribution requires controlled isolation.")
        if result.complete and not result.manifest_difference_observed:
            print("No manifest difference observed for this configuration pair.")
        for diagnostic in report["diagnostics"]:
            print(f"Diagnostic: {explain_status(diagnostic, 'impact')}")
        for limitation in report["limitations"]:
            print(f"Limitation: {limitation}")
    return 3 if result.classification == Classification.INCONCLUSIVE else 0
