"""Exact int64 manifest evidence is distinct from Helm values float64 coalescing."""

import json
import shutil
import subprocess
from dataclasses import replace

import pytest
import yaml

from helm_valuetrace.parsers.yaml_loader import load_values_file
from helm_valuetrace.rendering import HelmCliRenderer, RenderRequest
from helm_valuetrace.rendering.contracts import ExecutionLimits, RenderFailure, RenderStatus
from helm_valuetrace.rendering.semantic import (
    SemanticEngine,
    compare_resources,
    resources_from_documents,
    validated_resource_copy,
)

INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1


def documents(priority):
    return [
        {
            "apiVersion": "apiextensions.k8s.io/v1",
            "kind": "CustomResourceDefinition",
            "metadata": {"name": "counters.example.test"},
            "spec": {
                "group": "example.test",
                "names": {"kind": "Counter", "plural": "counters", "singular": "counter"},
                "scope": "Namespaced",
                "versions": [
                    {
                        "name": "v1",
                        "served": True,
                        "storage": True,
                        "schema": {
                            "openAPIV3Schema": {
                                "type": "object",
                                "properties": {
                                    "spec": {
                                        "type": "object",
                                        "properties": {
                                            "priority": {
                                                "type": "integer",
                                                "format": "int64",
                                                "minimum": INT64_MIN,
                                                "maximum": INT64_MAX,
                                            }
                                        },
                                    }
                                },
                            }
                        },
                    }
                ],
            },
        },
        {
            "apiVersion": "example.test/v1",
            "kind": "Counter",
            "metadata": {"name": "sample"},
            "spec": {"priority": priority},
        },
    ]


@pytest.mark.parametrize("number", [2**53 + 1, INT64_MAX, INT64_MIN, 9223372036854775000])
def test_exact_manifest_int64_matches_structured_adapter(number):
    engine, limits = SemanticEngine(), ExecutionLimits()
    docs = documents(number)
    parsed = engine.parse(yaml.safe_dump_all(docs).encode(), "default", limits)
    structured = resources_from_documents(docs, "default", limits)
    assert parsed == structured == validated_resource_copy(parsed, "default", limits)
    counter = next(r for r in parsed if r.identity.kind == "Counter")
    assert type(counter.manifest["spec"]["priority"]) is int
    assert counter.manifest["spec"]["priority"] == number
    assert engine.fingerprint(parsed) == engine.fingerprint(structured)
    assert str(number) in json.dumps(counter.manifest)


def test_adjacent_large_integers_have_distinct_fingerprints_and_field_changes():
    engine, limits = SemanticEngine(), ExecutionLimits()
    before = engine.parse(yaml.safe_dump_all(documents(2**53 + 1)).encode(), "default", limits)
    after = engine.parse(yaml.safe_dump_all(documents(2**53 + 2)).encode(), "default", limits)
    assert engine.fingerprint(before) != engine.fingerprint(after)
    changes = compare_resources(before, after)
    assert len(changes) == 1 and len(changes[0].fields) == 1
    assert changes[0].fields[0].before == 2**53 + 1
    assert changes[0].fields[0].after == 2**53 + 2


@pytest.mark.parametrize("number", [INT64_MIN - 1, INT64_MAX + 1])
def test_outside_exact_manifest_integer_scope_rejects_text_and_adapter(number):
    limits = ExecutionLimits()
    with pytest.raises(RenderFailure):
        SemanticEngine().parse(yaml.safe_dump_all(documents(number)).encode(), "default", limits)
    with pytest.raises(RenderFailure):
        resources_from_documents(documents(number), "default", limits)


def test_finite_large_floats_remain_consistent_across_repeated_adapter_capture():
    limits = ExecutionLimits()
    docs = documents(1e30)
    first = resources_from_documents(docs, "default", limits)
    assert validated_resource_copy(first, "default", limits) == first


def test_helm_values_precision_follows_helm(tmp_path):
    # B4: values above 2**53 were refused; Helm rounds them to float64, and so does the
    # loader now (tests/test_large_integers.py compares with real Helm). Manifests keep
    # their own exact-integer rules, tested above.
    values = tmp_path / "values.yaml"
    values.write_text(f"priority: {2**53 + 1}\n")
    assert load_values_file(values)[0] == {"priority": float(2**53)}


@pytest.mark.parametrize(
    "mutation",
    [
        lambda d: d[1].update(apiVersion="example.test//v1"),
        lambda d: d[1]["metadata"].update(name=2**53 + 1),
        lambda d: d[0]["spec"].update(scope="not-a-scope"),
        lambda d: d.append(d[1]),
    ],
)
def test_wide_schema_bounds_do_not_bypass_identity_validation(mutation):
    docs = documents(2**53 + 1)
    mutation(docs)
    with pytest.raises(RenderFailure):
        SemanticEngine().parse(yaml.safe_dump_all(docs).encode(), "default", ExecutionLimits())


def test_real_helm_renders_crd_and_custom_resource_without_numeric_rounding(tmp_path):
    helm = shutil.which("helm")
    if not helm:
        pytest.skip("Installed Helm required; no downloads")
    chart = tmp_path / "chart"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: exact-integers\nversion: 0.1.0\n")
    (chart / "values.yaml").write_text("{}\n")
    (chart / "templates/resources.yaml").write_text(yaml.safe_dump_all(documents(2**53 + 1)))
    observed = subprocess.run(
        [helm, "template", "integer-test", str(chart)],
        capture_output=True,
        check=True,
        timeout=10,
    )
    counter = next(d for d in yaml.safe_load_all(observed.stdout) if d["kind"] == "Counter")
    assert counter["spec"]["priority"] == 2**53 + 1
    renderer = HelmCliRenderer()
    with renderer.prepare(RenderRequest(chart, helm_executable=helm)) as session:
        result = session.render()
    assert result.status == RenderStatus.SUCCESS and result.complete
    assert len(result.resources) == 2
    # Claimed identities still undergo the shared adapter consistency check.
    bad = replace(result.resources[0], identity=result.resources[1].identity)
    with pytest.raises(RenderFailure):
        validated_resource_copy((bad, *result.resources[1:]), "default", ExecutionLimits())
