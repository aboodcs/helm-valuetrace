"""Two narrow offline Kubernetes-semantic rules; no rendering or presentation."""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass

from helm_valuetrace.rendering.contracts import ResourceIdentity
from helm_valuetrace.rendering.semantic import canonical

from .models import FactCode, Reason, RuleId

ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
DATA_KEY = re.compile(r"[-._a-zA-Z0-9]{1,253}")
LABEL_NAME = re.compile(r"[A-Za-z0-9](?:[-_.A-Za-z0-9]{0,61}[A-Za-z0-9])?")
DNS = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")


class Unsupported(Exception):
    def __init__(self, reason: Reason):
        self.reason = reason
        super().__init__(reason.value)


@dataclass(frozen=True, repr=False)
class EnvReference:
    kind: str
    name: str
    key: str | None
    prefix: str = ""
    ambiguous: bool = False


def template(document: dict) -> dict:
    try:
        value = document["spec"]["template"]
        pod = value["spec"]
        containers = pod["containers"]
        if (
            document.get("apiVersion") != "apps/v1"
            or not isinstance(value, dict)
            or not isinstance(containers, list)
            or not containers
        ):
            raise ValueError
        names = set()
        for container in containers + pod.get("initContainers", []):
            name = container["name"]
            if (
                not isinstance(name, str)
                or not DNS.fullmatch(name)
                or name in names
                or not isinstance(container.get("image"), str)
                or not container["image"]
            ):
                raise ValueError
            names.add(name)
        return value
    except (KeyError, TypeError, ValueError):
        raise Unsupported(Reason.DEPLOYMENT) from None


def env_references(container: dict) -> tuple[EnvReference, ...]:
    """Only unique explicit env assignments and uncomplicated envFrom are supported."""
    env, sources = container.get("env", []), container.get("envFrom", [])
    if not isinstance(env, list) or not isinstance(sources, list):
        raise Unsupported(Reason.ENV)
    references = []
    names = set()
    for item in env:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("name"), str)
            or not ENV_NAME.fullmatch(item["name"])
            or item["name"] in names
        ):
            raise Unsupported(Reason.ENV)
        names.add(item["name"])
        if "valueFrom" not in item:
            if not isinstance(item.get("value", ""), str):
                raise Unsupported(Reason.ENV)
            continue
        origin = item["valueFrom"]
        if "value" in item or not isinstance(origin, dict) or len(origin) != 1:
            raise Unsupported(Reason.ENV)
        for field, kind in (("configMapKeyRef", "ConfigMap"), ("secretKeyRef", "Secret")):
            if field in origin:
                ref = origin[field]
                _reference(ref, {"name", "key", "optional"})
                key = ref.get("key")
                if not isinstance(key, str) or not DATA_KEY.fullmatch(key):
                    raise Unsupported(Reason.ENV)
                references.append(EnvReference(kind, ref["name"], key))
        if not set(origin) <= {"configMapKeyRef", "secretKeyRef", "fieldRef", "resourceFieldRef"}:
            raise Unsupported(Reason.ENV)
    for item in sources:
        if not isinstance(item, dict) or not set(item) <= {"prefix", "configMapRef", "secretRef"}:
            raise Unsupported(Reason.ENV)
        fields = set(item) & {"configMapRef", "secretRef"}
        prefix = item.get("prefix", "")
        if (
            len(fields) != 1
            or not isinstance(prefix, str)
            or (prefix and not ENV_NAME.fullmatch(prefix))
        ):
            raise Unsupported(Reason.ENV)
        field = next(iter(fields))
        ref = item[field]
        _reference(ref, {"name", "optional"})
        references.append(
            EnvReference(
                "ConfigMap" if field == "configMapRef" else "Secret",
                ref["name"],
                None,
                prefix,
                bool(env) or len(sources) != 1,
            )
        )
    return tuple(references)


def _reference(ref, allowed):
    if (
        not isinstance(ref, dict)
        or not set(ref) <= allowed
        or not isinstance(ref.get("name"), str)
        or not ref["name"]
        or len(ref["name"]) > 253
        or not all(DNS.fullmatch(p) for p in ref["name"].split("."))
        or ("optional" in ref and type(ref["optional"]) is not bool)
    ):
        raise Unsupported(Reason.ENV)


def config_data(document: dict, kind: str) -> dict:
    if document.get("immutable", False) is not False:
        raise Unsupported(Reason.IMMUTABLE)
    if (
        document.get("apiVersion") != "v1"
        or "binaryData" in document
        or "stringData" in document
        or (kind == "Secret" and document.get("type", "Opaque") != "Opaque")
    ):
        raise Unsupported(Reason.DATA)
    data = document.get("data", {})
    if not isinstance(data, dict):
        raise Unsupported(Reason.DATA)
    decoded = {}
    for key, value in data.items():
        if not isinstance(key, str) or not DATA_KEY.fullmatch(key) or not isinstance(value, str):
            raise Unsupported(Reason.DATA)
        if kind == "Secret":
            try:
                plain = base64.b64decode(value, validate=True)
                if base64.b64encode(plain).decode("ascii") != value:
                    raise ValueError
                value = plain.decode("utf-8")
            except (ValueError, binascii.Error, UnicodeError):
                raise Unsupported(Reason.DATA) from None
        if "\x00" in value:
            raise Unsupported(Reason.DATA)
        decoded[key] = value
    return decoded


