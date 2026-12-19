"""Offline persistent coordination foundation; no live or multi-host backend."""

from .models import (
    REPORT_NAMESPACE,
    AttemptBinding,
    AttemptRecord,
    AttemptState,
    CoordinationBackend,
    CoordinationError,
    CoordinationKey,
    CoordinationLimits,
    Lease,
)
from .service import PublicationCoordination, PublicationSession
from .sqlite import SQLiteCoordinationBackend

__all__ = [
    "REPORT_NAMESPACE",
    "AttemptBinding",
    "AttemptRecord",
    "AttemptState",
    "CoordinationBackend",
    "CoordinationError",
    "CoordinationKey",
    "CoordinationLimits",
    "Lease",
    "PublicationCoordination",
    "PublicationSession",
    "SQLiteCoordinationBackend",
]
