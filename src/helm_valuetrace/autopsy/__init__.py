"""Evidence-backed scalar delta debugging, independent of CLI presentation."""

from .engine import AutopsyEngine
from .models import (
    AutopsyLimits,
    AutopsyRequest,
    AutopsyResult,
    Outcome,
    ScalarChange,
    Status,
    SubsetEvaluation,
)

__all__ = [
    "AutopsyEngine",
    "AutopsyLimits",
    "AutopsyRequest",
    "AutopsyResult",
    "Outcome",
    "ScalarChange",
    "Status",
    "SubsetEvaluation",
]
