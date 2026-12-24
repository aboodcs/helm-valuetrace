from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

import yaml

from . import __version__
from .analysis.secrets import DEFAULT_SENSITIVE_PATTERNS, redact_value, with_context
from .cli_errors import COMMANDS, SafeArgumentParser, did_you_mean
from .core import (
    ChartError,
    TraceResult,
    ValueTraceError,
    _path_exists,
    final_assignment,
    flatten_values,
    load_values_file,
    path_text,
    trace_values,
)
from .models import DeniedSource, PathKey, SourceType
from .output.safety import contributor_rows, escaped_path, terminal_safe
from .parsers.set_parser import parse_all_set_arguments
from .values_args import SetFile, ValuesFile, ValuesFiles, values_label


def add_value_source_arguments(parser: argparse.ArgumentParser, *, reference: bool = True) -> None:
    value_sources = parser.add_argument_group("Value sources")
    value_sources.add_argument(
        "-f",
        "--values",
        action=ValuesFiles,
        default=[],
        metavar="FILE",
        help=(
            "Merge an override YAML file; repeat the option or separate files with commas, "
            "as in Helm. - reads standard input"
        ),
    )
    value_sources.add_argument(
        "--set",
        dest="set_values",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Apply a dotted key override after all files; repeatable",
    )
    value_sources.add_argument(
        "--set-string",
        dest="set_string_values",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Apply a string override (no type coercion); repeatable",
    )
    value_sources.add_argument(
        "--set-file",
        dest="set_file_values",
        action=SetFile,
        default=[],
        metavar="KEY=PATH",
        help="Set key to the contents of a file; repeatable",
    )
    value_sources.add_argument(
        "--set-json",
        dest="set_json_values",
        action="append",
        default=[],
        metavar="KEY=JSON",
        help="Set key to a JSON-parsed value; repeatable",
    )
    value_sources.add_argument(
        "--set-literal",
        dest="set_literal_values",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Set key to a literal string (backslash/comma not special); repeatable",
    )
    if reference:
        value_sources.add_argument(
            "--reference-values",
            action=ValuesFile,
            metavar="FILE",
            help="Use FILE as the allowed-key structure without merging its values",
        )


def build_parser() -> argparse.ArgumentParser:
    parser = SafeArgumentParser(
        prog="helm valuetrace",
        usage="helm valuetrace CHART [options]",
        add_help=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=textwrap.dedent(
            """\
            Trace, validate, and compare the values supplied to a local Helm chart.

            ValueTrace shows the final value of every key, the file and line that
            supplied it, and how many times it was assigned. It can also detect
            unknown keys, reject forbidden override files, and compare an
            environment file with a reference structure.

            Default trace analysis does not render templates. Experimental render-check,
            impact, diagnose, whynot and autopsy commands invoke local Helm.
            No command deploys resources or requires a live Kubernetes cluster.
            """
        ),
        epilog=textwrap.dedent(
            """\
            VALUE PRECEDENCE
              chart defaults -> -f files -> --set-json -> --set -> --set-string
              -> --set-file -> --set-literal
              User layers merge first; chart defaults then fill missing paths.

            EXAMPLES
              Explain one key (primary syntax):
                helm valuetrace ./chart --explain image.tag

              Trace one environment file:
                helm valuetrace ./chart -f ./values/staging.yaml

              Trace layered files and command-line values:
                helm valuetrace ./chart -f ./values/base.yaml -f ./values/prod.yaml \\
                  --set image.tag=v2.0.0 --only-overridden

              Detect misspelled or unexpected keys:
                helm valuetrace ./chart -f ./values/prod.yaml --strict-unknown

              Block debug values files from a deployment path:
                helm valuetrace ./chart -f ./values/prod.yaml \\
                  -f ./values/local-debug.yaml --deny-source '*local-debug*'

              Compare a values file with a reference structure:
                helm valuetrace ./chart --reference-values ./values/reference.yaml \\
                  -f ./values/staging.yaml --strict-reference

              Compare two independently resolved configurations:
                helm valuetrace diff --before-chart ./chart --after-chart ./chart \\
                  --before-values before.yaml --after-values after.yaml
                Run 'helm valuetrace diff --help' for diff options.

            EXIT CODES
              0  Success: analysis completed; no enabled validation or policy failed.
              1  Usage / input error: invalid argument, missing file, or invalid syntax.
              2  Validation / policy violation: structural issues, unknown keys, or denied source.
              3  Chart / dependency error: missing Chart.yaml or malformed archive.
              4  Internal error.
              5  diff only: selected changes detected with --fail-on-changes.

            COMMAND SELECTION
              CHART [options]        Values provenance and reference-structure comparison
              CHART --explain KEY    Explain one effective value and its source history
              render-check CHART    Observe repeated-render stability
              impact CHART          Compare before/after values and manifest changes
              diagnose CHART        Check supported offline configuration risks
              whynot CHART          Test Boolean witnesses for an absent resource
              autopsy CHART         Reduce one reproducible diagnostic regression
              diff                  Compare two resolved configurations (no rendering)
              tui [CHART]           Open the terminal app (Helm plugin; else valuetrace-tui)
              The console entrypoint 'helm-valuetrace' accepts the same arguments, except tui.
              There is no standalone 'trace' subcommand; use CHART options.
              A chart directory literally named like a command needs a path: ./diff, ./tui

            EXPERIMENTAL EXAMPLES
              helm valuetrace render-check ./chart -f values.yaml [-o json]
              See 'helm valuetrace render-check --help' for its separate exit codes.
              helm valuetrace impact ./chart --helm-major-version 4
              helm valuetrace diagnose ./chart --helm-major-version 4
              helm valuetrace whynot ./chart --expect-kind Ingress --helm-major-version 4
              helm valuetrace autopsy ./chart --helm-major-version 4
                --rule SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH
                --before-values before.yaml --after-values after.yaml [-o json]

            Run 'helm valuetrace --version' to print the installed version.
            """
        ),
    )

    required = parser.add_argument_group("Required argument")
    required.add_argument(
        "chart",
        metavar="CHART",
        type=Path,
        help="Local chart directory containing Chart.yaml, or a packaged .tgz chart",
    )
    required.add_argument(
        "subcommand",
        nargs="?",
        default=None,
        help="Legacy syntax: CHART explain KEY; prefer CHART --explain KEY",
    )
    required.add_argument(
        "explain_key",
        nargs="?",
        default=None,
        help="Key to explain when using the 'explain' subcommand",
    )

    add_value_source_arguments(parser)

    validation = parser.add_argument_group("Validation")
    validation.add_argument(
        "--strict-unknown",
        action="store_true",
        help="Exit with code 2 when an override or --set contains an unknown key",
    )
    validation.add_argument(
        "--strict-reference",
        action="store_true",
        help="Exit with code 2 when reference comparison finds extra or missing keys",
    )
    validation.add_argument(
        "--deny-source",
        action="append",
        default=[],
        metavar="PATTERN",
        help="Exit with code 2 when a -f file matches this name or glob; repeatable",
    )
    validation.add_argument(
        "--deny-cli-overrides",
        action="store_true",
        help="Exit with code 2 when any --set, --set-string, --set-file, --set-json, "
        "or --set-literal override is supplied",
    )
    validation.add_argument(
        "--strict-schema",
        action="store_true",
        help="Exit with code 2 when values.schema.json validation fails (default: warn only)",
    )

    output = parser.add_argument_group("Output")
    output.add_argument(
        "--explain",
        dest="explain_option",
        metavar="KEY",
        help="Explain one effective value and its history",
    )
    output.add_argument(
        "--redact-path",
        action="append",
        default=[],
        metavar="PATH",
        help="Redact this exact report path and its descendants; repeatable",
    )
    output.add_argument(
        "-o",
        "--output",
        choices=("table", "json", "yaml"),
        default="table",
        metavar="FORMAT",
        help="Report format: table, json, or yaml (default: table)",
    )
    output.add_argument(
        "--wide",
        action="store_true",
        help="Table: show values and sources in full (key names are never shortened)",
    )
    output.add_argument(
        "--only-overridden",
        action="store_true",
        help="Display only keys that were assigned at least twice",
    )
    output.add_argument(
        "--path",
        dest="selected_paths",
        action="append",
        default=[],
        metavar="PATH",
        help=(
            "Display this final path and its descendants; repeatable. "
            "Use Helm escaping for literal dots and list indexes"
        ),
    )
    output.add_argument(
        "--no-redact",
        action="store_true",
        default=False,
        help="Disable automatic redaction of sensitive values (passwords, tokens, etc.)",
    )
    output.add_argument(
        "--redact-pattern",
        dest="redact_patterns",
        action="append",
        default=None,
        metavar="PATTERN",
        help="Additional glob pattern for sensitive key names; repeatable",
    )
    output.add_argument(
        "--template-analysis",
        action="store_true",
        default=False,
        help=(
            "Scan chart templates for .Values references and report unused values "
            "(informational only; never causes exit code 2)"
        ),
    )
    output.add_argument(
        "--experimental-subcharts",
        action="store_true",
        default=False,
        help=(
            "Also list the subcharts that were read. Their values are always included, "
            "with or without this option"
        ),
    )
    output.add_argument(
        "--local-dependencies",
        action="store_true",
        help="Use secure snapshots and the validated one-level local dependency subset; "
        "exact versions, aliases, flat globals and simple Boolean conditions only",
    )

    general = parser.add_argument_group("General")
    general.add_argument(
        "--helm-major-version",
        choices=("3", "4"),
        metavar="MAJOR",
        help=(
            "Follow the rules of Helm 3 or 4 without running Helm. "
            "Default: the version of HELM_BIN, else of helm on PATH, else 3"
        ),
    )
    general.add_argument(
        "-h",
        "--help",
        action="help",
        help="Show this help message and exit",
    )
    general.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"Helm ValueTrace {__version__}",
        help="Show the installed ValueTrace version and exit",
    )
    return parser


