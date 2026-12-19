"""Shared bounded resolution and rendering controls for captured local experiments."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from helm_valuetrace.core import load_values_file, trace_values
from helm_valuetrace.rendering.contracts import RenderFailure, RenderRequest, RenderResult
from helm_valuetrace.rendering.reproducibility import validate_observation_controls
from helm_valuetrace.rendering.semantic import canonical

from .graph import ImpactFailure
from .models import Diagnostic


class ValueBudget:
    def __init__(self):
        self.nodes = 0
        self.bytes = 0

    def charge(self, value: Any, depth=0):
        self.nodes += 1
        if self.nodes > 100000 or depth > 64:
            raise ImpactFailure(Diagnostic.VALUE_LIMIT)
        if isinstance(value, dict):
            self.bytes += 2
            for key, child in value.items():
                self.bytes += len(canonical(key)) + 2
                self.charge(child, depth + 1)
        elif isinstance(value, list):
            self.bytes += len(value) + 2
            for child in value:
                self.charge(child, depth + 1)
        else:
            self.bytes += len(canonical(value))
        if self.bytes > 8 * 1024 * 1024:
            raise ImpactFailure(Diagnostic.VALUE_LIMIT)


def resolve_configurations(
    chart: Path,
    files: tuple[tuple[Path, ...], ...],
    labels: tuple[tuple[Path, ...], ...],
    helm_major_version: int,
    default_source: str,
    *,
    local_dependencies: bool = False,
):
    metadata, _, _ = load_values_file(chart / "Chart.yaml")
    if metadata.get("type", "application") != "application":
        raise ImpactFailure(Diagnostic.UNSUPPORTED_CHART)
    has_dependencies = metadata.get("dependencies") or (
        (chart / "charts").exists() and any((chart / "charts").iterdir())
    )
    if has_dependencies and not local_dependencies:
        raise ImpactFailure(Diagnostic.DEPENDENCY_MODE_REQUIRED)
    default_file = chart / "values.yaml"
    defaults, lines, cols = (
        load_values_file(default_file) if default_file.is_file() else ({}, {}, {})
    )
    budget = ValueBudget()
    traces = []
    for captured, original in zip(files, labels, strict=True):
        budget.charge(defaults)
        overrides = []
        for path, label in zip(captured, original, strict=True):
            values, locations, _columns = load_values_file(path)
            budget.charge(values)
            overrides.append((values, str(label), locations))
        options = {
            "default_values": defaults,
            "default_source": default_source,
            "default_lines": lines,
            "overrides": overrides,
            "helm_major_version": helm_major_version,
            "default_cols": cols,
        }
        if local_dependencies:
            from helm_valuetrace.subcharts import LocalDependencyError, trace_local_values

            try:
                result, _enabled, _count = trace_local_values(
                    chart, Path(default_source).parent, options
                )
            except LocalDependencyError as error:
                raise ImpactFailure(Diagnostic(error.code)) from None
        else:
            result = trace_values(**options)
        budget.charge(result.values)
        traces.append(result)
    return tuple(traces)


def validate_controls(
    render: RenderRequest, helm_major_version: int, before: RenderResult, after: RenderResult
):
    actual = before.helm_version
    match = re.fullmatch(r"v?([34])\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.+-]+)?", actual or "")
    if not match or int(match.group(1)) != helm_major_version:
        raise ImpactFailure(Diagnostic.HELM_MAJOR_MISMATCH)
    if (actual, canonical(before.context)) != (after.helm_version, canonical(after.context)):
        raise ImpactFailure(Diagnostic.CONTROL_MISMATCH)
    if render.expected_helm_version and actual.lstrip("v") != render.expected_helm_version.lstrip(
        "v"
    ):
        raise ImpactFailure(Diagnostic.CONTROL_MISMATCH)
    try:
        validate_observation_controls(before, render)
        validate_observation_controls(after, render)
    except (RenderFailure, TypeError, ValueError):
        raise ImpactFailure(Diagnostic.CONTROL_MISMATCH) from None
