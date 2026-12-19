"""Bounded construction of the four impact node categories and explicit relations."""

from __future__ import annotations

from typing import Any

from helm_valuetrace.core import final_assignment
from helm_valuetrace.models import Assignment, TraceResult
from helm_valuetrace.rendering.contracts import FieldChange, RenderResult, ResourceChange
from helm_valuetrace.rendering.semantic import canonical

from .models import (
    AssignmentRecord,
    ChangeCategory,
    Classification,
    Diagnostic,
    EdgeKind,
    EvidenceKind,
    EvidenceRecord,
    FieldChangeNode,
    GraphLimits,
    ImpactEdge,
    ImpactGraph,
    ProvenanceRecord,
    ResourceChangeNode,
    Side,
    SourceNode,
    ValueChangeNode,
    ValueEffect,
)


class ImpactFailure(Exception):
    def __init__(self, diagnostic: Diagnostic):
        self.diagnostic = diagnostic
        super().__init__(diagnostic.value)


def category(change: FieldChange) -> ChangeCategory:
    def kind(value: Any):
        if type(value) in (int, float):
            return "number"
        return type(value)

    if change.operation == "modified" and kind(change.before) != kind(change.after):
        return ChangeCategory.TYPE_CHANGED
    return ChangeCategory(change.operation)


def changed_json(change: FieldChange) -> tuple[bytes | None, bytes | None]:
    return (
        None if change.operation == "added" else canonical(change.before),
        None if change.operation == "removed" else canonical(change.after),
    )


class _Builder:
    def __init__(self, limits: GraphLimits):
        self.limits = limits
        self.sources: list[SourceNode] = []
        self.values: list[ValueChangeNode] = []
        self.resources: list[ResourceChangeNode] = []
        self.fields: list[FieldChangeNode] = []
        self.edges: list[ImpactEdge] = []
        self.source_ids: dict[tuple[str, str], str] = {}
        self.assignments: dict[int, AssignmentRecord] = {}
        self.provenance_entries = 0
        self.provenance_bytes = 0

    def charge_node(self):
        if (
            sum(map(len, (self.sources, self.values, self.resources, self.fields)))
            >= self.limits.max_nodes
        ):
            raise ImpactFailure(Diagnostic.GRAPH_LIMIT)

    def source(self, assignment: Assignment | AssignmentRecord) -> str:
        key = (assignment.source_type, assignment.source)
        if key not in self.source_ids:
            self.charge_node()
            identity = f"source-{len(self.sources) + 1:06d}"
            self.source_ids[key] = identity
            self.sources.append(SourceNode(identity, assignment.source_type, assignment.source))
        return self.source_ids[key]

    def assignment(self, value: Assignment | None) -> AssignmentRecord | None:
        if value is None:
            return None
        if id(value) not in self.assignments:
            self.source(value)
            encoded = canonical(value.value)
            self.provenance_bytes += len(encoded) + len(value.source.encode("utf-8"))
            if self.provenance_bytes > 16 * 1024 * 1024:
                raise ImpactFailure(Diagnostic.VALUE_LIMIT)
            self.assignments[id(value)] = AssignmentRecord(
                value.source, value.source_type, value.line, value.column, encoded
            )
        return self.assignments[id(value)]

    def provenance(self, trace: TraceResult, path: tuple) -> ProvenanceRecord:
        history = trace.history
        events = history.related_events(path)
        contributors = history.contributors.get(path, ())
        self.provenance_entries += len(events) + len(contributors) + 3
        if self.provenance_entries > 20000:
            raise ImpactFailure(Diagnostic.VALUE_LIMIT)
        return ProvenanceRecord(
            self.assignment(final_assignment(path, history)),
            self.assignment(history.origins.get(path)),
            tuple(self.assignment(a) for a in contributors),
            self.assignment(history.generated.get(path)),
            tuple((p, self.assignment(a)) for p, a in events),
        )

    def edge(self, kind, sources, targets, classification, evidence_refs, side=None):
        if len(self.edges) >= self.limits.max_edges:
            raise ImpactFailure(Diagnostic.GRAPH_LIMIT)
        self.edges.append(
            ImpactEdge(
                f"edge-{len(self.edges) + 1:06d}",
                kind,
                tuple(sources),
                tuple(targets),
                classification,
                tuple(evidence_refs),
                side,
            )
        )


def capture_provenance(trace: TraceResult, path: tuple) -> ProvenanceRecord:
    """Bounded immutable provenance for a controlled experiment candidate."""
    return _Builder(GraphLimits()).provenance(trace, path)


