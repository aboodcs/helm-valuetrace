"""Bounded diagnostic evaluation over existing impact observations; never invokes Helm."""

from __future__ import annotations

import json
import re

from helm_valuetrace.impact.models import ImpactResult
from helm_valuetrace.impact.observations import validated_observations
from helm_valuetrace.rendering.semantic import safe_kind

from .models import (
    ACTIONS,
    EXPLANATIONS,
    RULE_LIMITATIONS,
    DiagnosticFinding,
    DiagnosticLimits,
    DiagnosticResult,
    EvidenceClass,
    InconclusiveCheck,
    ObservedFact,
    Reason,
    ResourceReference,
    RuleEvaluation,
    RuleId,
    Severity,
    Status,
)
from .rules import environment_rule, service_rule


class BudgetExceeded(Exception):
    pass


class _Context:
    def __init__(self, impact, view, limits):
        self.limits = limits
        self.budget = dict.fromkeys(("references", "comparisons", "findings", "checks"), 0)
        identities = sorted({r.identity for rs in (view.before, view.after) for r in rs})
        if len(identities) > limits.max_resources:
            raise BudgetExceeded
        self.before = {r.identity: json.loads(r.manifest_json) for r in view.before}
        self.after = {r.identity: json.loads(r.manifest_json) for r in view.after}
        changed = {}
        for resource in impact.graph.resources:
            if not re.fullmatch(r"resource-[0-9]{6}", resource.id) or resource.identity in changed:
                raise ValueError
            changed[resource.identity] = resource.id
        if any(not re.fullmatch(r"evidence-[0-9]{6}", e) for e in view.evidence_refs):
            raise ValueError
        self.ids = {
            identity: changed.get(identity, f"scope-resource-{index + 1:06d}")
            for index, identity in enumerate(identities)
        }
        self.resources = tuple(
            ResourceReference(self.ids[i], safe_kind(i), changed.get(i), i) for i in identities
        )
        self.field_nodes = impact.graph.fields
        if any(not re.fullmatch(r"field-[0-9]{6}", f.id) for f in self.field_nodes):
            raise ValueError
        self.observations = view.observation_refs
        self.evidence = view.evidence_refs
        self.evidence_records = tuple(e for e in impact.graph.evidence if e.id in self.evidence)
        self.applicable = dict.fromkeys(RuleId, 0)
        self.checks = []
        self.findings = []
        self.deployments = tuple(
            tuple(i for i in sorted(resources) if (i.group, i.kind) == ("apps", "Deployment"))
            for resources in (self.before, self.after)
        )

    def charge(self, name, count=1):
        self.budget[name] += count
        if self.budget[name] > getattr(self.limits, "max_" + name):
            raise BudgetExceeded

    def stable(self, group, kind):
        return tuple(
            identity
            for identity in sorted(self.before.keys() & self.after.keys())
            if (identity.group, identity.kind) == (group, kind)
        )

    def refs(self, identities):
        return tuple(dict.fromkeys(self.ids[i] for i in identities if i in self.ids))

    def fields(self, identities, prefixes):
        refs = set(self.refs(identities))
        fields = tuple(
            field.id
            for field in self.field_nodes
            if field.resource_id in refs
            and any(
                field.path[: len(prefix)] == prefix or prefix[: len(field.path)] == field.path
                for prefix in prefixes
            )
        )
        self.charge("references", len(fields))
        return fields

    def check(self, rule, reason, identities):
        check = InconclusiveCheck(rule, reason, self.refs(identities))
        if check not in self.checks:
            self.charge("checks")
            self.charge("references", len(check.resource_refs))
            self.checks.append(check)

    def finding(self, rule, identities, fields, facts):
        self.charge("findings")
        refs = self.refs(identities)
        observed = tuple(
            ObservedFact(code, self.refs(resources), self.observations, field_refs, self.evidence)
            for code, resources, field_refs in facts
        )
        self.charge(
            "references",
            len(refs)
            + len(fields)
            + sum(len(f.resource_refs) + len(f.field_change_refs) for f in observed),
        )
        self.findings.append(
            DiagnosticFinding(
                f"finding-{len(self.findings) + 1:06d}",
                rule,
                Severity.ADVISORY,
                EvidenceClass.INFERRED,
                refs,
                self.observations,
                fields,
                self.evidence,
                observed,
                EXPLANATIONS[rule],
                RULE_LIMITATIONS[rule],
                ACTIONS[rule],
            )
        )


def _unavailable(reason: Reason) -> DiagnosticResult:
    return DiagnosticResult(
        Status.INCONCLUSIVE,
        False,
        tuple(
            RuleEvaluation(rule, Status.INCONCLUSIVE, 0, (), (InconclusiveCheck(rule, reason),))
            for rule in RuleId
        ),
    )


class DiagnosticEngine:
    """Analyze an ImpactResult without rendering or CLI dependencies."""

    def __init__(self, limits: DiagnosticLimits | None = None):
        self.limits = limits or DiagnosticLimits()

    def analyze(self, impact: ImpactResult) -> DiagnosticResult:
        try:
            for name in DiagnosticLimits.__dataclass_fields__:
                value = getattr(self.limits, name)
                if type(value) is not int or not 0 < value <= getattr(DiagnosticLimits(), name):
                    raise BudgetExceeded
            try:
                view = validated_observations(impact)
            except Exception:
                return _unavailable(Reason.IMPACT)
            context = _Context(impact, view, self.limits)
            environment_rule(context)
            service_rule(context)
            evaluations = []
            for rule in RuleId:
                findings = tuple(f.id for f in context.findings if f.rule_id == rule)
                checks = tuple(c for c in context.checks if c.rule_id == rule)
                status = (
                    Status.PARTIAL
                    if checks and findings
                    else Status.INCONCLUSIVE
                    if checks
                    else Status.FINDINGS
                    if findings
                    else Status.NO_FINDINGS
                    if context.applicable[rule]
                    else Status.NOT_APPLICABLE
                )
                evaluations.append(
                    RuleEvaluation(rule, status, context.applicable[rule], findings, checks)
                )
            incomplete = bool(context.checks)
            status = (
                Status.PARTIAL
                if incomplete and context.findings
                else Status.INCONCLUSIVE
                if incomplete
                else Status.FINDINGS
                if context.findings
                else Status.NO_FINDINGS
            )
            result = DiagnosticResult(
                status,
                not incomplete,
                tuple(evaluations),
                tuple(context.findings),
                context.resources,
                context.observations,
                context.evidence,
                context.evidence_records,
            )
            # A hard final output bound complements traversal/reference budgets.
            from .report import safe_report

            if (
                len(
                    json.dumps(
                        safe_report(result),
                        indent=2,
                        sort_keys=True,
                        ensure_ascii=True,
                        allow_nan=False,
                    )
                )
                + 1
                > 2 * 1024 * 1024
            ):
                raise BudgetExceeded
            return result
        except BudgetExceeded:
            return _unavailable(Reason.LIMIT)
        except Exception:
            return _unavailable(Reason.INVALID)
