"""Explicit private witness overlays. Never overwrite files or write inside chart inputs."""

from __future__ import annotations

import json
import re
from pathlib import Path

from helm_valuetrace.private_export import write_private_export
from helm_valuetrace.rendering.semantic import canonical

from .candidates import overlay, safe_path
from .models import Status, WhyNotRequest, WhyNotResult


class ExportFailure(Exception):
    def __init__(self):
        super().__init__("WITNESS_EXPORT_FAILED_DETAILS_WITHHELD")


def export_witnesses(result: WhyNotResult, destination: Path, request: WhyNotRequest) -> None:
    """Create a new mode-0700 directory containing only requested witness overlays.

    Descriptor traversal rejects symlink parents and '..'. Existing destinations
    fail atomically. Same-user hostile filesystem races are outside this boundary.
    """
    try:
        if (
            result.status != Status.WITNESS_FOUND
            or not result.baseline_validated
            or not result.witnesses
        ):
            raise ExportFailure
        if len(result.witnesses) > 32 or len({w.id for w in result.witnesses}) != len(
            result.witnesses
        ):
            raise ExportFailure
        absolute = destination.absolute()
        if ".." in absolute.parts or absolute.name in ("", ".", ".."):
            raise ExportFailure
        chart = request.render.chart.resolve()
        if absolute.resolve().is_relative_to(chart) or any(
            absolute.resolve() == p.resolve() for p in request.render.values_files
        ):
            raise ExportFailure
        candidates = {c.id: c for c in result.candidates}
        payloads = []
        index = []
        for witness in result.witnesses:
            candidate = candidates[witness.candidate_ref]
            if (
                not re.fullmatch(r"witness-[0-9]{6}", witness.id)
                or not safe_path(candidate.path)
                or type(candidate.before) is not bool
                or type(candidate.after) is not bool
                or candidate.before is candidate.after
            ):
                raise ExportFailure
            filename = f"{witness.id}.values.json"
            payloads.append(
                (filename, canonical(overlay(candidates[witness.candidate_ref])) + b"\n")
            )
            index.append({"id": witness.id, "overlay_file": filename})
        payloads.append(
            (
                "index.json",
                json.dumps(
                    {
                        "schema_version": "valuetrace.whynot-export/v1",
                        "witnesses": index,
                        "limitations": list(result.limitations),
                        "usage": "Use one overlay as the last -f file for local reproduction; "
                        "this is not an automatic fix.",
                    },
                    indent=2,
                    sort_keys=True,
                ).encode("ascii")
                + b"\n",
            )
        )
        if sum(len(payload) for _, payload in payloads) > 128 * 1024:
            raise ExportFailure
        write_private_export(
            destination,
            payloads,
            request.render.chart,
            request.render.values_files,
            max_bytes=128 * 1024,
        )
    except Exception:
        raise ExportFailure from None
