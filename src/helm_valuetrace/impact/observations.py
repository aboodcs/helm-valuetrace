"""Private, bounded access to complete, repeatable impact observations; never render."""

from __future__ import annotations

import json
from dataclasses import dataclass

from helm_valuetrace.rendering.contracts import ExecutionLimits, RenderedResource, RenderStatus
from helm_valuetrace.rendering.semantic import canonical, validate_resource_identities

from .models import (
    SCHEMA_VERSION,
    Classification,
    EvidenceKind,
    ImpactResult,
    ResourceObservation,
    Side,
)


@dataclass(frozen=True, repr=False)
class ValidatedObservations:
    before: tuple[ResourceObservation, ...]
    after: tuple[ResourceObservation, ...]
    observation_refs: tuple[str, ...]
    evidence_refs: tuple[str, ...]


def validated_observations(result: ImpactResult) -> ValidatedObservations:
    """Reject incomplete/incompatible data and return immutable confidential views.

    This validates the existing contract, not authenticity of a caller-forged result.
    Only ImpactEngine/compatible trusted producers can attest captured input controls.
    """
    if (
        not isinstance(result, ImpactResult)
        or result.complete is not True
        or result.classification not in (Classification.VERIFIED, Classification.ASSOCIATED)
        or result.schema_version != SCHEMA_VERSION
        or result.graph.schema_version != SCHEMA_VERSION
        or type(result.requested_samples) is not int
        or not 2 <= result.requested_samples <= 10
        or len(result.observations) != 2 * result.requested_samples
    ):
        raise ValueError("IMPACT_OBSERVATIONS_UNAVAILABLE")
    required = {
        EvidenceKind.CONTROLLED_INPUTS,
        EvidenceKind.BEFORE_REPEATABILITY,
        EvidenceKind.AFTER_REPEATABILITY,
        EvidenceKind.SEMANTIC_COMPARISON,
    }
    evidence = tuple(e for e in result.graph.evidence if e.kind in required)
    if (
        {e.kind for e in evidence} != required
        or len(evidence) != len(required)
        or any(e.classification != Classification.VERIFIED for e in evidence)
    ):
        raise ValueError("IMPACT_OBSERVATIONS_UNAVAILABLE")
    baseline = {}
    for index, observation in enumerate(result.observations):
        side = Side.BEFORE if index % 2 == 0 else Side.AFTER
        if (
            observation.side != side
            or observation.id != f"{side.value}-{index // 2 + 1:06d}"
            or observation.sample != index // 2 + 1
            or observation.status != RenderStatus.SUCCESS
            or observation.complete is not True
            or not observation.fingerprint
            or observation.helm_version != result.observations[0].helm_version
            or observation.context_json != result.observations[0].context_json
            or len(observation.resources) > 10000
        ):
            raise ValueError("IMPACT_OBSERVATIONS_UNAVAILABLE")
        if side not in baseline:
            baseline[side] = observation
        elif (
            tuple(sorted(observation.resources, key=lambda r: r.identity)),
            observation.fingerprint,
        ) != (
            tuple(sorted(baseline[side].resources, key=lambda r: r.identity)),
            baseline[side].fingerprint,
        ):
            raise ValueError("IMPACT_OBSERVATIONS_UNAVAILABLE")
    refs = tuple(o.id for o in result.observations)
    expected = {
        EvidenceKind.CONTROLLED_INPUTS: set(refs),
        EvidenceKind.BEFORE_REPEATABILITY: {
            o.id for o in result.observations if o.side == Side.BEFORE
        },
        EvidenceKind.AFTER_REPEATABILITY: {
            o.id for o in result.observations if o.side == Side.AFTER
        },
        EvidenceKind.SEMANTIC_COMPARISON: set(refs),
    }
    if any(set(e.observation_refs) != expected[e.kind] for e in evidence):
        raise ValueError("IMPACT_OBSERVATIONS_UNAVAILABLE")
    resources = tuple(
        tuple(sorted(baseline[side].resources, key=lambda r: r.identity))
        for side in (Side.BEFORE, Side.AFTER)
    )
    if sum(len(r.manifest_json) for rs in resources for r in rs) > 64 * 1024 * 1024:
        raise ValueError("IMPACT_OBSERVATIONS_UNAVAILABLE")
    context = json.loads(result.observations[0].context_json)
    limits = ExecutionLimits(max_resources=10000)
    for rs in resources:
        decoded = []
        for resource in rs:
            document = json.loads(resource.manifest_json)
            if (
                type(resource.manifest_json) is not bytes
                or canonical(document) != resource.manifest_json
            ):
                raise ValueError("IMPACT_OBSERVATIONS_UNAVAILABLE")
            decoded.append(RenderedResource(resource.identity, document))
        validate_resource_identities(
            tuple(decoded),
            context["namespace"],
            limits,
        )
    return ValidatedObservations(*resources, refs, tuple(e.id for e in evidence))
