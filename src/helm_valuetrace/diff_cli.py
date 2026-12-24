"""Offline CLI adapter for the resolved diff engine; no raw analysis data is rendered."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .cli import (
    _chart_directory,
    _detect_helm_major_version,
    _is_archive_path,
    _resolve_with_chart_dir,
)
from .cli_errors import SafeArgumentParser
from .core import _path_exists
from .diff import compare_traces
from .exceptions import ChartError, ValueTraceError
from .models import TraceResult
from .output.diff import render_diff
from .output.safety import terminal_safe
from .parsers.set_parser import _parse_key_path
from .values_args import SetFile, ValuesFile, ValuesFiles, is_piped, values_label

SET_FAMILIES = ("set", "set-string", "set-file", "set-json", "set-literal")


def build_parser() -> argparse.ArgumentParser:
    parser = SafeArgumentParser(
        prog="helm valuetrace diff",
        allow_abbrev=False,
        description=(
            "Compare two independently resolved local Helm configurations. "
            "Redaction is always enabled."
        ),
        epilog=(
            "Precedence per side: defaults -> values files -> set-json -> set -> set-string "
            "-> set-file -> set-literal. Without explicit versions, use the version of "
            "HELM_BIN, else of helm on PATH, else 3. --path scopes changes and --fail-on-changes; "
            "validation still examines both complete configurations. Exit codes: 0 success, "
            "1 input, 2 validation/policy, 3 chart/dependency, 4 internal, "
            "5 selected changes with --fail-on-changes."
        ),
    )
    for side in ("before", "after"):
        group = parser.add_argument_group(side.upper() + " configuration")
        group.add_argument(
            f"--{side}-chart",
            required=True,
            type=Path,
            metavar="CHART",
            help="Local chart directory or chart archive",
        )
        group.add_argument(
            f"--{side}-values",
            action=ValuesFiles,
            default=[],
            metavar="FILE",
            help="Ordered values file; repeatable, or comma-separated; - reads standard input",
        )
        for family in SET_FAMILIES:
            group.add_argument(
                f"--{side}-{family}",
                dest=f"{side}_{family.replace('-', '_')}_values",
                action=SetFile if family == "set-file" else "append",
                default=[],
                metavar="KEY=VALUE",
                help=f"Existing Helm --{family} semantics; repeatable",
            )
        group.add_argument(
            f"--{side}-helm-major-version",
            choices=("3", "4"),
            metavar="MAJOR",
            help="Override the shared Helm major version for this side",
        )
        group.add_argument(
            f"--{side}-source-root",
            type=Path,
            metavar="DIR",
            help="Label values files relative to this local snapshot root",
        )
        group.add_argument(
            f"--{side}-reference-values",
            action=ValuesFile,
            metavar="FILE",
            help="Existing allowed-key/reference validation input",
        )
        group.add_argument(
            f"--{side}-deny-source",
            action="append",
            default=[],
            metavar="PATTERN",
            help="Reject matching values files; repeatable",
        )
    parser.add_argument(
        "--helm-major-version",
        choices=("3", "4"),
        metavar="MAJOR",
        help="Shared explicit Helm semantics, without a Helm executable",
    )
    parser.add_argument(
        "--path",
        action="append",
        default=[],
        metavar="PATH",
        help="Canonical path or subtree to compare; repeatable; arrays remain atomic",
    )
    parser.add_argument(
        "--redact-path",
        action="append",
        default=[],
        metavar="PATH",
        help="Additional exact sensitive path; repeatable",
    )
    parser.add_argument(
        "--redact-pattern",
        action="append",
        default=[],
        metavar="PATTERN",
        help="Additional sensitive key-name glob; repeatable",
    )
    parser.add_argument(
        "-o",
        "--output",
        choices=("table", "json", "yaml"),
        default="table",
        metavar="FORMAT",
        help="Output format: table, json or yaml (default: table)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Text output: every source, contributor and flag for each key (five lines a key)",
    )
    parser.add_argument(
        "--fail-on-changes",
        action="store_true",
        help="Return 5 when selected changes exist; real failures take precedence",
    )
    parser.add_argument(
        "--include-source-changes",
        action="store_true",
        help=(
            "Also report keys whose value is the same but comes from a different file or "
            "line; they then count for --fail-on-changes (default: values only)"
        ),
    )
    for option, help_text in (
        ("strict-unknown", "Return 2 for unknown override keys on either side"),
        ("strict-schema", "Require and enforce values.schema.json on both sides"),
        ("strict-reference", "Enforce both --before-reference-values and --after-reference-values"),
        ("deny-cli-overrides", "Return 2 if either side supplies a --set* override"),
        ("experimental-subcharts", "Accepted for old scripts; subcharts are always included"),
    ):
        parser.add_argument("--" + option, action="store_true", help=help_text)
    parser.add_argument(
        "-V", "--version", action="version", version=f"Helm ValueTrace {__version__}"
    )
    return parser


# The details can repeat file content, so diff never prints them.
_SEE_DETAILS = ". To see the problem, run helm-valuetrace on this side's chart and values alone"


def _side_arguments(args: argparse.Namespace, side: str) -> argparse.Namespace:
    return argparse.Namespace(
        # Stable logical label, independent of archive extraction / checkout location.
        chart=Path("chart"),
        values=getattr(args, side + "_values"),
        reference_values=getattr(args, side + "_reference_values"),
        deny_source=getattr(args, side + "_deny_source"),
        deny_cli_overrides=args.deny_cli_overrides,
        strict_schema=args.strict_schema,
        experimental_subcharts=True,  # always, like the main command
        helm_major_version=None,
        **{
            family.replace("-", "_") + "_values": getattr(
                args, side + "_" + family.replace("-", "_") + "_values"
            )
            for family in SET_FAMILIES
        },
    )


def _source_labels(files: list[Path], chart: Path, source_root: Path | None) -> dict[Path, str]:
    root = source_root.resolve() if source_root is not None else chart
    if source_root is not None and not root.is_dir():
        raise ValueTraceError("Source root must be a local directory")
    labels = {}
    for path in files:
        if is_piped(path):
            labels[path] = values_label(path)  # <stdin>
            continue
        try:
            relative = path.resolve().relative_to(root)
        except ValueError:
            if source_root is not None:
                raise ValueTraceError("Values file lies outside its source root") from None
            labels[path] = str(path)
        else:
            labels[path] = (
                relative.as_posix() if source_root is not None else "chart/" + relative.as_posix()
            )
    return labels


def _check_side_paths(args: argparse.Namespace, side: str) -> None:
    """Name a missing file or folder: a path is not a secret, unlike file contents (B8)."""
    label = side.upper()
    for option in ("values", "reference_values"):
        found = getattr(args, side + "_" + option)
        for path in found if isinstance(found, list) else [found] if found else []:
            flag = f"--{side}-{option.replace('_', '-')}"
            if path.is_dir():
                raise ValueTraceError(f"{label}: {flag} {path} is a folder; give a values file")
            if not path.is_file():
                raise ValueTraceError(f"{label}: values file not found: {path} ({flag})")


def _resolve_side(
    args: argparse.Namespace, side: str, major: int
) -> tuple[TraceResult, dict[str, Any]]:
    _check_side_paths(args, side)
    try:
        adapted = _side_arguments(args, side)
        # A missing values file is a mistake in the command (exit 1). Checked here,
        # because the snapshot capture below would report it as a chart error (exit 3).
        if any(not path.is_file() for path in adapted.values):
            raise ValueTraceError("values file not found")
        with _chart_directory(getattr(args, side + "_chart")) as chart:
            labels = _source_labels(adapted.values, chart, getattr(args, side + "_source_root"))
            result, denied, subcharts = _resolve_with_chart_dir(
                adapted,
                chart,
                # Merge: B's snapshot capture skips .helmignore for packaged archives.
                archive=_is_archive_path(getattr(args, side + "_chart")),
                helm_major_version=major,
                source_labels=labels,
            )
        failed = bool(
            denied
            or (args.strict_unknown and result.unknown)
            or (args.strict_schema and result.schema_errors)
            or (args.strict_reference and (result.unknown or result.missing))
        )
        diagnostics = {
            "unknown_keys": len(result.unknown),
            "missing_reference_keys": len(result.missing),
            "schema_errors": len(result.schema_errors),
            "denied_sources": len(denied),
            "validation_failed": failed,
            "subcharts": len(subcharts),
        }
        return result, diagnostics
    except ChartError:
        raise ChartError(
            side.upper() + ": chart/dependency input is invalid (details omitted)" + _SEE_DETAILS
        ) from None
    except ValueTraceError:
        raise ValueTraceError(
            side.upper() + ": configuration input is invalid (details omitted)" + _SEE_DETAILS
        ) from None


def run(args: argparse.Namespace) -> int:
    if args.strict_reference and (
        args.before_reference_values is None or args.after_reference_values is None
    ):
        raise ValueTraceError("--strict-reference requires reference values for both sides")
    try:
        selectors = [_parse_key_path(path, argument_name="--path") for path in args.path]
        redactions = [
            _parse_key_path(path, argument_name="--redact-path") for path in args.redact_path
        ]
    except ValueTraceError:
        raise ValueTraceError("Invalid diff path selector (value omitted)") from None
    explicit = [args.before_helm_major_version, args.after_helm_major_version]
    # None means no usable helm was found: Helm 3 rules, reported explicitly as 3.
    shared = (
        (_detect_helm_major_version(args.helm_major_version) or 3) if None in explicit else None
    )
    majors = [int(major) if major is not None else shared for major in explicit]
    before, old_diagnostics = _resolve_side(args, "before", majors[0])
    after, new_diagnostics = _resolve_side(args, "after", majors[1])
    if any(
        not (_path_exists(before.values, path) or _path_exists(after.values, path))
        for path in selectors
    ):
        raise ValueTraceError("Selected path is absent in both configurations (value omitted)")
    result = compare_traces(
        before,
        after,
        redact_patterns=args.redact_pattern,
        redact_paths=redactions,
        selected_paths=selectors,
        include_source_changes=args.include_source_changes,
    )
    document = result.to_dict()
    document["metadata"].update(
        {
            "command": "diff",
            "report_version": 1,
            "before_helm_major_version": majors[0],
            "after_helm_major_version": majors[1],
            "path_filter_count": len(selectors),
            "fail_on_changes": args.fail_on_changes,
            "include_source_changes": args.include_source_changes,
            "redaction_enabled": True,
            "experimental_subcharts": True,
        }
    )
    document["diagnostics"] = {"before": old_diagnostics, "after": new_diagnostics}
    render_diff(document, args.output, verbose=args.verbose)
    for side, counts in document["diagnostics"].items():
        if any(
            counts[key]
            for key in ("unknown_keys", "missing_reference_keys", "schema_errors", "denied_sources")
        ):
            print(
                f"{side.upper()} diagnostics: {counts['unknown_keys']} unknown keys, "
                f"{counts['missing_reference_keys']} missing reference keys, "
                f"{counts['schema_errors']} schema errors, "
                f"{counts['denied_sources']} denied sources (details omitted).",
                file=sys.stderr,
            )
    if old_diagnostics["validation_failed"] or new_diagnostics["validation_failed"]:
        return 2
    return 5 if args.fail_on_changes and result.entries else 0


def main(argv: list[str]) -> int:
    try:
        parser = build_parser()
        args, unknown = parser.parse_known_args(argv)
        if unknown:
            parser.error("unrecognized arguments")
        return run(args)
    except ChartError as exc:
        print(terminal_safe("Error: " + str(exc)), file=sys.stderr)
        return 3
    except ValueTraceError as exc:
        print(terminal_safe("Error: " + str(exc)), file=sys.stderr)
        return 1
    except BrokenPipeError:
        raise  # the reader stopped early; the entry point ends quietly
    except Exception:
        print("Internal error: diff failed (details suppressed to protect values)", file=sys.stderr)
        return 4
