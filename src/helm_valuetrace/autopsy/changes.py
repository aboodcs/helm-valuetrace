"""Faithful scalar subset overlays using the existing resolver and semantic diff."""

import json
import math

from helm_valuetrace.core import final_assignment, load_values_file
from helm_valuetrace.impact.graph import capture_provenance
from helm_valuetrace.models import SourceType
from helm_valuetrace.rendering.semantic import canonical, compare_fields
from helm_valuetrace.whynot.candidates import safe_path

from .models import Reason, ScalarChange


class AutopsyFailure(Exception):
    def __init__(self, reason: Reason):
        self.reason = reason
        super().__init__(reason.value)


def scalar(value):
    return type(value) in (bool, str, int) or (type(value) is float and math.isfinite(value))


def _declared(value, path):
    for part in path:
        if not isinstance(value, dict) or part not in value:
            return False
        value = value[part]
    return scalar(value)


def capture_changes(chart, before, after, maximum, charge, fields):
    if len(fields) > maximum:
        raise AutopsyFailure(Reason.CHANGES)
    path = chart / "values.yaml"
    defaults = load_values_file(path)[0] if path.is_file() else {}
    result = []
    for change in fields:
        if (
            change.operation != "modified"
            or not safe_path(change.path)
            or not scalar(change.before)
            or not scalar(change.after)
            or not _declared(defaults, change.path)
        ):
            raise AutopsyFailure(Reason.UNSUPPORTED)
        for trace, value in ((before, change.before), (after, change.after)):
            winner = final_assignment(change.path, trace.history)
            contributors = trace.history.contributors.get(change.path, ())
            if (
                winner is None
                or winner.source_type not in (SourceType.DEFAULT, SourceType.VALUES_FILE)
                or canonical(winner.value) != canonical(value)
                or len(contributors) != 1
                or canonical(contributors[0].value) != canonical(value)
                or contributors[0] != winner
                or change.path in trace.history.generated
            ):
                raise AutopsyFailure(Reason.PROVENANCE)
        captured = ScalarChange(
            f"change-{len(result) + 1:06d}",
            change.path,
            canonical(change.before),
            canonical(change.after),
            capture_provenance(before, change.path),
            capture_provenance(after, change.path),
        )
        charge(captured)
        result.append(captured)
    return tuple(result)


def overlay(changes, indices):
    result = {}
    for index in indices:
        change = changes[index]
        parent = result
        for part in change.path[:-1]:
            parent = parent.setdefault(part, {})
        parent[change.path[-1]] = json.loads(change.after_json)
    return result


def verify_subset(before, candidate, changes, indices):
    actual = compare_fields(before.values, candidate.values, len(changes) + 1)
    expected = {changes[i].path: changes[i] for i in indices}
    if len(actual) != len(expected):
        raise AutopsyFailure(Reason.MUTATION)
    for field in actual:
        change = expected.get(field.path)
        if (
            change is None
            or field.operation != "modified"
            or canonical(field.before) != change.before_json
            or canonical(field.after) != change.after_json
        ):
            raise AutopsyFailure(Reason.MUTATION)
