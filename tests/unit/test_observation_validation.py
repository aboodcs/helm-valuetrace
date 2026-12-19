"""External-object headers and adapter state must support trusted observations."""

from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from helm_valuetrace.rendering import ExecutionLimits, RenderRequest, SemanticEngine
from helm_valuetrace.rendering.contracts import (
    RenderFailure,
    RenderResult,
    RenderStatus,
    render_context,
)
from helm_valuetrace.rendering.reproducibility import capture_observation, check_observations
from helm_valuetrace.rendering.semantic import resources_from_documents


def custom_documents(version, group="sample.example.test", scope="Namespaced"):
    return [
        {
            "apiVersion": "apiextensions.k8s.io/v1",
            "kind": "CustomResourceDefinition",
            "metadata": {"name": f"widgets.{group}"},
            "spec": {
                "group": group,
                "scope": scope,
                "names": {"kind": "Widget", "plural": "widgets"},
                "versions": [
                    {
                        "name": version,
                        "served": True,
                        "storage": True,
                        "schema": {"openAPIV3Schema": {"type": "object"}},
                    }
                ],
            },
        },
        {
            "apiVersion": f"{group}/{version}",
            "kind": "Widget",
            "metadata": {"name": "sample"},
        },
    ]


@pytest.mark.parametrize("source", ["structured", "yaml"])
@pytest.mark.parametrize(
    "version",
    [
        "",
        None,
        1,
        False,
        ["v1"],
        {"version": "v1"},
        "/",
        "/v1",
        "apps/",
        "apps/v1/extra",
        "apps//v1",
        " ",
        "apps/v1 ",
        " apps/v1",
        "Apps/v1",
        "apps/V1",
        "apps/v1.0",
        "apps/v_1",
        "apps/1beta",
        "apps/v1-",
        "apps/" + "v" * 64,
    ],
)
def test_malformed_api_versions_rejected(version, source):
    document = {"apiVersion": version, "kind": "Deployment", "metadata": {"name": "sample"}}
    with pytest.raises(RenderFailure):
        if source == "yaml":
            SemanticEngine().parse(yaml.safe_dump(document).encode(), "default", ExecutionLimits())
        else:
            resources_from_documents([document], "default", ExecutionLimits())


def test_missing_api_version_rejected():
    with pytest.raises(RenderFailure):
        resources_from_documents(
            [{"kind": "ConfigMap", "metadata": {"name": "sample"}}],
            "default",
            ExecutionLimits(),
        )


@pytest.mark.parametrize(
    "group", ["", "Bad.example", "bad..example", "bad_.example", ".bad", "bad."]
)
def test_invalid_custom_groups_cannot_supply_scope(group):
    with pytest.raises(RenderFailure):
        resources_from_documents(custom_documents("v1", group), "default", ExecutionLimits())


@pytest.mark.parametrize("version", ["v1", "v2alpha3", "v12beta7", "stable", "release-2026"])
@pytest.mark.parametrize("scope", ["Namespaced", "Cluster"])
def test_custom_versions_and_scopes_preserved(version, scope):
    resources = resources_from_documents(
        custom_documents(version, "123.tools.example", scope), "selected", ExecutionLimits()
    )
    widget = next(r for r in resources if r.identity.kind == "Widget")
    assert widget.identity.group == "123.tools.example"
    assert widget.identity.namespace == ("selected" if scope == "Namespaced" else "")
    request = RenderRequest(Path("unused"), namespace="selected")
    semantics = SemanticEngine()
    sample = RenderResult(
        RenderStatus.SUCCESS,
        resources,
        semantics.fingerprint(resources),
        helm_version="v4.3.0",
        context=render_context(request),
        complete=True,
    )
    assert check_observations(request, (sample, sample), 2).complete


@pytest.mark.parametrize("version", ["v1", "apps/v1", "apps/v2alpha1", "apps/v2beta2"])
def test_core_and_grouped_versions_preserved(version):
    resources = resources_from_documents(
        [
            {
                "apiVersion": version,
                "kind": "ConfigMap" if "/" not in version else "Deployment",
                "metadata": {"name": "sample"},
            }
        ],
        "default",
        ExecutionLimits(),
    )
    assert resources[0].identity.group == ("apps" if "/" in version else "")


