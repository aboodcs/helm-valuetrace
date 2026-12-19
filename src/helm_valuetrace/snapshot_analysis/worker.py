"""Private trusted worker: prepared snapshots are read as data, never imported/executed."""

from __future__ import annotations

import argparse
import errno
import json
import math
import os
import socket
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path

from helm_valuetrace._analysis_budget import AnalysisLimitError, ProcessingBudget, budget_scope
from helm_valuetrace.exceptions import ChartError, ValueTraceError

from .filesystem import SnapshotReader, descriptor_support, relative_parts
from .models import AnalysisLimits, AnalysisOutcome
from .report import comparison_report, failure_report

RESOURCE_EXIT = 75


def validate_schema(values, schema):
    from helm_valuetrace.analysis.schema import _validate

    try:
        return _validate(values, schema)
    except ValueTraceError as exc:
        if str(exc) == "Schema validation error limit exceeded":
            raise AnalysisLimitError("VALIDATION_ERRORS_LIMIT") from None
        raise


def enforcement(limits):
    flags = {
        "process": True,
        "wall_time": True,
        "memory": False,
        "descriptor_filesystem": descriptor_support(),
        "os_filesystem_sandbox": False,
        "os_network_sandbox": False,
    }
    try:
        import resource

        memory = limits.memory_bytes
        inherited = resource.getrlimit(resource.RLIMIT_AS)[1]
        if inherited != resource.RLIM_INFINITY:
            memory = min(memory, inherited)
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
        cpu = max(1, math.ceil(limits.execution_seconds))
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        flags["memory"] = True
    except (ImportError, AttributeError, OSError, ValueError):
        if limits.require_memory_enforcement:
            raise RuntimeError("RESOURCE_ENFORCEMENT_UNAVAILABLE") from None
    if not flags["descriptor_filesystem"]:
        raise RuntimeError("FILESYSTEM_ENFORCEMENT_UNAVAILABLE")
    return flags


def _deny_network(*_args, **_kwargs):
    raise OSError("Network unavailable to snapshot analysis")


def prepare(config, reader, budget):
    from helm_valuetrace.parsers.set_parser import (
        _split_assignments,
        _split_key_value,
        _unescape_value,
    )

    chart = reader.copy_chart(config["chart"])
    values = []
    labels = {}
    for relative in config["values"]:
        parts = relative_parts(relative)
        path = reader.copy_file(parts)
        values.append(path)
        labels[path] = "snapshot/" + "/".join(parts)
    reference = (
        reader.copy_file(relative_parts(config["reference_values"]))
        if config["reference_values"]
        else None
    )
    setters = config["setters"].copy()
    for arguments in setters.values():
        for argument in arguments:
            size = len(argument.encode("utf-8"))
            if size > budget.max_file_bytes:
                budget.fail("SETTER_BYTES_LIMIT")
            budget.add_bytes(size)
    rewritten = []
    for argument in setters["set_file"]:
        assignments = []
        for assignment in _split_assignments(argument):
            key, filename = _split_key_value(assignment)
            parts = relative_parts(_unescape_value(filename))
            path = reader.copy_file(parts)
            # Existing parser expects escaped literal commas/backslashes in filenames.
            escaped = str(path).replace("\\", "\\\\").replace(",", "\\,")
            assignments.append(key + "=" + escaped)
        rewritten.append(",".join(assignments))
    setters["set_file"] = rewritten
    return chart, values, labels, reference, setters


def validate_dependency_paths(chart):
    """The resolver may use dependency names in paths; preflight these data fields."""
    from helm_valuetrace.parsers.yaml_loader import load_values_file

    for metadata in chart.rglob("Chart.yaml"):
        document, _, _ = load_values_file(metadata)
        dependencies = document.get("dependencies")
        if dependencies is None:
            dependencies = []
        if not isinstance(dependencies, list):
            raise ChartError("INVALID_DEPENDENCY_METADATA")
        for dependency in dependencies:
            if not isinstance(dependency, dict):
                raise ChartError("INVALID_DEPENDENCY_METADATA")
            for key in ("name", "alias"):
                value = dependency.get(key)
                if value is None and key == "alias":
                    continue
                if (
                    not isinstance(value, str)
                    or value in ("", ".", "..")
                    or "/" in value
                    or "\\" in value
                    or "\x00" in value
                ):
                    raise ChartError("UNSAFE_DEPENDENCY_PATH")


def resolve(config, prepared, policy, major, experimental):
    from helm_valuetrace.cli import _chart_directory, _resolve_with_chart_dir

    chart, values, labels, reference, setters = prepared
    args = argparse.Namespace(
        chart=Path(config.get("logical_chart") or "chart"),
        values=values,
        reference_values=reference,
        deny_source=policy["deny_sources"],
        deny_cli_overrides=policy["deny_cli_overrides"],
        strict_schema=policy["strict_schema"],
        experimental_subcharts=experimental,
        helm_major_version=str(major),
        **{family + "_values": arguments for family, arguments in setters.items()},
    )
    with _chart_directory(chart) as directory:
        validate_dependency_paths(directory)
        # Schema evaluation is already isolated by this worker's time/memory budget.
        # Reuse the same validator/registry without creating an unconstrained child.
        trace, denied, subcharts = _resolve_with_chart_dir(
            args,
            directory,
            helm_major_version=major,
            source_labels=labels,
            policy_source_paths=[
                Path("/".join(relative_parts(value))) for value in config["values"]
            ],
            schema_validator=validate_schema,
        )
    failed = bool(
        denied
        or (policy["strict_unknown"] and trace.unknown)
        or (policy["strict_schema"] and trace.schema_errors)
        or (policy["strict_reference"] and (trace.unknown or trace.missing))
    )
    counts = {
        "unknown_keys": len(trace.unknown),
        "missing_reference_keys": len(trace.missing),
        "schema_errors": len(trace.schema_errors),
        "denied_sources": len(denied),
        "subcharts": len(subcharts),
        "failed": failed,
        "status": "violations"
        if failed
        else "warnings"
        if trace.unknown or trace.schema_errors or trace.missing
        else "passed",
    }
    return trace, counts


