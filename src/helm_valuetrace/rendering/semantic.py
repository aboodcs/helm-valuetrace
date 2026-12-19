"""Bounded Kubernetes YAML parsing, confidential fingerprints, and field comparison."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from dataclasses import astuple
from typing import Any

import yaml

from helm_valuetrace.exceptions import ValueTraceError
from helm_valuetrace.parsers.yaml_loader import (
    MAX_DEPTH,
    MAX_NODES,
    _validate_node_graph,
    _ValuesLoader,
)

from .contracts import (
    ExecutionLimits,
    FieldChange,
    RenderedResource,
    RenderFailure,
    ResourceChange,
    ResourceIdentity,
)

_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1

# Scope knowledge is deliberately explicit. Unknown scopes must not be guessed.
_SCOPES: dict[tuple[str, str], bool] = {}
for _group, _namespaced, _kinds in (
    (
        "",
        True,
        "Pod Service ConfigMap Secret ServiceAccount PersistentVolumeClaim "
        "ReplicationController Endpoints ResourceQuota LimitRange PodTemplate Event",
    ),
    ("", False, "Namespace Node PersistentVolume ComponentStatus"),
    ("apps", True, "Deployment StatefulSet DaemonSet ReplicaSet ControllerRevision"),
    ("batch", True, "Job CronJob"),
    ("autoscaling", True, "HorizontalPodAutoscaler"),
    ("networking.k8s.io", True, "Ingress NetworkPolicy"),
    ("networking.k8s.io", False, "IngressClass IPAddress ServiceCIDR"),
    ("policy", True, "PodDisruptionBudget"),
    ("rbac.authorization.k8s.io", True, "Role RoleBinding"),
    ("rbac.authorization.k8s.io", False, "ClusterRole ClusterRoleBinding"),
    ("apiextensions.k8s.io", False, "CustomResourceDefinition"),
    ("apiregistration.k8s.io", False, "APIService"),
    (
        "storage.k8s.io",
        False,
        "StorageClass CSIDriver CSINode VolumeAttachment VolumeAttributesClass",
    ),
    ("storage.k8s.io", True, "CSIStorageCapacity"),
    ("scheduling.k8s.io", False, "PriorityClass"),
    ("coordination.k8s.io", True, "Lease"),
    ("discovery.k8s.io", True, "EndpointSlice"),
    ("events.k8s.io", True, "Event"),
    ("certificates.k8s.io", False, "CertificateSigningRequest"),
    (
        "admissionregistration.k8s.io",
        False,
        "MutatingWebhookConfiguration "
        "ValidatingWebhookConfiguration ValidatingAdmissionPolicy ValidatingAdmissionPolicyBinding",
    ),
):
    for _kind in _kinds.split():
        _SCOPES[(_group, _kind)] = _namespaced


class _ManifestLoader(_ValuesLoader):
    def construct_mapping(self, node, deep=False):
        keys = set()
        for key, _value in node.value:
            if key.tag != "tag:yaml.org,2002:str" or key.value in keys:
                raise RenderFailure("AMBIGUOUS_YAML_MAPPING")
            keys.add(key.value)
        return super().construct_mapping(node, deep=deep)

    def construct_object(self, node, deep=False):
        if node.tag == "tag:yaml.org,2002:binary":
            raise RenderFailure("UNSUPPORTED_YAML_TAG")
        return super().construct_object(node, deep=deep)


def _manifest_integer(loader, node):
    # Helm values coalescing has a float64 policy. Rendered Kubernetes JSON can
    # instead carry exact int64 data, including CRD schema bounds and CR fields.
    value = loader.construct_yaml_int(node)
    if not _INT64_MIN <= value <= _INT64_MAX:
        raise RenderFailure("INVALID_OR_UNSUPPORTED_MANIFEST_YAML")
    return value


_ManifestLoader.add_constructor("tag:yaml.org,2002:int", _manifest_integer)


def canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":")
    ).encode("ascii")


class SemanticEngine:
    """A fingerprint key lives only in this engine; never export it with results.

    Fingerprints are stable within the engine's lifetime, including secret-only
    changes. A fresh engine intentionally produces unlinkable fingerprints.
    """

    def __init__(self, fingerprint_key: bytes | None = None):
        if fingerprint_key is not None and len(fingerprint_key) < 32:
            raise ValueError("Fingerprint key must contain at least 32 bytes")
        self._key = fingerprint_key or secrets.token_bytes(32)

    def token(self, domain: str, value: Any) -> str:
        return hmac.new(
            self._key, domain.encode("ascii") + b"\0" + canonical(value), hashlib.sha256
        ).hexdigest()

    def fingerprint(self, resources: tuple[RenderedResource, ...]) -> str:
        return "hmac-sha256:" + self.token(
            "manifests-v1",
            [
                [astuple(r.identity), r.manifest]
                for r in sorted(resources, key=lambda r: r.identity)
            ],
        )

    def resource_token(self, identity: ResourceIdentity) -> str:
        return self.token("resource-v1", astuple(identity))[:24]

    def parse(
        self, output: bytes, namespace: str, limits: ExecutionLimits
    ) -> tuple[RenderedResource, ...]:
        if len(output) > limits.max_output_bytes:
            raise RenderFailure("OUTPUT_LIMIT")
        loader = None
        documents = []
        try:
            loader = _ManifestLoader(output.decode("utf-8"))
            while loader.check_node():
                node = loader.get_node()
                # Blank/comment-only docs are harmless. Explicit null is not a resource.
                if node is None or (
                    node.tag == "tag:yaml.org,2002:null"
                    and node.value == ""
                    and node.start_mark.index == node.end_mark.index
                ):
                    continue
                _validate_node_graph(node, stringify_keys=False)
                document = loader.construct_document(node)
                if not isinstance(document, dict):
                    raise RenderFailure("UNRECOGNIZED_MANIFEST_DOCUMENT")
                documents.append(document)
                if len(documents) > limits.max_resources:
                    raise RenderFailure("RESOURCE_LIMIT")
        except (yaml.YAMLError, ValueTraceError, UnicodeError, RecursionError, ValueError):
            raise RenderFailure("INVALID_OR_UNSUPPORTED_MANIFEST_YAML") from None
        finally:
            if loader is not None:
                loader.dispose()

        return resources_from_documents(documents, namespace, limits)


class _DocumentBudget:
    """One JSON normalization/processing policy for YAML and structured adapters."""

    def __init__(self, limits):
        self.nodes = MAX_NODES
        self.bytes = limits.max_output_bytes

    def charge(self, size):
        self.bytes -= size
        if self.bytes < 0:
            raise RenderFailure("MANIFEST_PROCESSING_LIMIT")

    def normalize(self, value, depth=0):
        self.nodes -= 1
        if self.nodes < 0 or depth > MAX_DEPTH:
            raise RenderFailure("MANIFEST_PROCESSING_LIMIT")
        if isinstance(value, dict):
            if any(type(key) is not str for key in value):
                raise RenderFailure("AMBIGUOUS_YAML_MAPPING")
            self.charge(2)
            for key in value:
                if len(key) > self.bytes:
                    raise RenderFailure("MANIFEST_PROCESSING_LIMIT")
                self.charge(len(canonical(key)) + 2)
            return {key: self.normalize(child, depth + 1) for key, child in value.items()}
        if isinstance(value, list):
            self.charge(len(value) + 2)
            return [self.normalize(child, depth + 1) for child in value]
        if type(value) not in (str, bool, int, float, type(None)):
            raise RenderFailure("INVALID_ADAPTER_RESULT")
        if type(value) is int and not _INT64_MIN <= value <= _INT64_MAX:
            raise RenderFailure("INVALID_ADAPTER_RESULT")
        if isinstance(value, str) and len(value) > self.bytes:
            raise RenderFailure("MANIFEST_PROCESSING_LIMIT")
        try:
            self.charge(len(canonical(value)))
        except (TypeError, ValueError):
            raise RenderFailure("INVALID_ADAPTER_RESULT") from None
        return (
            int(value)
            if type(value) is float and value.is_integer() and _INT64_MIN <= value <= _INT64_MAX
            else value
        )


def resources_from_documents(documents, namespace, limits):
    if len(documents) > limits.max_resources:
        raise RenderFailure("RESOURCE_LIMIT")
    budget = _DocumentBudget(limits)
    return _identify_resources([budget.normalize(doc) for doc in documents], namespace, limits)


_DNS_LABEL = r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?"
_API_GROUP = re.compile(rf"{_DNS_LABEL}(?:\.{_DNS_LABEL})*")
_API_VERSION = re.compile(r"[a-z](?:[-a-z0-9]*[a-z0-9])?")


def _valid_api_group(group: Any) -> bool:
    # Kubernetes IsDNS1123Subdomain bounds the whole name, not each label.
    return type(group) is str and 0 < len(group) <= 253 and bool(_API_GROUP.fullmatch(group))


def _parse_api_version(value: Any) -> tuple[str, str]:
    """External TypeMeta, not Kubernetes' permissive internal GroupVersion form.

    Split like schema.ParseGroupVersion, then require nonempty external components.
    Groups follow IsDNS1123Subdomain; versions follow the IsDNS1035Label rule used
    for CRD versions. Arbitrary valid version names are allowed, not just vNbetaN.
    This neither discovers served versions nor validates an API-server schema.
    """
    if type(value) is not str:
        raise RenderFailure("INVALID_RESOURCE_IDENTITY")
    parts = value.split("/")
    if len(parts) == 1:
        group, version = "", parts[0]
    elif len(parts) == 2 and _valid_api_group(parts[0]):
        group, version = parts
    else:
        raise RenderFailure("INVALID_RESOURCE_IDENTITY")
    if not 0 < len(version) <= 63 or not _API_VERSION.fullmatch(version):
        raise RenderFailure("INVALID_RESOURCE_IDENTITY")
    return group, version


def _identify_resources(
    documents: list[dict[str, Any]], namespace: str, limits: ExecutionLimits
) -> tuple[RenderedResource, ...]:
    """The shared Kubernetes identity/scope validation for CLI and typed adapters."""
    if len(documents) > limits.max_resources:
        raise RenderFailure("RESOURCE_LIMIT")
    if any(not isinstance(doc, dict) for doc in documents):
        raise RenderFailure("UNRECOGNIZED_MANIFEST_DOCUMENT")
    scopes = dict(_SCOPES)
    for doc in documents:
        if doc.get("kind") != "CustomResourceDefinition" or doc.get("apiVersion") not in (
            "apiextensions.k8s.io/v1",
            "apiextensions.k8s.io/v1beta1",
        ):
            continue
        spec = doc.get("spec")
        if not isinstance(spec, dict) or not isinstance(spec.get("names"), dict):
            raise RenderFailure("INVALID_RESOURCE_IDENTITY")
        group, kind, scope = spec.get("group"), spec["names"].get("kind"), spec.get("scope")
        if (
            not _valid_api_group(group)
            or not isinstance(kind, str)
            or scope not in ("Namespaced", "Cluster")
        ):
            raise RenderFailure("INVALID_RESOURCE_IDENTITY")
        key = (group, kind)
        namespaced = scope == "Namespaced"
        if key in scopes and scopes[key] != namespaced:
            raise RenderFailure("CONFLICTING_RESOURCE_SCOPE")
        scopes[key] = namespaced

    resources = {}
    for doc in documents:
        version, kind, metadata = doc.get("apiVersion"), doc.get("kind"), doc.get("metadata")
        group, _version = _parse_api_version(version)
        if (
            not isinstance(kind, str)
            or not kind
            or not isinstance(metadata, dict)
            or not isinstance(metadata.get("name"), str)
            or not metadata["name"]
        ):
            raise RenderFailure("INVALID_RESOURCE_IDENTITY")
        if (group, kind) not in scopes:
            raise RenderFailure("UNSUPPORTED_RESOURCE_SCOPE")
        ns = metadata.get("namespace", namespace if scopes[(group, kind)] else "")
        if not isinstance(ns, str) or (not scopes[(group, kind)] and ns):
            raise RenderFailure("INVALID_RESOURCE_NAMESPACE")
        if scopes[(group, kind)] and not ns:
            ns = namespace
        identity = ResourceIdentity(group, kind, ns, metadata["name"])
        if identity in resources:
            raise RenderFailure("DUPLICATE_RESOURCE_IDENTITY")
        resources[identity] = RenderedResource(identity, doc)
    return tuple(resources[key] for key in sorted(resources))


def validated_resource_copy(resources, namespace, limits):
    """Normalize bounded structured documents and verify their claimed identities."""
    if len(resources) > limits.max_resources:
        raise RenderFailure("RESOURCE_LIMIT")
    if any(
        not isinstance(r, RenderedResource)
        or not isinstance(r.identity, ResourceIdentity)
        or any(type(value) is not str for value in astuple(r.identity))
        for r in resources
    ):
        raise RenderFailure("INVALID_ADAPTER_RESULT")
    budget = _DocumentBudget(limits)
    documents = [budget.normalize(r.manifest) for r in resources]
    checked = _identify_resources(documents, namespace, limits)
    actual = {r.identity: canonical(doc) for r, doc in zip(resources, documents, strict=True)}
    if len(actual) != len(resources):
        raise RenderFailure("DUPLICATE_RESOURCE_IDENTITY")
    if actual != {r.identity: canonical(r.manifest) for r in checked}:
        raise RenderFailure("INVALID_ADAPTER_RESULT")
    return tuple(
        RenderedResource(r.identity, doc) for r, doc in zip(resources, documents, strict=True)
    )


def validate_resource_identities(resources, namespace, limits) -> None:
    validated_resource_copy(resources, namespace, limits)


def _resource_index(resources: tuple[RenderedResource, ...]) -> dict[ResourceIdentity, dict]:
    index = {}
    for resource in resources:
        if resource.identity in index:
            raise RenderFailure("DUPLICATE_RESOURCE_IDENTITY")
        index[resource.identity] = resource.manifest
    return index


def _field_changes(a, b, path, charge):
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(a.keys() | b.keys()):
            child = (*path, key)
            if key not in a:
                charge()
                yield FieldChange(child, "added", after=b[key])
            elif key not in b:
                charge()
                yield FieldChange(child, "removed", before=a[key])
            else:
                yield from _field_changes(a[key], b[key], child, charge)
    elif isinstance(a, list) and isinstance(b, list):
        for index in range(max(len(a), len(b))):
            child = (*path, index)
            if index >= len(a):
                charge()
                yield FieldChange(child, "added", after=b[index])
            elif index >= len(b):
                charge()
                yield FieldChange(child, "removed", before=a[index])
            else:
                yield from _field_changes(a[index], b[index], child, charge)
    elif canonical(a) != canonical(b):
        charge()
        yield FieldChange(path, "modified", a, b)


def compare_fields(before: Any, after: Any, max_changes: int = 2000) -> tuple[FieldChange, ...]:
    """The same bounded, order-preserving field diff used for rendered resources."""
    count = 0

    def charge():
        nonlocal count
        count += 1
        if count > max_changes:
            raise RenderFailure("COMPARISON_LIMIT")

    return tuple(_field_changes(before, after, (), charge))


def compare_resources(
    before: tuple[RenderedResource, ...],
    after: tuple[RenderedResource, ...],
    max_changes: int = 2000,
) -> tuple[ResourceChange, ...]:
    """Retain exact internal paths and values, including absence versus null."""
    count = 0

    def charge():
        nonlocal count
        count += 1
        if count > max_changes:
            raise RenderFailure("COMPARISON_LIMIT")

    left = _resource_index(before)
    right = _resource_index(after)
    changes = []
    for identity in sorted(left.keys() | right.keys()):
        if identity not in left or identity not in right:
            charge()
            changes.append(ResourceChange(identity, "added" if identity not in left else "removed"))
        else:
            changed_fields = tuple(_field_changes(left[identity], right[identity], (), charge))
            if changed_fields:
                changes.append(ResourceChange(identity, "modified", changed_fields))
    return tuple(changes)


def safe_kind(identity: ResourceIdentity) -> str:
    return identity.kind if (identity.group, identity.kind) in _SCOPES else "CustomResource"


def safe_kind_name(kind: str) -> str:
    """A requested, possibly absent kind crosses reports only through known names."""
    return kind if any(known == kind for _group, known in _SCOPES) else "CustomResource"