def environment_rule(context):
    rule = RuleId.ENV_REFRESH
    grouped = {}
    for identity in context.stable("apps", "Deployment"):
        try:
            before = template(context.before[identity])
            after = template(context.after[identity])
            if canonical(before) != canonical(after):
                continue
        except Unsupported as error:
            context.check(rule, error.reason, (identity,))
            continue
        pod = before["spec"]
        for container in pod["containers"] + pod.get("initContainers", []):
            try:
                references = env_references(container)
            except Unsupported as error:
                context.check(rule, error.reason, (identity,))
                continue
            for reference in references:
                context.charge("references")
                target = ResourceIdentity("", reference.kind, identity.namespace, reference.name)
                try:
                    if target not in context.before or target not in context.after:
                        raise Unsupported(Reason.TARGET)
                    if canonical(context.before[target]) == canonical(context.after[target]):
                        context.applicable[rule] += 1
                        continue
                    left = config_data(context.before[target], reference.kind)
                    right = config_data(context.after[target], reference.kind)
                    context.applicable[rule] += 1
                    changed = {
                        k
                        for k in left.keys() | right.keys()
                        if (k in left, left.get(k)) != (k in right, right.get(k))
                    }
                    if reference.key is not None:
                        if reference.key not in left or reference.key not in right:
                            raise Unsupported(Reason.DATA)
                        changed &= {reference.key}
                    elif changed and (
                        reference.ambiguous
                        or any(not ENV_NAME.fullmatch(reference.prefix + key) for key in changed)
                    ):
                        raise Unsupported(Reason.OVERRIDE)
                    if not changed:
                        continue
                    grouped.setdefault((identity, target), set()).update(changed)
                except Unsupported as error:
                    context.check(rule, error.reason, (identity, target))
    for (consumer, target), keys in sorted(grouped.items()):
        refs = (consumer, target)
        fields = context.fields((target,), tuple(("data", key) for key in sorted(keys)))
        context.finding(
            rule,
            refs,
            fields,
            (
                (FactCode.DATA_CHANGED, (target,), fields),
                (FactCode.ENV_REFERENCE, refs, ()),
                (FactCode.TEMPLATE_UNCHANGED, (consumer,), ()),
            ),
        )


def _label_key(value):
    parts = value.split("/")
    return (
        len(parts) <= 2
        and bool(LABEL_NAME.fullmatch(parts[-1]))
        and (
            len(parts) == 1
            or (len(parts[0]) <= 253 and all(DNS.fullmatch(p) for p in parts[0].split(".")))
        )
    )


def labels(value):
    if not isinstance(value, dict) or any(
        not isinstance(k, str)
        or not _label_key(k)
        or not isinstance(v, str)
        or (v != "" and not LABEL_NAME.fullmatch(v))
        for k, v in value.items()
    ):
        raise Unsupported(Reason.SELECTOR)
    return value


def selector(document):
    spec = document.get("spec", {})
    if not isinstance(spec, dict) or document.get("apiVersion") != "v1":
        raise Unsupported(Reason.SELECTOR)
    if spec.get("type", "ClusterIP") == "ExternalName":
        return None
    if spec.get("type", "ClusterIP") not in {"ClusterIP", "NodePort", "LoadBalancer"}:
        raise Unsupported(Reason.SELECTOR)
    value = spec.get("selector")
    if value is None or value == {}:
        return None
    return labels(value)


def service_rule(context):
    rule = RuleId.SERVICE_SELECTOR
    for identity in context.stable("", "Service"):
        try:
            left, right = selector(context.before[identity]), selector(context.after[identity])
            if left is None or right is None:
                continue
            matches = []
            for resources, selected, candidates in zip(
                (context.before, context.after), (left, right), context.deployments, strict=True
            ):
                found = []
                for candidate in candidates:
                    if candidate.namespace != identity.namespace:
                        continue
                    context.charge("comparisons")
                    document = template(resources[candidate])
                    metadata = document.get("metadata", {})
                    if not isinstance(metadata, dict):
                        raise Unsupported(Reason.DEPLOYMENT)
                    candidate_labels = labels(metadata.get("labels", {}))
                    if all(candidate_labels.get(k) == v for k, v in selected.items()):
                        found.append(candidate)
                matches.append(tuple(found))
            context.applicable[rule] += 1
            if not matches[0] or matches[1]:
                continue
            fields = tuple(
                dict.fromkeys(
                    (
                        *context.fields((identity,), (("spec", "selector"),)),
                        *context.fields(matches[0], (("spec", "template", "metadata", "labels"),)),
                    )
                )
            )
            context.finding(
                rule,
                (identity, *matches[0]),
                fields,
                (
                    (FactCode.BEFORE_MATCH, (identity, *matches[0]), ()),
                    (FactCode.AFTER_NO_MATCH, (identity,), fields),
                ),
            )
        except Unsupported as error:
            context.check(rule, error.reason, (identity,))
