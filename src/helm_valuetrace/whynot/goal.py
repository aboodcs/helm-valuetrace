"""One precise goal over validated semantic resources; no template prediction."""

import re

from .models import GOAL_SCHEMA, GoalSpec, GoalType


def validate_goal(goal: GoalSpec) -> None:
    if (
        not isinstance(goal, GoalSpec)
        or goal.schema_version != GOAL_SCHEMA
        or goal.type != GoalType.RESOURCE_EXISTS
        or not isinstance(goal.kind, str)
        or not re.fullmatch(r"[A-Z][A-Za-z0-9]{0,62}", goal.kind)
        or (
            goal.name is not None
            and (
                not isinstance(goal.name, str)
                or len(goal.name) > 253
                or not re.fullmatch(r"[a-z0-9](?:[-.a-z0-9]*[a-z0-9])?", goal.name)
            )
        )
    ):
        raise ValueError("INVALID_RESOURCE_EXISTS_GOAL")


def goal_matches(goal: GoalSpec, resources):
    found = tuple(
        sorted(
            resource.identity
            for resource in resources
            if resource.identity.kind == goal.kind
            and (goal.name is None or resource.identity.name == goal.name)
        )
    )
    if goal.name is not None and len(found) > 1:
        raise ValueError("AMBIGUOUS_RESOURCE_EXISTS_GOAL")
    return found
