"""Deterministic Boolean discovery from the existing effective values/provenance."""

from __future__ import annotations

import re

from helm_valuetrace.analysis.templates import find_value_references
from helm_valuetrace.core import final_assignment, load_values_file
from helm_valuetrace.impact.graph import capture_provenance
from helm_valuetrace.models import SourceType

from .models import CandidateMutation, Exclusion

SEGMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,127}")


def safe_path(path: tuple) -> bool:
    return (
        bool(path)
        and len(path) <= 32
        and all(isinstance(p, str) and SEGMENT.fullmatch(p) for p in path)
    )


def mapping_leaves(value, prefix=()):
    if isinstance(value, dict):
        for key in sorted(value):
            yield from mapping_leaves(value[key], (*prefix, key))
    elif isinstance(value, list):
        # Indexed values are counted as unsupported, never automatically mutated.
        for index, item in enumerate(value):
            yield from mapping_leaves(item, (*prefix, index))
    elif type(value) is bool:
        yield prefix, value


def discover(chart, trace, explicit_paths=(), max_candidates=12, charge=None):
    default_file = chart / "values.yaml"
    defaults = load_values_file(default_file)[0] if default_file.is_file() else {}
    declared = {path for path, _value in mapping_leaves(defaults)}
    references = find_value_references(chart)
    exclusions = dict.fromkeys(Exclusion, 0)
    eligible = []
    considered = 0
    for path, value in mapping_leaves(trace.values):
        considered += 1
        if not safe_path(path):
            exclusions[Exclusion.INDEXED_OR_UNSAFE_PATH] += 1
            continue
        if path not in declared:
            exclusions[Exclusion.UNKNOWN_KEY] += 1
            continue
        winner = final_assignment(path, trace.history)
        contributors = trace.history.contributors.get(path, ())
        if (
            winner is None
            or type(winner.value) is not bool
            or winner.value != value
            or winner.source_type not in (SourceType.DEFAULT, SourceType.VALUES_FILE)
            or len(contributors) != 1
            or type(contributors[0].value) is not bool
            or contributors[0] != winner
            or path in trace.history.generated
        ):
            exclusions[Exclusion.PROVENANCE] += 1
            continue
        eligible.append((path, value, ".".join(path) in references))
    eligible.sort(key=lambda row: (not row[2], row[0]))
    if explicit_paths:
        selected = set(explicit_paths)
        if any(not safe_path(path) for path in selected) or not selected <= {
            r[0] for r in eligible
        }:
            raise ValueError("UNSUPPORTED_CANDIDATE_SELECTION")
        eligible = [row for row in eligible if row[0] in selected]
    candidates = []
    for i, (path, before, referenced) in enumerate(eligible[:max_candidates]):
        candidate = CandidateMutation(
            f"candidate-{i + 1:06d}",
            path,
            before,
            not before,
            capture_provenance(trace, path),
            referenced,
        )
        if charge is not None:
            charge(candidate)
        candidates.append(candidate)
    return (
        considered,
        len(eligible),
        tuple(candidates),
        tuple((reason, count) for reason, count in exclusions.items() if count),
    )


def overlay(candidate: CandidateMutation) -> dict:
    result = candidate.after
    for key in reversed(candidate.path):
        result = {key: result}
    return result
