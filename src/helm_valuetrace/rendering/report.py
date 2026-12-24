"""Explicit report allowlist. Never serialize internal dataclasses with asdict()."""

from __future__ import annotations

import re

from helm_valuetrace.analysis.secrets import REDACTED, redact_value

from .contracts import RenderFailure, ReproducibilityResult, safe_limitation
from .semantic import SemanticEngine, safe_kind

# Only fixed Kubernetes field names may leave the internal manifest boundary.
# Dynamic names, map keys, Secret payload keys, and all field values stay internal.
_FIELD_NAMES = frozenset(
    [
        "apiVersion",
        "kind",
        "metadata",
        "name",
        "namespace",
        "labels",
        "annotations",
        "spec",
        "status",
        "data",
        "stringData",
        "type",
        "immutable",
        "replicas",
        "template",
        "selector",
        "matchLabels",
        "containers",
        "initContainers",
        "image",
        "command",
        "args",
        "env",
        "value",
        "valueFrom",
        "secretKeyRef",
        "configMapKeyRef",
        "ports",
        "containerPort",
        "protocol",
        "resources",
        "requests",
        "limits",
        "cpu",
        "memory",
        "volumes",
        "volumeMounts",
        "mountPath",
        "serviceAccountName",
        "restartPolicy",
        "nodeSelector",
        "tolerations",
        "affinity",
        "rules",
        "subjects",
        "roleRef",
        "items",
        "accessModes",
        "storageClassName",
        "targetPort",
        "port",
        "clusterIP",
        "enabled",
    ]
)


def safe_field_path(path: tuple[str | int, ...]) -> str:
    parts = []
    for part in path:
        if isinstance(part, int):
            parts.append(str(part))
        else:
            parts.append(part if part in _FIELD_NAMES else REDACTED)
            if part in {"data", "stringData", "labels", "annotations"}:
                break
    # Reuse the default redaction policy for sensitive structural names too.
    # ``/data`` alone names no key, so there is nothing more to hide in it.
    if len(parts) > 1 and redact_value("visible", path) == REDACTED:
        return "/" + "/".join(parts[:1]) + "/" + REDACTED
    return "/" + "/".join(parts)


def _safe_context(context: dict) -> dict:
    """Only controlled, value-free context metadata crosses the export boundary."""
    result = {}
    for key in ("is_upgrade", "include_crds", "schema_validation"):
        if type(context.get(key)) is bool:
            result[key] = context[key]
    version = context.get("kube_version")
    if isinstance(version, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        result["kube_version"] = version
    if context.get("mode") == "client":
        result["mode"] = "client"
    if context.get("fingerprint_scope") == "engine-session":
        result["fingerprint_scope"] = "engine-session"
    for key in ("namespace", "release_name"):
        if key in context:
            result[key] = REDACTED
    if isinstance(context.get("api_versions"), (tuple, list)):
        result["api_versions"] = [REDACTED for _ in context["api_versions"]]
    return result


def _safe_fingerprint(value: str | None) -> str | None:
    return (
        value
        if isinstance(value, str) and re.fullmatch(r"hmac-sha256:[0-9a-f]{64}", value)
        else None
    )


def safe_helm_version(value: str | None) -> str | None:
    return (
        value
        if isinstance(value, str)
        and re.fullmatch(
            r"v?[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", value
        )
        else None
    )


def safe_report(result: ReproducibilityResult, semantics: SemanticEngine) -> dict:
    return {
        "schema_version": result.schema_version,
        "experimental": True,
        "status": result.status.value,
        "requested_samples": result.requested_samples,
        "completed_samples": sum(s.complete for s in result.samples),
        "differences_observed": result.differences_observed,
        "complete": result.complete,
        "fingerprint_scope": "engine-session",
        "samples": [
            {
                "sample": index + 1,
                "status": sample.status.value,
                "complete": sample.complete,
                "resource_count": len(sample.resources),
                "fingerprint": _safe_fingerprint(sample.fingerprint),
                "helm_version": safe_helm_version(sample.helm_version),
                "context": _safe_context(sample.context),
                "diagnostics": [RenderFailure.safe_code(d) for d in sample.diagnostics],
            }
            for index, sample in enumerate(result.samples)
        ],
        "comparisons": [
            {
                "baseline_sample": comparison.baseline_sample,
                "sample": comparison.sample,
                "changes": [
                    {
                        "resource_id": semantics.resource_token(change.identity),
                        "kind": safe_kind(change.identity),
                        "operation": change.operation,
                        "fields": [
                            {"path": path, "operation": operation}
                            for path, operation in sorted(
                                {
                                    (safe_field_path(field.path), field.operation)
                                    for field in change.fields
                                }
                            )
                        ],
                    }
                    for change in comparison.changes
                ],
            }
            for comparison in result.comparisons
        ],
        "diagnostics": [RenderFailure.safe_code(d) for d in result.diagnostics],
        "limitations": [
            *(safe_limitation(m) for m in result.limitations),
            "Reports omit manifest identities, dynamic field keys and all manifest values.",
        ],
    }
