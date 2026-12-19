"""Deterministic bounded-by-caller ddmin with tri-state subset/complement tests."""

from collections.abc import Callable

from .models import Outcome, Phase


def ddmin(
    changes: tuple[int, ...], evaluate: Callable[[tuple[int, ...], Phase], Outcome]
) -> tuple[int, ...]:
    current = changes
    granularity = 2
    while len(current) >= 2:
        parts = tuple(
            current[len(current) * i // granularity : len(current) * (i + 1) // granularity]
            for i in range(granularity)
        )
        reduced = None
        for part in parts:
            if evaluate(part, Phase.SUBSET) == Outcome.REPRODUCES:
                reduced = part
                break
        if reduced is None:
            for part in parts:
                complement = tuple(i for i in current if i not in part)
                if evaluate(complement, Phase.COMPLEMENT) == Outcome.REPRODUCES:
                    reduced = complement
                    break
        if reduced is not None:
            current = reduced
            granularity = max(2, granularity - 1)
        elif granularity >= len(current):
            break
        else:
            granularity = min(len(current), granularity * 2)
    return current
