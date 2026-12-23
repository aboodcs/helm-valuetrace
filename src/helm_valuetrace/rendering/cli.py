"""Small CLI surface; value-source parsing remains shared with trace."""

from __future__ import annotations

import argparse
import json
import os
from dataclasses import replace
from pathlib import Path

from helm_valuetrace.cli import add_value_source_arguments, parse_cli_args
from helm_valuetrace.cli_errors import SafeArgumentParser
from helm_valuetrace.output.safety import terminal_safe
from helm_valuetrace.status_help import explain_status

from .contracts import CheckStatus, ExecutionLimits, HelmOverride, RenderRequest
from .helm_cli import HelmCliRenderer
from .report import safe_report
from .reproducibility import check_reproducibility


def plugin_namespace() -> str:
    """The default namespace. As a Helm plugin (``HELM_PLUGIN_DIR`` is set), Helm takes
    ``-n/--namespace`` for itself and passes it only as ``HELM_NAMESPACE``."""
    if os.environ.get("HELM_PLUGIN_DIR"):
        return os.environ.get("HELM_NAMESPACE") or "default"
    return "default"


def add_render_context_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--release-name",
        default="valuetrace-check",
        metavar="NAME",
        help="Release name given to Helm (default: valuetrace-check)",
    )
    parser.add_argument(
        "-n",
        "--namespace",
        default=plugin_namespace(),
        metavar="NAME",
        help=(
            "Namespace given to Helm (default: default; as a Helm plugin, the namespace "
            "Helm was given, HELM_NAMESPACE)"
        ),
    )
    parser.add_argument(
        "--helm-executable",
        default=os.environ.get("HELM_BIN", "helm"),
        metavar="FILE",
        help="Helm program to run (default: HELM_BIN, else helm from PATH)",
    )
    parser.add_argument(
        "--helm-version", metavar="VERSION", help="Require this exact Helm binary version"
    )
    parser.add_argument(
        "--kube-version",
        default="1.30.0",
        metavar="VERSION",
        help="Kubernetes version the chart sees (default: 1.30.0)",
    )
    parser.add_argument(
        "--api-versions",
        action="append",
        default=[],
        metavar="API",
        help="Extra Kubernetes API the chart sees; repeatable",
    )
    parser.add_argument(
        "--is-upgrade", action="store_true", help="Render as an upgrade instead of an install"
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=20,
        metavar="SECONDS",
        help="Time limit for one Helm run (default: 20)",
    )
    parser.add_argument(
        "--max-output-bytes",
        type=int,
        default=8 * 1024 * 1024,
        metavar="BYTES",
        help="Largest accepted Helm output (default: 8388608)",
    )


def render_request(args: argparse.Namespace) -> RenderRequest:
    return RenderRequest(
        chart=args.chart,
        release_name=args.release_name,
        namespace=args.namespace,
        helm_executable=args.helm_executable,
        expected_helm_version=args.helm_version,
        kube_version=args.kube_version,
        api_versions=tuple(args.api_versions),
        is_upgrade=args.is_upgrade,
        limits=ExecutionLimits(
            timeout_seconds=args.timeout, max_output_bytes=args.max_output_bytes
        ),
    )


def build_render_parser() -> SafeArgumentParser:
    parser = SafeArgumentParser(
        prog="helm-valuetrace render-check",
        description="Experimental offline Helm rendering comparison (default: three samples).",
        epilog="Exit codes: 0 no differences observed; 1 usage error; 2 differences observed; "
        "3 inconclusive; 4 internal error. Finite samples cannot guarantee determinism. "
        "Local unpacked charts only; --set-file and packaged dependencies are unsupported. "
        "All manifest values and Helm diagnostics are withheld. This is not an OS sandbox.",
    )
    parser.add_argument(
        "chart", type=Path, metavar="CHART", help="Chart folder (the one with Chart.yaml)"
    )
    add_value_source_arguments(parser, reference=False)
    parser.add_argument("--samples", type=int, default=3, help="Samples, 2-20 (default: 3)")
    add_render_context_arguments(parser)
    parser.add_argument(
        "-o",
        "--output",
        choices=("table", "json"),
        default="table",
        help="Output format (default: table)",
    )
    return parser


def run_render_check(argv: list[str]) -> int:
    args = parse_cli_args(build_render_parser(), argv)
    overrides = tuple(
        HelmOverride(flag, value)
        for flag, values in (
            ("--set-json", args.set_json_values),
            ("--set", args.set_values),
            ("--set-string", args.set_string_values),
            ("--set-file", args.set_file_values),
            ("--set-literal", args.set_literal_values),
        )
        for value in values
    )
    request = replace(render_request(args), values_files=tuple(args.values), overrides=overrides)
    renderer = HelmCliRenderer()
    result = check_reproducibility(request, renderer, args.samples)
    report = safe_report(result, renderer.semantics)
    if args.output == "json":
        print(json.dumps(report, indent=2, ensure_ascii=True, allow_nan=False, sort_keys=True))
    else:
        print(f"EXPERIMENTAL RENDER CHECK: {result.status.value}")
        print(f"Samples completed: {report['completed_samples']}/{result.requested_samples}")
        for comparison in report["comparisons"]:
            for change in comparison["changes"]:
                fields = ", ".join(field["path"] for field in change["fields"]) or "(resource)"
                print(
                    terminal_safe(
                        f"  Sample {comparison['sample']}: {change['operation']} "
                        f"{change['kind']} resource:{change['resource_id']} {fields}"
                    )
                )
        for diagnostic in report["diagnostics"]:
            print(f"Diagnostic: {explain_status(diagnostic, 'render-check')}")
        for sample in report["samples"]:
            for diagnostic in sample["diagnostics"]:
                print(f"Sample {sample['sample']}: {explain_status(diagnostic, 'render-check')}")
        for limitation in report["limitations"]:
            print(terminal_safe(f"Limitation: {limitation}"))
    return {
        CheckStatus.NO_DIFFERENCES_OBSERVED: 0,
        CheckStatus.DIFFERENCES_OBSERVED: 2,
        CheckStatus.INCONCLUSIVE: 3,
    }[result.status]
