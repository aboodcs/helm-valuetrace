"""The only module that imports the ValueTrace engine (``helm_valuetrace``).

Everything the TUI needs from the engine is re-exported here so that engine drift
is detected in one place (``check_engine``) and tests can assert the contract.
The TUI never implements merge, precedence or provenance logic itself.

Engine surface used:
  public   core.trace_values, core.final_assignment, core.flatten_values,
           core.load_values_file, models.*, analysis.secrets.redact_value,
           analysis.schema.*, parsers.set_parser.parse_all_set_arguments,
           parsers.yaml_loader.helm3_values_documents,
           subcharts.discover_subcharts,
           output.explain.format_explain, output.safety.*
  private  cli._schema_permits_key, cli._find_denied_sources (orchestration
           helpers that only exist inside the engine CLI module)

Compatibility: a 0.3.0 pre-release of this repository, plus a
feature check that every callable above exists (``REQUIRED_FEATURES``).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass

# Pre-releases of this repository's engine line (e.g. 0.3.0rc6.dev15); whether one
# really fits is then established by feature detection below. Engine 0.2.x lacks the
# functions that follow Helm's dependency and multi-document rules.
PRERELEASE_LINE = (0, 3, 0)
SUPPORTED_TEXT = "0.3.0 pre-releases"
INSTALL_HINT = (
    "Install the ValueTrace engine (helm-valuetrace, a 0.3.0 pre-release) in the same\n"
    "Python environment as valuetrace-tui:\n"
    "  pip install helm-valuetrace\n"
    "For development, from a checkout of this repository (run in its root folder):\n"
    "  pip install -e ."
)

try:  # pragma: no cover - exercised implicitly by every test
    import helm_valuetrace
    from helm_valuetrace.analysis.schema import load_schema
    from helm_valuetrace.analysis.schema import validate_values as validate_schema_values
    from helm_valuetrace.analysis.secrets import (
        DEFAULT_SENSITIVE_PATTERNS,
        REDACTED,
        hides_next_item,
        is_secret_entry,
        looks_like_secret,
        redact_value,
        with_context,
    )
    from helm_valuetrace.analysis.templates import (
        find_value_references,
        referenced_keys,
        still_unknown,
        typos_in_lists,
        words_in_chart,
    )
    from helm_valuetrace.cli import _is_archive_path as is_chart_archive
    from helm_valuetrace.cli_errors import SafeArgumentParser
    from helm_valuetrace.core import (
        final_assignment,
        flatten_values,
        load_values_file,
        removed_by_null,
        trace_values,
    )
    from helm_valuetrace.exceptions import ChartError, ValueTraceError
    from helm_valuetrace.models import (
        Assignment,
        DeniedSource,
        PathKey,
        SourceType,
        SubchartInfo,
        TraceResult,
        path_text,
    )
    from helm_valuetrace.output.explain import format_explain
    from helm_valuetrace.output.safety import escaped_path, terminal_safe
    from helm_valuetrace.parsers.chart_loader import TgzChartLoader
    from helm_valuetrace.parsers.set_parser import parse_all_set_arguments
    from helm_valuetrace.parsers.yaml_loader import collect_rounded_numbers, helm3_values_documents
    from helm_valuetrace.rendering.contracts import UnsafeChartLink
    from helm_valuetrace.rendering.inputs import chart_file
    from helm_valuetrace.subcharts import discover_subcharts
    from helm_valuetrace.values_args import (
        SetFile,
        ValuesFile,
        ValuesFiles,
        is_piped,
        stdin_was_read,
        values_label,
    )

    ENGINE_IMPORT_ERROR: str | None = None
except ImportError as exc:  # pragma: no cover
    ENGINE_IMPORT_ERROR = f"{type(exc).__name__}: {exc}"
    SafeArgumentParser = argparse.ArgumentParser


@dataclass(frozen=True)
class EngineStatus:
    ok: bool
    version: str | None
    message: str


# Every engine callable the TUI uses, checked by name so a renamed or removed
# function is reported clearly instead of failing later inside a screen.
REQUIRED_FEATURES: tuple[tuple[str, str], ...] = (
    ("helm_valuetrace.core", "trace_values"),
    ("helm_valuetrace.core", "final_assignment"),
    ("helm_valuetrace.core", "removed_by_null"),
    ("helm_valuetrace.values_args", "ValuesFiles"),
    ("helm_valuetrace.values_args", "SetFile"),
    ("helm_valuetrace.values_args", "ValuesFile"),
    ("helm_valuetrace.values_args", "is_piped"),
    ("helm_valuetrace.values_args", "stdin_was_read"),
    ("helm_valuetrace.parsers.chart_loader", "TgzChartLoader"),
    ("helm_valuetrace.cli", "_is_archive_path"),
    ("helm_valuetrace.analysis.templates", "referenced_keys"),
    ("helm_valuetrace.analysis.templates", "still_unknown"),
    ("helm_valuetrace.analysis.templates", "typos_in_lists"),
    ("helm_valuetrace.analysis.templates", "words_in_chart"),
    ("helm_valuetrace.rendering.inputs", "chart_file"),
    ("helm_valuetrace.rendering.contracts", "UnsafeChartLink"),
    ("helm_valuetrace.values_args", "values_label"),
    ("helm_valuetrace.core", "flatten_values"),
    ("helm_valuetrace.core", "load_values_file"),
    ("helm_valuetrace.models", "path_text"),
    ("helm_valuetrace.analysis.secrets", "redact_value"),
    ("helm_valuetrace.analysis.secrets", "with_context"),
    ("helm_valuetrace.analysis.secrets", "looks_like_secret"),
    ("helm_valuetrace.analysis.secrets", "is_secret_entry"),
    ("helm_valuetrace.analysis.secrets", "hides_next_item"),
    ("helm_valuetrace.analysis.schema", "load_schema"),
    ("helm_valuetrace.analysis.templates", "find_value_references"),
    ("helm_valuetrace.analysis.schema", "validate_values"),
    ("helm_valuetrace.parsers.set_parser", "parse_all_set_arguments"),
    ("helm_valuetrace.parsers.yaml_loader", "helm3_values_documents"),
    ("helm_valuetrace.parsers.yaml_loader", "collect_rounded_numbers"),
    ("helm_valuetrace.subcharts", "discover_subcharts"),
    ("helm_valuetrace.output.explain", "format_explain"),
    ("helm_valuetrace.output.safety", "escaped_path"),
    ("helm_valuetrace.output.safety", "terminal_safe"),
    ("helm_valuetrace.cli_errors", "SafeArgumentParser"),
    ("helm_valuetrace.cli", "_schema_permits_key"),
    ("helm_valuetrace.cli", "_find_denied_sources"),
)


def missing_features() -> list[str]:
    """Return ``module.name`` for each required engine callable that is absent."""
    import importlib

    missing = []
    for module_name, name in REQUIRED_FEATURES:
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            missing.append(f"{module_name}.{name}")
            continue
        if not callable(getattr(module, name, None)):
            missing.append(f"{module_name}.{name}")
    return missing


def _is_prerelease_of(text: str, line: tuple[int, int, int]) -> bool:
    """True for e.g. 0.3.0rc6.dev15 / 0.3.0a1 / 0.3.0.dev2 when ``line`` is (0, 3, 0)."""
    import re

    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)((?:a|b|rc)\d+)?(\.dev\d+)?", text.strip())
    if not match or not (match.group(4) or match.group(5)):
        return False
    return tuple(int(part) for part in match.group(1, 2, 3)) == line


def check_engine() -> EngineStatus:
    """Verify that a compatible engine is importable and exposes what we use."""
    if ENGINE_IMPORT_ERROR is not None:
        return EngineStatus(
            False,
            None,
            f"ValueTrace engine not importable ({ENGINE_IMPORT_ERROR}).\n{INSTALL_HINT}",
        )
    version = getattr(helm_valuetrace, "__version__", "0")
    if not _is_prerelease_of(version, PRERELEASE_LINE):
        return EngineStatus(
            False,
            version,
            f"Incompatible helm-valuetrace {version}; this preview supports "
            f"{SUPPORTED_TEXT}.\n{INSTALL_HINT}",
        )
    missing = missing_features()
    if missing:
        return EngineStatus(
            False,
            version,
            "Engine is missing required functions: " + ", ".join(missing) + f"\n{INSTALL_HINT}",
        )
    return EngineStatus(True, version, f"helm-valuetrace {version}")


def find_denied_sources(values_files: list, deny: list):
    """Engine helper behind --deny-source (the only place that touches the engine's private CLI)."""
    from helm_valuetrace import cli as engine_cli

    return engine_cli._find_denied_sources(values_files, deny)


def schema_permits_key(schema, key, path=None) -> bool:
    """True if the chart's values.schema.json allows ``key`` (engine private helper).

    ``path`` is the unknown item's structured path when the engine provides it;
    display keys do not escape literal dots, so the path is preferred.
    """
    from helm_valuetrace import cli as engine_cli

    by_path = getattr(engine_cli, "_schema_permits_path", None)
    if path is not None and by_path is not None:
        return by_path(schema, tuple(path))
    return engine_cli._schema_permits_key(schema, key)