def build_graph(
    value_changes: tuple[FieldChange, ...],
    resource_changes: tuple[ResourceChange, ...],
    before: TraceResult,
    after: TraceResult,
    before_render: RenderResult,
    after_render: RenderResult,
    limits: GraphLimits,
    verified_impact: bool,
    samples: int,
    chart_token: str,
) -> ImpactGraph:
    builder = _Builder(limits)
    before_ids = tuple(f"before-{i + 1:06d}" for i in range(samples))
    after_ids = tuple(f"after-{i + 1:06d}" for i in range(samples))
    evidence = [
        EvidenceRecord(
            "evidence-000001",
            EvidenceKind.CONTROLLED_INPUTS,
            Classification.VERIFIED,
            before_ids + after_ids,
            chart_token,
        ),
        EvidenceRecord("evidence-000002", EvidenceKind.PROVENANCE, Classification.VERIFIED),
        EvidenceRecord(
            "evidence-000003",
            EvidenceKind.BEFORE_REPEATABILITY,
            Classification.VERIFIED,
            before_ids,
        ),
        EvidenceRecord(
            "evidence-000004", EvidenceKind.AFTER_REPEATABILITY, Classification.VERIFIED, after_ids
        ),
        EvidenceRecord(
            "evidence-000005",
            EvidenceKind.SEMANTIC_COMPARISON,
            Classification.VERIFIED,
            before_ids + after_ids,
        ),
    ]
    for change in value_changes:
        before_provenance = builder.provenance(before, change.path)
        after_provenance = builder.provenance(after, change.path)
        builder.charge_node()
        identity = f"value-{len(builder.values) + 1:06d}"
        effect = (
            ValueEffect.NOT_ISOLATED
            if len(value_changes) > 1
            else ValueEffect.OBSERVED
            if resource_changes
            else ValueEffect.NO_EFFECT_OBSERVED
        )
        builder.values.append(
            ValueChangeNode(
                identity,
                change.path,
                category(change),
                *changed_json(change),
                before_provenance,
                after_provenance,
                effect,
            )
        )
        for side, provenance in ((Side.BEFORE, before_provenance), (Side.AFTER, after_provenance)):
            active = (
                *provenance.contributors,
                *((provenance.winner,) if provenance.winner else ()),
            )
            source_ids = tuple(dict.fromkeys(builder.source(a) for a in active))
            if source_ids:
                builder.edge(
                    EdgeKind.SOURCE_CONTRIBUTED_VALUE,
                    source_ids,
                    (identity,),
                    Classification.VERIFIED,
                    ("evidence-000002",),
                    side,
                )
    left = {r.identity: r.manifest for r in before_render.resources}
    right = {r.identity: r.manifest for r in after_render.resources}
    for change in resource_changes:
        builder.charge_node()
        identity = f"resource-{len(builder.resources) + 1:06d}"
        builder.resources.append(
            ResourceChangeNode(
                identity,
                change.identity,
                ChangeCategory(change.operation),
                canonical(left[change.identity]) if change.identity in left else None,
                canonical(right[change.identity]) if change.identity in right else None,
            )
        )
        field_ids = []
        for changed_field in change.fields:
            builder.charge_node()
            field_id = f"field-{len(builder.fields) + 1:06d}"
            builder.fields.append(
                FieldChangeNode(
                    field_id,
                    identity,
                    changed_field.path,
                    category(changed_field),
                    *changed_json(changed_field),
                )
            )
            field_ids.append(field_id)
        if field_ids:
            builder.edge(
                EdgeKind.RESOURCE_CONTAINS_FIELD_CHANGE,
                (identity,),
                field_ids,
                Classification.VERIFIED,
                ("evidence-000005",),
            )
    if builder.values and builder.resources:
        # One group relation, never a Cartesian set of individual assignments.
        builder.edge(
            EdgeKind.VALUE_CHANGED_WITH_RESOURCE,
            (n.id for n in builder.values),
            (n.id for n in builder.resources),
            Classification.ASSOCIATED,
            ("evidence-000001", "evidence-000003", "evidence-000004", "evidence-000005"),
        )
    if verified_impact:
        evidence.append(
            EvidenceRecord(
                "evidence-000006",
                EvidenceKind.SINGLE_CHANGE_IMPACT,
                Classification.VERIFIED,
                before_ids + after_ids,
            )
        )
        targets: tuple[ResourceChangeNode | FieldChangeNode, ...] = (
            *builder.resources,
            *builder.fields,
        )
        builder.edge(
            EdgeKind.VALUE_IMPACT_VERIFIED,
            (builder.values[0].id,),
            (n.id for n in targets),
            Classification.VERIFIED,
            tuple(e.id for e in evidence),
        )
    return ImpactGraph(
        tuple(builder.sources),
        tuple(builder.values),
        tuple(builder.resources),
        tuple(builder.fields),
        tuple(builder.edges),
        tuple(evidence),
    )