@pytest.mark.parametrize("group", ["xn--bcher-kva.example", "a" * 64 + ".example"])
def test_custom_group_uses_kubernetes_subdomain_rules(group):
    resources = resources_from_documents(
        custom_documents("r" * 63, group), "default", ExecutionLimits()
    )
    assert any(r.identity.group == group for r in resources)


def test_custom_group_length_is_bounded():
    with pytest.raises(RenderFailure):
        resources_from_documents(custom_documents("v1", "a" * 254), "default", ExecutionLimits())


def test_unknown_custom_scope_is_explicit_not_an_invalid_header():
    # Structural syntax is valid; a CRD is needed to establish resource scope.
    with pytest.raises(RenderFailure, match="UNSUPPORTED_RESOURCE_SCOPE"):
        resources_from_documents(
            [custom_documents("release-2026")[1]], "default", ExecutionLimits()
        )


def successful_sample():
    request = RenderRequest(Path("unused"))
    semantics = SemanticEngine()
    resources = semantics.parse(
        b"apiVersion: v1\nkind: ConfigMap\nmetadata: {name: sample}\n",
        request.namespace,
        request.limits,
    )
    return request, RenderResult(
        RenderStatus.SUCCESS,
        resources,
        semantics.fingerprint(resources),
        helm_version="v4.3.0",
        context=render_context(request),
        complete=True,
    )


@pytest.mark.parametrize(
    "diagnostics",
    [
        ("INVALID_RESOURCE_IDENTITY",),
        ("HELM_RENDER_FAILED_OUTPUT_WITHHELD",),
        ("EXECUTION_TIMEOUT",),
        ("HELM_DIAGNOSTICS_WITHHELD", "OUTPUT_LIMIT"),
        ("UNKNOWN_ADAPTER_DIAGNOSTIC",),
        ["HELM_DIAGNOSTICS_WITHHELD"],
        "HELM_DIAGNOSTICS_WITHHELD",
        (None,),
    ],
)
def test_success_cannot_carry_fatal_unknown_or_untyped_diagnostics(diagnostics):
    request, sample = successful_sample()
    sample = replace(sample, diagnostics=diagnostics)
    with pytest.raises(RenderFailure):
        capture_observation(sample, request)
    result = check_observations(request, (sample, sample), 2)
    assert not result.complete and result.status.value == "INCONCLUSIVE"


@pytest.mark.parametrize("warning", [(), ("HELM_DIAGNOSTICS_WITHHELD",)])
@pytest.mark.parametrize("empty", [False, True])
def test_success_and_informational_warnings_remain_supported(warning, empty):
    request, sample = successful_sample()
    sample = replace(sample, diagnostics=warning, resources=() if empty else sample.resources)
    result = check_observations(request, (sample, sample), 2)
    assert result.complete and result.status.value == "NO_DIFFERENCES_OBSERVED"
    assert result.samples[0].diagnostics == warning


@pytest.mark.parametrize("fault", ["failed-complete", "failed-fingerprint", "failed-resources"])
def test_failed_observation_cannot_claim_success_metadata(fault):
    request, success = successful_sample()
    sample = RenderResult(RenderStatus.FAILED, diagnostics=("EXECUTION_TIMEOUT",))
    sample = replace(
        sample,
        **{
            "failed-complete": {"complete": True},
            "failed-fingerprint": {"fingerprint": success.fingerprint},
            "failed-resources": {"resources": success.resources},
        }[fault],
    )
    with pytest.raises(RenderFailure):
        capture_observation(sample, request)


def test_incomplete_observation_cannot_be_captured_as_trusted_success():
    request, sample = successful_sample()
    with pytest.raises(RenderFailure):
        capture_observation(replace(sample, complete=False), request)


def test_failed_observation_has_no_successful_evidence_and_remains_safe():
    request, _sample = successful_sample()
    sample = RenderResult(RenderStatus.FAILED, diagnostics=("EXECUTION_TIMEOUT",))
    assert capture_observation(sample, request).diagnostics == ("EXECUTION_TIMEOUT",)
    assert not check_observations(request, (sample, sample), 2).complete


def test_supplied_resource_identity_must_match_valid_header():
    request, sample = successful_sample()
    wrong = replace(sample.resources[0].identity, group="apps")
    sample = replace(sample, resources=(replace(sample.resources[0], identity=wrong),))
    with pytest.raises(RenderFailure):
        capture_observation(sample, request)