def _compact_value(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return "null"
    if isinstance(value, bool):
        return str(value).lower()
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _result_rows(
    result: TraceResult,
    only_overridden: bool,
    redact_patterns: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Build output rows from TraceResult.

    If *redact_patterns* is not None (i.e. redaction is enabled), sensitive
    values are replaced with the REDACTED sentinel before inclusion in any row.
    """
    patterns = redact_patterns if redact_patterns is not None else DEFAULT_SENSITIVE_PATTERNS

    def _maybe_redact(value: Any, key: str) -> Any:
        if redact_patterns is None:
            return value
        return redact_value(value, key, patterns)

    active_ids = {
        id(a) for sources in getattr(result.history, "contributors", {}).values() for a in sources
    }
    rows: list[dict[str, Any]] = []
    for path, value in sorted(
        flatten_values(result.values).items(), key=lambda item: path_text(item[0])
    ):
        events = getattr(result.history, "events", [])
        related = (
            result.history.related_events(path)
            if hasattr(result.history, "related_events")
            else [(p, a) for p, a in events if p[: len(path)] == path or path[: len(p)] == p]
        )
        if not events:
            related = [(path, a) for a in result.history.get(path, [])]
        assignments = [a for _, a in related]
        if only_overridden and len(assignments) < 2:
            continue
        final = final_assignment(path, result.history)
        key_str = path_text(path)
        contributors = contributor_rows(path, result.history)
        mixed = len({c["file"] for c in contributors}) > 1
        rows.append(
            {
                "key": key_str,
                "path": list(path),
                "escaped_key": escaped_path(path),
                "value": _maybe_redact(value, path),
                "source": "multiple sources" if mixed else final.location if final else "computed",
                "source_type": None if mixed else final.source_type.value if final else None,
                "contributors": contributors,
                "assignments": [
                    {
                        "source": assignment.location,
                        "source_type": assignment.source_type.value,
                        "line": assignment.line,
                        "column": assignment.column,
                        "key": path_text(assignment_path),
                        "status": "contributing" if id(assignment) in active_ids else "overridden",
                        "path": list(assignment_path),
                        "value": _maybe_redact(
                            _maybe_redact(assignment.value, assignment_path), path
                        ),
                    }
                    for assignment_path, assignment in related
                ],
            }
        )
    return rows


def _select_rows(
    rows: list[dict[str, Any]], result: TraceResult, selected_paths: list[PathKey]
) -> list[dict[str, Any]]:
    """Return rows relevant to one or more final-value paths.

    Lists are intentionally report leaves (matching ``flatten_values``). A
    selector inside a list therefore retains the enclosing list row, rather
    than inventing a new list-item output contract.
    """
    for path in selected_paths:
        if not _path_exists(result.values, path):
            wanted = path_text(path)
            keys = {
                path_text(known[:depth])
                for known in flatten_values(result.values)
                for depth in range(1, len(known) + 1)
            }
            raise ValueTraceError(
                f"Selected path not found in final values: {wanted!r}."
                f"{did_you_mean(wanted, sorted(keys))}"
            )

    return [
        row
        for row in rows
        if any(
            tuple(row["path"])[: len(path)] == path
            or path[: len(tuple(row["path"]))] == tuple(row["path"])
            for path in selected_paths
        )
    ]


def _unknown_rows(result: TraceResult) -> list[dict[str, str | None]]:
    return [
        {"key": item.key, "source": item.source, "suggestion": item.suggestion}
        for item in result.unknown
    ]


def _missing_rows(result: TraceResult) -> list[dict[str, str]]:
    return [{"key": item.key, "reference": item.reference} for item in result.missing]


def _find_denied_sources(
    value_paths: list[Path],
    patterns: list[str],
) -> list[DeniedSource]:
    for pattern in patterns:
        if not pattern:
            raise ValueTraceError("--deny-source PATTERN must not be empty")

    denied: list[DeniedSource] = []
    for value_path in value_paths:
        resolved = value_path.resolve()
        candidates = {
            values_label(value_path),
            str(value_path),
            value_path.as_posix(),
            value_path.name,
            str(resolved),
            resolved.as_posix(),
        }
        for pattern in patterns:
            if any(fnmatch.fnmatchcase(candidate, pattern) for candidate in candidates):
                denied.append(DeniedSource(source=values_label(value_path), pattern=pattern))
                break
    return denied


def _denied_source_rows(denied_sources: list[DeniedSource]) -> list[dict[str, str]]:
    return [{"source": item.source, "pattern": item.pattern} for item in denied_sources]


def _detect_helm_major_version(explicit: str | None = None) -> int | None:
    """Select explicit semantics, else read the invoking Helm major version offline.

    Order: --helm-major-version, HELM_BIN, the helm on PATH. None means no usable
    helm was found; the core then follows Helm 3. A broken HELM_BIN is an error,
    because the user chose it; a broken helm on PATH is only a note.
    """
    if explicit is not None:
        if explicit not in ("3", "4"):
            raise ValueTraceError("--helm-major-version must be 3 or 4")
        return int(explicit)

    if configured := os.environ.get("HELM_BIN"):
        return _helm_major(configured)
    found = shutil.which("helm")
    # A relative PATH entry could pick up a file named helm from a downloaded chart.
    if found is None or not Path(found).is_absolute():
        return None
    try:
        return _helm_major(found)
    except ValueTraceError:
        print(
            "Note: the helm on PATH is not a working Helm 3 or 4, so Helm 3 rules are used. "
            "Choose with --helm-major-version 3 or 4.",
            file=sys.stderr,
        )
        return None


def helm_major_for_program(explicit: int | None, executable: str) -> int:
    """The Helm rules for a command that runs *executable* itself (C6).

    --helm-major-version wins; else the major version of the program that will render, so
    the two always agree. A bare name is looked up on PATH, and only an absolute result is
    used (a relative PATH entry could pick up a file named helm from a downloaded chart).
    """
    if explicit is not None:
        return explicit
    program = executable if os.sep in executable else shutil.which(executable)
    if not program or (os.sep not in executable and not Path(program).is_absolute()):
        raise ValueTraceError(
            "Helm was not found. Install it, pass --helm-executable FILE, "
            "or choose the rules with --helm-major-version 3 or 4."
        )
    try:
        return _helm_major(program)
    except ValueTraceError as exc:
        raise ValueTraceError(f"{exc}. Choose with --helm-major-version 3 or 4.") from None


def _helm_major(helm_bin: str) -> int:
    """Ask one helm program for its major version; it contacts no cluster."""
    try:
        process = subprocess.run(
            [helm_bin, "version", "--template", "{{.Version}}"],
            text=True,
            capture_output=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ValueTraceError("Cannot determine configured Helm version") from None

    if process.returncode != 0:
        raise ValueTraceError("Cannot determine configured Helm version")
    match = re.search(r"v?(\d+)(?:\.|$)", process.stdout.strip())
    if not match or int(match.group(1)) not in (3, 4):
        raise ValueTraceError("Configured Helm version must be 3 or 4")
    return int(match.group(1))


def _print_warnings(result: TraceResult, denied_sources: list[DeniedSource]) -> None:
    if not (result.unknown or result.missing or denied_sources):
        return

    print("\nWARNINGS", file=sys.stderr)
    _print_unknown_warnings(result)
    for item in result.missing:
        print(
            terminal_safe(f"- Missing key '{item.key}' compared with {item.reference}"),
            file=sys.stderr,
        )
    for item in denied_sources:
        print(
            terminal_safe(f"- Denied source '{item.source}' matched pattern '{item.pattern}'"),
            file=sys.stderr,
        )


def _print_unknown_warnings(result: TraceResult) -> None:
    """Render unknown-key warnings without repeating identical source sets.

    Unknown entries stay source-specific in ``TraceResult`` and structured
    output.  For human stderr only, a group is compacted when every listed
    source has the exact same unknown key/suggestion set.  This represents the
    same source/key cross-product while making a repeated values-file mismatch
    readable.
    """
    by_source: dict[str, list[tuple[str, str | None]]] = {}
    for item in result.unknown:
        by_source.setdefault(item.source, []).append((item.key, item.suggestion))

    source_groups: dict[tuple[tuple[str, str | None], ...], list[str]] = {}
    for source, items in by_source.items():
        source_groups.setdefault(tuple(items), []).append(source)

    for items, sources in source_groups.items():
        if len(sources) == 1:
            for key, suggestion in items:
                message = f"- Unknown key '{key}' from {sources[0]}"
                if suggestion:
                    message += f"; did you mean '{suggestion}'?"
                print(terminal_safe(message), file=sys.stderr)
            continue

        noun = "key" if len(items) == 1 else "keys"
        source_noun = "source" if len(sources) == 1 else "sources"
        print(
            terminal_safe(
                f"- {len(items)} unknown {noun} in each of {len(sources)} {source_noun}:"
            ),
            file=sys.stderr,
        )
        print("  Sources:", file=sys.stderr)
        for source in sources:
            print(terminal_safe(f"    - {source}"), file=sys.stderr)
        print("  Keys:", file=sys.stderr)
        for key, suggestion in items:
            message = f"    - '{key}'"
            if suggestion:
                message += f"; did you mean '{suggestion}'?"
            print(terminal_safe(message), file=sys.stderr)


def _print_table(
    rows: list[dict[str, Any]],
    result: TraceResult,
    denied_sources: list[DeniedSource],
    source_policy_enabled: bool,
    wide: bool = False,
) -> None:
    headers = ("KEY", "FINAL VALUE", "SOURCE", "ASSIGNMENTS")
    # C3: a key name is never shortened (it is what you search for and copy); values and
    # sources are, unless --wide.
    limits = (None, None, None, None) if wide else (None, 36, 44, 11)
    rendered = [
        (
            terminal_safe(row["key"]),
            terminal_safe(_compact_value(row["value"])),
            terminal_safe(row["source"]),
            str(len(row["assignments"])),
        )
        for row in rows
    ]
    widths = [len(header) for header in headers]
    for row in rendered:
        for index, cell in enumerate(row):
            widest = max(widths[index], len(cell))
            limit = limits[index]
            widths[index] = widest if limit is None else min(widest, limit)

    def clipped(cell: str, width: int, keep_end: bool = False) -> str:
        if len(cell) <= width:
            return cell
        if keep_end:
            return "…" + cell[-max(0, width - 1) :]
        return cell[: max(0, width - 1)] + "…"

    print("HELM VALUETRACE")
    print("  ".join(header.ljust(widths[index]) for index, header in enumerate(headers)))
    print("  ".join("-" * width for width in widths))
    for row in rendered:
        print(
            "  ".join(
                clipped(cell, widths[index], keep_end=index == 2).ljust(widths[index])
                for index, cell in enumerate(row)
            )
        )

    overridden = sum(1 for row in rows if len(row["assignments"]) > 1)
    total = len(flatten_values(result.values))
    displayed = (
        f"{len(rows)} displayed of {total} final values"
        if len(rows) != total
        else f"{total} final values"
    )
    removed = _removed_rows(result)
    if removed:
        print("\nREMOVED BY NULL (Helm deletes a key set to null; it is not in the result)")
        width = max(len(row["key"]) for row in removed)
        for row in removed:
            print(f"{terminal_safe(row['key']).ljust(width)}  {terminal_safe(row['source'])}")
    summary = (
        f"\n{displayed}, {overridden} overridden values, "
        f"{len(result.unknown)} unknown keys, {len(result.missing)} missing reference keys"
    )
    if removed:
        summary += f", {len(removed)} removed by null"
    if source_policy_enabled:
        noun = "source" if len(denied_sources) == 1 else "sources"
        summary += f", {len(denied_sources)} denied {noun}"
    print(summary)
    _print_warnings(result, denied_sources)


def _removed_rows(result: TraceResult) -> list[dict[str, Any]]:
    """Keys removed by a user's null, with where it was written (B5)."""
    from .core import removed_by_null

    rows = []
    for path, assignment in removed_by_null(result):
        file = assignment.source if assignment.source_type == SourceType.VALUES_FILE else None
        rows.append(
            {
                "key": path_text(path),
                "path": list(path),
                "escaped_key": escaped_path(path),
                "source": assignment.location,
                "source_type": assignment.source_type.value,
                "file": file,
                "line": assignment.line,
                "column": assignment.column,
            }
        )
    return rows


def _print_structured(
    output: str,
    rows: list[dict[str, Any]],
    result: TraceResult,
    denied_sources: list[DeniedSource],
    selected_paths: list[PathKey] | None = None,
    template_diagnostics: dict[str, Any] | None = None,
) -> None:
    schema_error_rows = [
        {"key": e.key, "message": e.message, "schema_path": e.schema_path}
        for e in result.schema_errors
    ]
    document = {
        "values": rows,
        "unknown": _unknown_rows(result),
        "missing": _missing_rows(result),
        "denied_sources": _denied_source_rows(denied_sources),
        "schema_errors": schema_error_rows,
        "removed_by_null": _removed_rows(result),
    }
    if selected_paths:
        document["selected_paths"] = [path_text(path) for path in selected_paths]
    if template_diagnostics is not None:
        document["template_diagnostics"] = template_diagnostics
    if output == "json":
        print(json.dumps(document, indent=2, ensure_ascii=True, allow_nan=False))
    else:
        print(yaml.safe_dump(document, sort_keys=False, allow_unicode=False).rstrip())
    _print_warnings(result, denied_sources)


def _template_diagnostics(
    template_refs: dict[str, list[str]],
    template_locations: dict[str, list[tuple[str, int]]],
    result: TraceResult,
) -> dict[str, Any]:
    """Build the structured form of the static template analysis (--template-analysis).

    The scanner supplies paths and relative template filenames only.  This
    deliberately does not imply that Helm evaluates a reference at runtime.
    """
    from .analysis.templates import LIMITATIONS

    root_templates = sorted(template_refs.get("", []))
    findings: list[dict[str, Any]] = []
    if root_templates:
        findings.append(
            {
                "rule": "root-values-consumed",
                "severity": "info",
                "message": (
                    "Root .Values is consumed wholesale; child usage cannot be determined "
                    "statically."
                ),
                "templates": root_templates,
                "locations": [
                    {"template": template, "line": line}
                    for template, line in sorted(template_locations.get("", []))
                ],
            }
        )

    for path in sorted(key for key in template_refs if key):
        findings.append(
            {
                "rule": "static-values-reference",
                "severity": "info",
                "message": "Static .Values reference detected.",
                "path": path,
                "templates": sorted(template_refs[path]),
                "locations": [
                    {"template": template, "line": line}
                    for template, line in sorted(template_locations.get(path, []))
                ],
            }
        )

    all_value_keys = {path_text(p) for p in flatten_values(result.values)}
    used_keys = set(template_refs)
    unused_keys = {
        key
        for key in all_value_keys
        if not any(
            ref == "" or key == ref or key.startswith((ref + ".", ref + "[")) for ref in used_keys
        )
    }
    for path in sorted(unused_keys):
        findings.append(
            {
                "rule": "unused-value",
                "severity": "warning",
                "message": "Final value is not referenced by a static .Values expression.",
                "path": path,
            }
        )

    return {"limitations": list(LIMITATIONS), "findings": findings}


def _resolve_captured(
    args: argparse.Namespace,
    chart: Path,
    captured_values: tuple[Path, ...],
    *,
    subchart_discovery: bool = True,
    helm_major_version: int | None = None,
    source_labels: dict[Path, str] | None = None,
    policy_source_paths: list[Path] | None = None,
    schema_validator: Callable[[dict[str, Any], dict[str, Any]], list[Any]] | None = None,
) -> tuple[TraceResult, list[DeniedSource], list[Any]]:
    """Resolve and validate values for an already captured chart snapshot.

    Shared by the main command and diff; callers own presentation and exit policy.
    The keyword arguments are for diff: display labels for the sources, the paths
    --deny-source checks, an explicit Helm major version, and a schema validator.
    """
    chart_yaml = chart / "Chart.yaml"
    if not chart_yaml.is_file():
        raise ChartError("Chart.yaml not found in Helm-selected chart inputs; check .helmignore")
    try:
        metadata, _, _ = load_values_file(chart_yaml)
        if not all(
            isinstance(metadata.get(k), str) and metadata[k] for k in ("name", "apiVersion")
        ):
            raise ValueTraceError("missing required name or apiVersion")
    except ValueTraceError as exc:
        raise ChartError("Malformed Chart.yaml in selected chart inputs") from exc
    if helm_major_version is None:
        helm_major_version = _detect_helm_major_version(getattr(args, "helm_major_version", None))
    # Helm 3 reads only the first YAML document of each values file (chart,
    # subchart and -f files); Helm 4 merges all. With no known major every rule
    # is that of Helm 3, never a mix of both.
    from .parsers.yaml_loader import helm3_values_documents

    with (
        helm3_values_documents(helm_major_version != 4),
        tempfile.TemporaryDirectory(prefix="valuetrace-charts-") as unpacked,
    ):
        return _resolve_captured_values(
            args,
            chart,
            captured_values,
            subchart_discovery=subchart_discovery,
            helm_major_version=helm_major_version,
            source_labels=source_labels,
            policy_source_paths=policy_source_paths,
            schema_validator=schema_validator,
            unpack_to=Path(unpacked),
        )


def _resolve_captured_values(
    args: argparse.Namespace,
    chart: Path,
    captured_values: tuple[Path, ...],
    *,
    subchart_discovery: bool,
    helm_major_version: int | None,
    source_labels: dict[Path, str] | None,
    policy_source_paths: list[Path] | None,
    schema_validator: Callable[[dict[str, Any], dict[str, Any]], list[Any]] | None,
    unpack_to: Path,
) -> tuple[TraceResult, list[DeniedSource], list[Any]]:
    default_path = chart / "values.yaml"
    displayed_default_path = args.chart / "values.yaml"
    default_values, default_lines, default_cols = load_values_file(
        default_path, missing_ok=True, display_path=displayed_default_path
    )

    overrides = []
    for value_path, selected in zip(args.values, captured_values or args.values, strict=True):
        resolved = selected if captured_values is not None else selected.resolve()
        shown = values_label(value_path)
        values, lines, cols = load_values_file(resolved, display_path=Path(shown))
        label = source_labels.get(value_path, shown) if source_labels else shown
        overrides.append((values, label, lines, cols))
    denied_sources = _find_denied_sources(
        args.values if policy_source_paths is None else policy_source_paths, args.deny_source
    )

    reference_values = None
    reference_source = None
    if args.reference_values is not None:
        reference_path = args.reference_values.resolve()
        # A ValueTrace-only input, not a Helm values file: documents always merge.
        reference_values, _, _ref_cols = load_values_file(reference_path, first_document_only=False)
        reference_source = values_label(args.reference_values)

    all_set_entries = parse_all_set_arguments(
        set_args=args.set_values or [],
        set_string_args=args.set_string_values or [],
        set_file_args=args.set_file_values or [],
        set_json_args=args.set_json_values or [],
        set_literal_args=args.set_literal_values or [],
        helm_major_version=helm_major_version,
    )

    if args.deny_cli_overrides:
        for attribute, flag in (
            ("set_values", "--set"),
            ("set_string_values", "--set-string"),
            ("set_file_values", "--set-file"),
            ("set_json_values", "--set-json"),
            ("set_literal_values", "--set-literal"),
        ):
            for index, _ in enumerate(getattr(args, attribute) or [], 1):
                denied_sources.append(DeniedSource(f"{flag}[{index}]", "--deny-cli-overrides"))

    from .subcharts import discover_subcharts

    subcharts = (
        []
        if getattr(args, "local_dependencies", False) or not subchart_discovery
        else discover_subcharts(chart, displayed_chart=args.chart, unpack_to=unpack_to)
    )

    trace_options = {
        "default_values": default_values,
        "default_source": str(displayed_default_path),
        "default_lines": default_lines,
        "overrides": overrides,
        "set_arguments": (),
        "reference_values": reference_values,
        "reference_source": reference_source,
        "helm_major_version": helm_major_version,
        "default_cols": default_cols,
        "extra_set_entries": all_set_entries if all_set_entries else None,
        "subcharts": subcharts,
    }

    if getattr(args, "local_dependencies", False):
        from .subcharts import trace_local_values

        trace_options.pop("subcharts")
        result, subcharts, dependency_count = trace_local_values(chart, args.chart, trace_options)
        print(
            f"Validated local dependency scope: {len(subcharts)} enabled, "
            f"{dependency_count - len(subcharts)} disabled; one level, no downloads.",
            file=sys.stderr,
        )
    else:
        result = trace_values(**trace_options)
        subcharts = result.subcharts

    from .analysis.schema import load_schema
    from .analysis.schema import validate_values as validate_schema_values

    # A caller may pass its own validator (for example one with a time budget).
    validate: Callable[[dict[str, Any], dict[str, Any]], list[Any]] = (
        schema_validator or validate_schema_values
    )
    chart_schema = load_schema(chart)
    schema_errors = []
    if args.strict_schema and chart_schema is None:
        raise ValueTraceError("--strict-schema requires values.schema.json")
    if chart_schema is not None:
        schema_errors = validate(result.values, chart_schema)
        result.schema_errors = schema_errors
        if result.unknown and args.reference_values is None:
            result.unknown = [
                u
                for u in result.unknown
                if not (
                    _schema_permits_path(chart_schema, u.path)
                    if u.path is not None
                    else _schema_permits_key(chart_schema, u.key)
                )
            ]
    if args.reference_values is None:
        # B6: a key a template names directly is used, whatever values.yaml lists.
        from .analysis.templates import (
            referenced_keys,
            still_unknown,
            typos_in_lists,
            words_in_chart,
        )

        defaults = [((), default_values), *((s.path_prefix, s.values) for s in subcharts)]
        words = words_in_chart([chart, *(s.chart_dir for s in subcharts)])
        if result.unknown:
            result.unknown = still_unknown(result.unknown, referenced_keys(chart), defaults, words)
        result.unknown += typos_in_lists(result.history, defaults, words)

    from dataclasses import replace

    from .core import MISSING, _lookup

    for subchart in subcharts:
        child_schema = load_schema(subchart.chart_dir)
        child_values = _lookup(result.values, subchart.path_prefix)
        if child_schema is not None and child_values is not MISSING:
            for error in validate(child_values, child_schema):
                prefix = path_text(subchart.path_prefix)
                schema_errors.append(
                    replace(
                        error, key=prefix if error.key == "(root)" else prefix + "." + error.key
                    )
                )
    result.schema_errors = schema_errors
    return result, denied_sources, subcharts


@contextmanager
def _captured_chart_inputs(
    args: argparse.Namespace, chart: Path, *, archive: bool = False
) -> Iterator[tuple[Path, tuple[Path, ...]]]:
    """Capture the chart and the values files with size limits (a snapshot), as a context."""
    from .rendering.contracts import ExecutionLimits, RenderFailure, UnsafeChartLink
    from .rendering.inputs import capture_inputs
    from .subcharts import LocalDependencyError

    for path in args.values:
        # A missing -f file is a configuration error (exit 1), not a chart or
        # local-dependency layout problem: capture maps OSError to the latter.
        # exists() follows links: a dangling link is a missing values file too.
        if not path.exists():
            raise ValueTraceError(f"Values file not found: {path}. Check the path after -f")
        if path.is_dir():
            raise ValueTraceError(f"{path} is a folder; -f needs a values file")
        if not os.access(path, os.R_OK):
            raise ValueTraceError(f"Cannot read {path}: permission denied. Try: chmod u+r {path}")
    stack = ExitStack()
    try:
        # User-selected values files retain their explicit-input semantics,
        # including canonicalized links, independently of chart selection.
        selected = tuple(p.resolve() for p in args.values)
        inputs = stack.enter_context(
            capture_inputs(
                chart,
                (selected,),
                ExecutionLimits(),
                apply_helmignore=not archive,
                allow_packages=not getattr(args, "local_dependencies", False),
            )
        )
    except RenderFailure as error:
        stack.close()
        if (
            not getattr(args, "local_dependencies", False)
            and str(error) in ("UNSUPPORTED_INPUT_SYMLINK", "UNSUPPORTED_INPUT_FILE")
            and not (chart / "Chart.yaml").is_symlink()
        ):
            # Retain ordinary Trace's unsafe-input exit class (1). The
            # validated dependency mode and chart metadata use chart errors.
            detail = getattr(error, "detail", None)
            if detail:
                link = isinstance(error, UnsafeChartLink)
                kind = "Link not followed" if link else "File not read"
                raise ValueTraceError(f"{kind}: {detail}") from None
            raise ValueTraceError(str(error) + ": unsafe local chart input") from None
        raise ChartError(
            str(error) + ": require bounded regular chart inputs and valid Helm ignore "
            "patterns; explicit values files are selected separately."
        ) from None
    except OSError:
        # Only reading the inputs: an error while the caller works (such as a closed
        # pipe while printing) is not a chart layout problem.
        stack.close()
        raise LocalDependencyError("LOCAL_DEPENDENCY_LAYOUT_UNSUPPORTED") from None
    with stack:
        yield inputs.chart, inputs.configurations[0]


def _resolve_with_chart_dir(
    args: argparse.Namespace,
    chart: Path,
    *,
    archive: bool = False,
    helm_major_version: int | None = None,
    source_labels: dict[Path, str] | None = None,
    policy_source_paths: list[Path] | None = None,
    schema_validator: Callable[[dict[str, Any], dict[str, Any]], list[Any]] | None = None,
) -> tuple[TraceResult, list[DeniedSource], list[Any]]:
    """Capture the inputs, then resolve without printing; used by diff."""
    with _captured_chart_inputs(args, chart, archive=archive) as (snapshot, values):
        return _resolve_captured(
            args,
            snapshot,
            values,
            helm_major_version=helm_major_version,
            source_labels=source_labels,
            policy_source_paths=policy_source_paths,
            schema_validator=schema_validator,
            # Here (diff) subcharts are discovered only with --experimental-subcharts;
            # the main command always discovers them (the default, True).
            subchart_discovery=bool(getattr(args, "experimental_subcharts", False)),
        )


@contextmanager
def _chart_directory(chart_path: Path) -> Iterator[Path]:
    """Validate a local chart folder, or unpack an archive with size limits; for diff."""
    if _is_archive_path(chart_path):
        from .parsers.chart_loader import TgzChartLoader

        with TgzChartLoader(chart_path.resolve()) as chart_dir:
            yield chart_dir
        return

    chart = chart_path.resolve()
    _require_chart_directory(chart, str(chart_path))
    chart_yaml = chart / "Chart.yaml"
    try:
        metadata, _, _ = load_values_file(chart_yaml)
        if not all(
            isinstance(metadata.get(k), str) and metadata[k] for k in ("name", "apiVersion")
        ):
            raise ValueTraceError("missing required name or apiVersion")
    except ValueTraceError as exc:
        raise ChartError(f"Malformed Chart.yaml in {chart}") from exc

    yield chart


def _run_with_chart_dir(
    args: argparse.Namespace,
    chart: Path,
    captured_values: tuple[Path, ...] | None = None,
    *,
    archive: bool = False,
) -> int:
    """Execute the trace analysis against a resolved chart directory.

    Separated from run() so that TgzChartLoader can supply the temporary
    chart directory as a context-managed Path before calling this function.
    """
    if captured_values is None:
        with _captured_chart_inputs(args, chart, archive=archive) as (snapshot, values):
            return _run_with_chart_dir(args, snapshot, values, archive=archive)
    result, denied_sources, subcharts = _resolve_captured(args, chart, captured_values)
    schema_errors = result.schema_errors

    if args.no_redact:
        redact_patterns = None
    else:
        redact_patterns = list(DEFAULT_SENSITIVE_PATTERNS)
        if args.redact_patterns:
            redact_patterns.extend(args.redact_patterns)
        redact_patterns.extend("path:" + p for p in args.redact_path)
        redact_patterns = with_context(redact_patterns, result)

    rows = (
        []
        if args.subcommand == "explain"
        else _result_rows(result, args.only_overridden, redact_patterns=redact_patterns)
    )
    selected_paths = _selected_paths(args)
    if selected_paths:
        rows = _select_rows(rows, result, selected_paths)

    if args.subcommand == "explain":
        _print_explanation(args, result, redact_patterns)
        _print_warnings(result, denied_sources)
    elif args.output == "table":
        _print_table(
            rows,
            result,
            denied_sources,
            source_policy_enabled=bool(args.deny_source or args.deny_cli_overrides),
            wide=getattr(args, "wide", False),
        )
    else:
        template_diagnostics = None
        if args.template_analysis:
            # Structured findings with file and line (comments and strings skipped).
            from .analysis.templates import find_value_reference_locations

            locations = find_value_reference_locations(chart)
            location_refs = {
                path: sorted({template for template, _line in found})
                for path, found in locations.items()
            }
            template_diagnostics = _template_diagnostics(location_refs, locations, result)
        _print_structured(
            args.output, rows, result, denied_sources, selected_paths, template_diagnostics
        )

    if schema_errors:
        print("\nSCHEMA WARNINGS", file=sys.stderr)
        for err in schema_errors:
            print(terminal_safe(f"- [{err.key}] {err.message}"), file=sys.stderr)

    if args.template_analysis:
        from .analysis.templates import LIMITATIONS, find_value_references

        template_refs = find_value_references(chart)
        result.used_by_templates = template_refs

        all_value_keys = {path_text(p) for p in flatten_values(result.values)}
        used_keys = set(template_refs.keys())
        unused_keys = {
            key
            for key in all_value_keys
            if not any(
                ref == "" or key == ref or key.startswith((ref + ".", ref + "["))
                for ref in used_keys
            )
        }

        print("\nTEMPLATE ANALYSIS", file=sys.stderr)
        print("Limitations:", file=sys.stderr)
        for lim in LIMITATIONS:
            print(f"  - {lim}", file=sys.stderr)
        if "" in template_refs:
            print(
                "Root .Values is consumed wholesale; child usage cannot be determined "
                "statically. All values are potentially referenced.",
                file=sys.stderr,
            )
        if unused_keys:
            print(f"\nValues not referenced in templates ({len(unused_keys)}):", file=sys.stderr)
            for key in sorted(unused_keys):
                print(terminal_safe(f"  WARNING: {key}"), file=sys.stderr)

    if args.experimental_subcharts:
        print(
            "\nWARNING: --experimental-subcharts reads only the dependencies already in charts/.",
            file=sys.stderr,
        )
        if subcharts:
            print("Subcharts found:", file=sys.stderr)
            for subchart in subcharts:
                print(
                    terminal_safe(f"  {subchart.alias}: {subchart.source_label}"), file=sys.stderr
                )
        else:
            print("No pre-fetched subcharts found in charts/ directory.", file=sys.stderr)

    if denied_sources:
        return 2
    if args.strict_unknown and result.unknown:
        return 2
    if args.strict_reference and (result.unknown or result.missing):
        return 2
    if args.strict_schema and schema_errors:
        return 2
    return 0


def _print_explanation(
    args: argparse.Namespace, result: TraceResult, patterns: list[str] | None
) -> None:
    from .output.explain import format_explain
    from .parsers.set_parser import _parse_key_path

    key = args.explain_key
    if not key:
        raise ValueTraceError("'explain' requires a KEY argument")
    path = _parse_key_path(key, argument_name="--explain KEY")
    available = set(result.history) | set(getattr(result.history, "winners", {}))
    if path not in available:
        matches = [p for p in available if path_text(p) == key]
        if len(matches) == 1:
            path = matches[0]
        elif len(matches) > 1:
            raise ValueTraceError("Ambiguous key; escape literal dots and brackets")
    if path not in available and not any(p[: len(path)] == path for p in available):
        keys = [path_text(path) for path in flatten_values(result.values)]
        raise ValueTraceError(f"Key not found in chart values: {key!r}.{did_you_mean(key, keys)}")

    def redactor(value, name):
        return value if patterns is None else redact_value(value, name, patterns)

    print(format_explain(key, path, result, redactor, args.output))


def _is_archive_path(chart_path: Path) -> bool:
    """Return True if chart_path is an archive (.tgz, .tar.gz, or tarball)."""
    name = chart_path.name.lower()
    if name.endswith((".tgz", ".tar.gz")):
        return True
    try:
        import tarfile

        if chart_path.is_file() and tarfile.is_tarfile(chart_path):
            return True
    except OSError:
        pass
    return False


def _schema_permits_key(schema: dict[str, Any], dotted_key: str) -> bool:
    """Return True if the JSON Schema explicitly permits *dotted_key*.

    Walks the schema along each segment of the key. A segment is permitted only
    when the schema says so explicitly:

    * it is a ``properties`` entry, OR
    * it matches a ``patternProperties`` regex, OR
    * ``additionalProperties`` is ``true`` or a schema object.

    A key the schema does not mention (no ``additionalProperties``, or a node with
    no properties such as ``{"type": "object"}``) is not permitted, so the unknown
    report based on the chart defaults is kept. Local ``$ref`` (``#/...``) is
    resolved, and ``allOf``, ``anyOf`` and ``oneOf`` branches are searched; a
    remote ``$ref`` is never fetched and permits nothing. Array indexes are
    permitted: arrays are compared whole.
    """
    segments = dotted_key.replace("\\.", "\x00").split(".")
    return _schema_permits_path(schema, tuple(s.replace("\x00", ".") for s in segments))


def _schema_permits_path(schema: dict[str, Any], segments: tuple[str | int, ...]) -> bool:
    """Structured-path form of :func:`_schema_permits_key` (same rules).

    Works on path segments, so a literal dotted key such as ``"literal.map"``
    stays one segment; display text is never parsed back into a path here.
    """
    return _schema_node_permits(schema, tuple(segments), schema, 0)


_SCHEMA_DEPTH_LIMIT = 64


def _schema_node_permits(node: Any, segments: tuple[str | int, ...], root: Any, depth: int) -> bool:
    """True if one of the schema branches at *node* explicitly allows *segments*."""
    if not segments:
        return True
    if depth > _SCHEMA_DEPTH_LIMIT:
        return False
    import re as _re

    segment, rest = segments[0], segments[1:]
    for branch in _schema_branches(node, root):
        if branch is True:
            return True
        if not isinstance(branch, dict):
            continue
        if isinstance(segment, int) or segment.lstrip("-").isdigit():
            items = branch.get("items", branch.get("prefixItems"))
            if items is None or items is True:
                return True  # arrays are compared whole; nothing to check inside
            if isinstance(items, list):
                if any(_schema_node_permits(item, rest, root, depth + 1) for item in items):
                    return True
            elif _schema_node_permits(items, rest, root, depth + 1):
                return True
            continue
        properties = branch.get("properties")
        if isinstance(properties, dict) and segment in properties:
            if _schema_node_permits(properties[segment], rest, root, depth + 1):
                return True
            continue
        pattern_properties = branch.get("patternProperties")
        matched = False
        if isinstance(pattern_properties, dict):
            for pattern, child in pattern_properties.items():
                try:
                    found = _re.search(pattern, segment)
                except (_re.error, TypeError):
                    continue
                if found:
                    matched = True
                    if _schema_node_permits(child, rest, root, depth + 1):
                        return True
        if matched:
            continue
        extra = branch.get("additionalProperties")
        if extra is True:
            return True
        if isinstance(extra, dict) and _schema_node_permits(extra, rest, root, depth + 1):
            return True
    return False


def _schema_branches(node: Any, root: Any) -> list[Any]:
    """*node* and every schema it stands for: local ``$ref`` targets and the branches of
    ``allOf``, ``anyOf`` and ``oneOf``, flattened. A remote or broken ``$ref`` adds
    nothing, so the key it would cover stays reported. Reference loops end."""
    found: list[Any] = []
    seen: set[int] = set()
    pending = [node]
    while pending and len(found) < 1000:
        current = pending.pop()
        if isinstance(current, bool):
            found.append(current)
            continue
        if not isinstance(current, dict) or id(current) in seen:
            continue
        seen.add(id(current))
        found.append(current)
        ref = current.get("$ref")
        if isinstance(ref, str):
            target = _local_schema_ref(root, ref)
            if target is not None:
                pending.append(target)
        for combinator in ("allOf", "anyOf", "oneOf"):
            branches = current.get(combinator)
            if isinstance(branches, list):
                pending.extend(reversed(branches))
    return found


def _local_schema_ref(root: Any, ref: str) -> Any:
    """Resolve ``#`` or ``#/a/b`` (JSON Pointer) inside *root*; None for anything else."""
    if ref == "#":
        return root
    if not ref.startswith("#/"):
        return None
    from urllib.parse import unquote

    target = root
    for token in ref[2:].split("/"):
        token = unquote(token).replace("~1", "/").replace("~0", "~")
        if isinstance(target, dict) and token in target:
            target = target[token]
        elif isinstance(target, list) and token.isdigit() and int(token) < len(target):
            target = target[int(token)]
        else:
            return None
    return target


def _require_chart_directory(chart: Path, typed: str) -> None:
    fix = "Give the folder that contains Chart.yaml, or a packaged .tgz chart"
    if not chart.is_dir():
        if chart.exists():
            raise ValueTraceError(f"Chart directory not found: {chart} is a file. {fix}")
        hint = did_you_mean(typed, COMMANDS) if "/" not in typed else ""
        raise ValueTraceError(f"Chart directory not found: {chart}.{hint} {fix}")
    if not (chart / "Chart.yaml").is_file():
        raise ChartError(f"Chart.yaml not found in: {chart}. {fix}")


def run(args: argparse.Namespace) -> int:
    if args.explain_option is not None:
        if args.subcommand is not None:
            raise ValueTraceError("Use either --explain KEY or explain KEY")
        args.subcommand, args.explain_key = "explain", args.explain_option
    if args.selected_paths and args.subcommand == "explain":
        raise ValueTraceError(
            "--path cannot be used with --explain; --explain already selects one key"
        )
    if args.strict_reference and args.reference_values is None:
        raise ValueTraceError("--strict-reference requires --reference-values FILE")

    from .parsers.set_parser import _parse_key_path

    for redact_path in args.redact_path:
        _parse_key_path(redact_path, argument_name="--redact-path")
    _selected_paths(args)
    chart_path = args.chart
    is_archive = _is_archive_path(chart_path)

    if is_archive:
        if args.local_dependencies:
            from .subcharts import LocalDependencyError

            raise LocalDependencyError("LOCAL_DEPENDENCY_LAYOUT_UNSUPPORTED")
        from .parsers.chart_loader import TgzChartLoader

        with TgzChartLoader(chart_path.resolve()) as chart_dir:
            if args.subcommand == "explain":
                return _run_with_chart_dir(args, chart_dir, archive=True)
            if args.subcommand is not None:
                raise ValueTraceError(
                    f"Unknown subcommand: {args.subcommand!r}. Did you mean 'explain'?"
                )
            return _run_with_chart_dir(args, chart_dir, archive=True)

    chart = chart_path.resolve()
    _require_chart_directory(chart, str(chart_path))
    if args.subcommand == "explain":
        return _run_with_chart_dir(args, chart)
    if args.subcommand is not None:
        raise ValueTraceError(f"Unknown subcommand: {args.subcommand!r}. Did you mean 'explain'?")
    return _run_with_chart_dir(args, chart)


def _selected_paths(args: argparse.Namespace) -> list[PathKey]:
    """Parse --path selectors; no attribute means no selection."""
    from .parsers.set_parser import _parse_key_path

    return [
        _parse_key_path(path, argument_name="--path")
        for path in getattr(args, "selected_paths", None) or []
    ]


def parse_cli_args(
    parser: argparse.ArgumentParser, argv: list[str] | None = None
) -> argparse.Namespace:
    """Parse CLI arguments allowing flags to appear before or after subcommands."""
    args, unknown = parser.parse_known_intermixed_args(argv)
    if unknown:
        parser.error("unrecognized arguments: " + " ".join(unknown))
    return args


def main(argv: list[str] | None = None) -> int:
    from .console import run_main

    return run_main(_main, argv)


def _main(argv: list[str] | None = None) -> int:
    from .parsers.yaml_loader import collect_rounded_numbers

    with collect_rounded_numbers() as rounded:
        code = _dispatch(argv)
    for file, line, key in dict.fromkeys(rounded):
        print(terminal_safe(f"Warning: {file}:{line}: {key}: {ROUNDED_NUMBER}"), file=sys.stderr)
    return code


ROUNDED_NUMBER = (
    "Helm does not keep this integer exactly (above 2^53 it becomes the nearest float; "
    "a hex, octal or binary number beyond 64 bits stays text). Quote it to keep it exact."
)


def _dispatch(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        arguments = list(sys.argv[1:] if argv is None else argv)
        if arguments[:1] == ["render-check"]:
            from .rendering.cli import run_render_check

            return run_render_check(arguments[1:])
        if arguments[:1] == ["impact"]:
            from .impact.cli import run_impact

            return run_impact(arguments[1:])
        if arguments[:1] == ["diagnose"]:
            from .diagnostics.cli import run_diagnose

            return run_diagnose(arguments[1:])
        if arguments[:1] == ["whynot"]:
            from .whynot.cli import run_whynot

            return run_whynot(arguments[1:])
        if arguments[:1] == ["diff"]:
            from .diff_cli import main as run_diff

            return run_diff(arguments[1:])
        if arguments[:1] == ["autopsy"]:
            from .autopsy.cli import run_autopsy

            return run_autopsy(arguments[1:])
        args = parse_cli_args(parser, arguments)
        return run(args)
    except ChartError as exc:
        print(terminal_safe(f"Error: {exc}"), file=sys.stderr)
        return 3
    except ValueTraceError as exc:
        print(terminal_safe(f"Error: {exc}"), file=sys.stderr)
        return 1
    except BrokenPipeError:
        raise  # the reader stopped early; main() ends quietly
    except Exception:
        print(
            "Internal error: analysis failed (details suppressed to protect values)",
            file=sys.stderr,
        )
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
