"""Deterministic allowlisted graph exports; private graph data never becomes JSON."""

from __future__ import annotations

from helm_valuetrace.rendering.contracts import RenderFailure, RenderStatus
from helm_valuetrace.rendering.report import safe_field_path, safe_helm_version
from helm_valuetrace.rendering.semantic import safe_kind

from .models import EdgeKind, ImpactResult, Side


def safe_report(result: ImpactResult) -> dict:
    graph = result.graph
    return {
        "schema_version": result.schema_version,
        "experimental": True,
        "classification": result.classification.value,
        "complete": result.complete,
        "manifest_difference_observed": result.manifest_difference_observed,
        "counts": {
            "sources": len(graph.sources),
            "value_changes": len(graph.values),
            "resource_changes": len(graph.resources),
            "field_changes": len(graph.fields),
            "verified_impact_relations": sum(
                e.kind == EdgeKind.VALUE_IMPACT_VERIFIED for e in graph.edges
            ),
        },
        "sampling": {
            "requested_per_side": result.requested_samples,
            "before": sum(
                o.side == Side.BEFORE and o.complete and o.status == RenderStatus.SUCCESS
                for o in result.observations
            ),
            "after": sum(
                o.side == Side.AFTER and o.complete and o.status == RenderStatus.SUCCESS
                for o in result.observations
            ),
            "order": "interleaved_before_after",
        },
        "graph": {
            "sources": [{"id": n.id, "source_type": n.source_type.value} for n in graph.sources],
            "value_changes": [
                {"id": n.id, "category": n.category.value, "effect": n.effect.value}
                for n in graph.values
            ],
            "resource_changes": [
                {"id": n.id, "kind": safe_kind(n.identity), "category": n.category.value}
                for n in graph.resources
            ],
            "field_changes": [
                {
                    "id": n.id,
                    "resource_id": n.resource_id,
                    "path": safe_field_path(n.path),
                    "category": n.category.value,
                }
                for n in graph.fields
            ],
            "edges": [
                {
                    "id": e.id,
                    "kind": e.kind.value,
                    "source_ids": list(e.source_ids),
                    "target_ids": list(e.target_ids),
                    "classification": e.classification.value,
                    "evidence_refs": list(e.evidence_refs),
                    "side": e.side.value if e.side else None,
                    "group_relation": e.kind == EdgeKind.VALUE_CHANGED_WITH_RESOURCE,
                }
                for e in graph.edges
            ],
            "evidence": [
                {
                    "id": e.id,
                    "kind": e.kind.value,
                    "classification": e.classification.value,
                    "observation_refs": list(e.observation_refs),
                }
                for e in graph.evidence
            ],
        },
        "observations": [
            {
                "id": o.id,
                "side": o.side.value,
                "sample": o.sample,
                "status": o.status.value,
                "complete": o.complete,
                "helm_version": safe_helm_version(o.helm_version),
                "resource_count": len(o.resources),
                "diagnostics": [RenderFailure.safe_code(d) for d in o.diagnostics],
            }
            for o in result.observations
        ],
        "diagnostics": [d.value for d in result.diagnostics],
        "render_diagnostics": [RenderFailure.safe_code(d) for d in result.render_diagnostics],
        "limitations": list(result.limitations),
    }