def process(request, limits, budget, flags, private_root):
    from helm_valuetrace.core import _path_exists
    from helm_valuetrace.diff import compare_traces
    from helm_valuetrace.parsers.set_parser import _parse_key_path

    socket.getaddrinfo = _deny_network
    socket.create_connection = _deny_network
    socket.socket = _deny_network
    selectors = tuple(_parse_key_path(path) for path in request["paths"])
    policy = request["policy"]
    configs = [request["base"], request["head"]]
    majors = [config["helm_major_version"] for config in configs]
    if policy["strict_reference"] and not all(config["reference_values"] for config in configs):
        raise ValueTraceError("MISSING_REFERENCE_INPUT")
    with ExitStack() as stack:
        private = Path(private_root)
        readers = []
        prepared = []
        for side, config in zip(("base", "head"), configs, strict=True):
            reader = SnapshotReader(config["root"], private / side, budget)
            stack.callback(reader.close)
            readers.append(reader)
            prepared.append(prepare(config, reader, budget))
        for reader in readers:
            reader.verify()
        traces, validation = [], []
        for config, inputs, major in zip(configs, prepared, majors, strict=True):
            trace, counts = resolve(
                config, inputs, policy, major, request["experimental_subcharts"]
            )
            budget.resolved(trace.values)
            traces.append(trace)
            validation.append(counts)
        if any(
            not (_path_exists(traces[0].values, path) or _path_exists(traces[1].values, path))
            for path in selectors
        ):
            raise ValueTraceError("INVALID_PATH_FILTER")
        # Physical root labels are implementation details, even if copied into values.
        literals = [private_root, *request.get("redact_literals", ())]
        for config in configs:
            literals.extend((config["root"], os.path.realpath(config["root"])))
        result = compare_traces(
            *traces,
            selected_paths=selectors,
            redact_patterns=request["redact_patterns"],
            redact_paths=request["redact_paths"],
            redact_literals=literals,
        )
        return comparison_report(
            result,
            validation,
            majors,
            flags,
            limits,
            budget,
            filter_count=len(selectors),
            experimental_subcharts=request["experimental_subcharts"],
        )


def main(control_limits, private_root):
    flags = None
    majors = (None, None)
    budget = None
    try:
        limits = AnalysisLimits(**control_limits)
        limits.validate()
        flags = enforcement(limits)
        # All resolver temporary files are parent-owned, including extracted charts.
        tempfile.tempdir = private_root
        request = json.load(sys.stdin)
        if request["limits"] != control_limits:
            raise ValueTraceError("INVALID_WORKER_CONFIGURATION")
        majors = (request["base"]["helm_major_version"], request["head"]["helm_major_version"])
        budget = ProcessingBudget(
            limits.max_input_files,
            limits.max_total_input_bytes,
            limits.max_file_bytes,
            limits.max_resolved_keys,
            limits.max_assignment_events,
            limits.max_nesting_depth,
        )
        with budget_scope(budget):
            encoded = process(request, limits, budget, flags, private_root)
    except MemoryError:
        # Avoid depending on allocations being available after address-space exhaustion.
        os._exit(RESOURCE_EXIT)
    except AnalysisLimitError as exc:
        encoded = failure_report(
            AnalysisOutcome.RESOURCE_LIMIT,
            budget.exceeded
            or (
                "VALIDATION_ERRORS_LIMIT"
                if str(exc) == "VALIDATION_ERRORS_LIMIT"
                else "PROCESSING_LIMIT"
            ),
            majors=majors,
            enforcement=flags,
        )
    except ChartError:
        outcome = (
            AnalysisOutcome.RESOURCE_LIMIT
            if budget and budget.exceeded
            else AnalysisOutcome.CHART_ERROR
        )
        encoded = failure_report(
            outcome,
            budget.exceeded if budget and budget.exceeded else "INVALID_CHART_INPUT",
            majors=majors,
            enforcement=flags,
        )
    except OSError as exc:
        resource_failure = exc.errno in (
            errno.ENOMEM,
            errno.EMFILE,
            errno.ENFILE,
            errno.ENOSPC,
            errno.EFBIG,
        )
        encoded = failure_report(
            AnalysisOutcome.RESOURCE_LIMIT if resource_failure else AnalysisOutcome.INVALID_INPUT,
            "OS_RESOURCE_LIMIT" if resource_failure else "INVALID_SNAPSHOT_INPUT",
            majors=majors,
            enforcement=flags,
        )
    except ValueTraceError:
        code = budget.exceeded if budget and budget.exceeded else "INVALID_SNAPSHOT_INPUT"
        outcome = (
            AnalysisOutcome.RESOURCE_LIMIT
            if budget and budget.exceeded
            else AnalysisOutcome.INVALID_INPUT
        )
        encoded = failure_report(outcome, code, majors=majors, enforcement=flags)
    except Exception:
        encoded = failure_report(
            AnalysisOutcome.INTERNAL_ERROR, "ANALYSIS_FAILED", majors=majors, enforcement=flags
        )
    sys.stdout.write(encoded)
    sys.stdout.flush()
