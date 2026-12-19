"""Offline contracts and adversarial boundaries for the render foundation."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from helm_valuetrace.cli import main
from helm_valuetrace.rendering import (
    CheckStatus,
    ExecutionLimits,
    HelmCliRenderer,
    HelmOverride,
    RenderRequest,
    RenderStatus,
    SemanticEngine,
    check_reproducibility,
    compare_resources,
)
from helm_valuetrace.rendering.contracts import RenderFailure, render_context
from helm_valuetrace.rendering.execution import ExecutionResult, ProcessSpec, execute
from helm_valuetrace.rendering.report import safe_report

FIXTURE = Path(__file__).parents[1] / "fixtures/rendering"
HELM = shutil.which("helm")


def manifest(name="example", kind="ConfigMap", **fields):
    return yaml.safe_dump(
        {
            "apiVersion": "v1",
            "kind": kind,
            "metadata": {"name": name},
            **fields,
        }
    ).encode()


def parse(output, semantics=None, limits=None):
    return (semantics or SemanticEngine()).parse(output, "test", limits or ExecutionLimits())


class FakeExecutor:
    def __init__(self, outputs=(), version=b"v4.3.0", callback=None):
        self.outputs = iter(outputs)
        self.version = version
        self.calls = []
        self.callback = callback

    def __call__(self, spec, limits):
        self.calls.append(spec)
        if spec.argv[1] == "version":
            return ExecutionResult(0, self.version)
        if self.callback:
            self.callback(spec)
        result = next(self.outputs, manifest())
        if isinstance(result, Exception):
            raise result
        return result if isinstance(result, ExecutionResult) else ExecutionResult(0, result)


def request(**kwargs):
    return RenderRequest(chart=FIXTURE, helm_executable=sys.executable, **kwargs)


def test_formatting_key_and_document_order_do_not_change_semantics():
    engine = SemanticEngine()
    a = b"apiVersion: v1\nkind: ConfigMap\nmetadata: {name: example}\ndata: {a: '1', b: text}\n"
    b = (
        b'# comment\ndata:\n  b: text\n  a: "1"\nmetadata:\n'
        b"  name: example\nkind: ConfigMap\napiVersion: v1\n"
    )
    assert engine.fingerprint(parse(a, engine)) == engine.fingerprint(parse(b, engine))
    first = parse(a + b"---\n" + manifest("second"), engine)
    second = parse(manifest("second") + b"---\n" + b, engine)
    assert engine.fingerprint(first) == engine.fingerprint(second)
    assert compare_resources(first, second) == ()


def test_scalar_semantics_and_order_sensitive_arrays():
    engine = SemanticEngine()
    a = parse(manifest(spec={"replicas": 1, "args": ["a", "b"]}), engine)
    equivalent = parse(manifest(spec={"replicas": 1.0, "args": ["a", "b"]}), engine)
    assert engine.fingerprint(a) == engine.fingerprint(equivalent)
    b = parse(manifest(spec={"replicas": True, "args": ["b", "a"]}), engine)
    assert {f.path for f in compare_resources(a, b)[0].fields} == {
        ("spec", "replicas"),
        ("spec", "args", 0),
        ("spec", "args", 1),
    }
    assert engine.fingerprint(a) != engine.fingerprint(b)


def test_field_changes_retain_values_and_absence_versus_null_internally():
    before = parse(manifest(spec={"replicas": 1, "old": None}))
    after = parse(manifest(spec={"replicas": 2, "new": None}))
    change = compare_resources(before, after)[0]
    assert change.operation == "modified"
    assert [(f.path, f.operation, f.before, f.after) for f in change.fields] == [
        (("spec", "new"), "added", None, None),
        (("spec", "old"), "removed", None, None),
        (("spec", "replicas"), "modified", 1, 2),
    ]


def test_added_removed_resources_and_actual_identity():
    before = parse(manifest("gone") + b"---\n" + manifest("same"))
    after = parse(manifest("added") + b"---\n" + manifest("same", kind="Secret"))
    assert [
        (c.identity.name, c.identity.kind, c.operation) for c in compare_resources(before, after)
    ] == [
        ("added", "ConfigMap", "added"),
        ("gone", "ConfigMap", "removed"),
        ("same", "ConfigMap", "removed"),
        ("same", "Secret", "added"),
    ]
    assert before[0].identity.namespace == "test"
    assert parse(manifest(kind="Namespace"))[0].identity.namespace == ""


def test_api_version_change_keeps_resource_identity():
    a = b"apiVersion: apps/v1\nkind: Deployment\nmetadata: {name: app}\n"
    b = a.replace(b"apps/v1", b"apps/v1beta1")
    changes = compare_resources(parse(a), parse(b))
    assert len(changes) == 1
    assert changes[0].fields[0].path == ("apiVersion",)


def test_custom_resource_scopes_come_from_included_crds():
    crd = yaml.safe_dump(
        {
            "apiVersion": "apiextensions.k8s.io/v1",
            "kind": "CustomResourceDefinition",
            "metadata": {"name": "widgets.example.test"},
            "spec": {"group": "example.test", "names": {"kind": "Widget"}, "scope": "Namespaced"},
        }
    ).encode()
    custom = b"apiVersion: example.test/v1\nkind: Widget\nmetadata: {name: widget}\n"
    resources = parse(custom + b"---\n" + crd)
    assert next(r for r in resources if r.identity.kind == "Widget").identity.namespace == "test"
    with pytest.raises(RenderFailure, match="UNSUPPORTED_RESOURCE_SCOPE"):
        parse(custom)


@pytest.mark.parametrize(
    "output",
    [
        b"hello",
        b"null",
        b"!!null ''",
        b"!!null",
        b"[1,2]",
        b"kind: [broken",
        b"!unsafe value",
        b"x: !!binary c2VjcmV0",
        b"apiVersion: v1\nkind: ConfigMap\nmetadata: {generateName: random-}\n",
        b"apiVersion: v1\nkind: List\nitems: []\n",
        b"apiVersion: v1\nkind: ConfigMap\nmetadata: {name: a, name: b}\n",
        b"apiVersion: v1\nkind: ConfigMap\nmetadata: {name: a}\ndata: {1: x}\n",
        b"x: &cycle [*cycle]",
        b"x: .nan",
        b"x: {<<: {a: b}}",
        b"\xff",
    ],
)
def test_unrecognized_invalid_and_ambiguous_documents_fail(output):
    with pytest.raises(RenderFailure):
        parse(output)


def test_duplicate_identity_and_unknown_namespace_fail():
    with pytest.raises(RenderFailure, match="DUPLICATE_RESOURCE_IDENTITY"):
        parse(manifest() + b"---\n" + manifest())
    with pytest.raises(RenderFailure, match="INVALID_RESOURCE_NAMESPACE"):
        parse(b"apiVersion: v1\nkind: Namespace\nmetadata: {name: a, namespace: bad}\n")


def test_blank_documents_allowed_but_invalid_document_after_resource_fails():
    assert parse(b"# empty\n---\n") == ()
    assert len(parse(b"---\n" + manifest() + b"---\n# tail\n")) == 1
    with pytest.raises(RenderFailure):
        parse(manifest() + b"---\n42\n")


def test_resource_change_and_alias_expansion_limits():
    with pytest.raises(RenderFailure, match="RESOURCE_LIMIT"):
        parse(manifest("a") + b"---\n" + manifest("b"), limits=ExecutionLimits(max_resources=1))
    with pytest.raises(RenderFailure, match="COMPARISON_LIMIT"):
        compare_resources(
            parse(manifest(data={"a": 1, "b": 2})),
            parse(manifest(data={"a": 3, "b": 4})),
            max_changes=1,
        )
    aliases = (
        b"apiVersion: v1\nkind: ConfigMap\nmetadata: {name: a}\n"
        b"data: {a: &a '" + b"x" * 100 + b"', b: [" + b"*a," * 20 + b"]}\n"
    )
    with pytest.raises(RenderFailure, match="MANIFEST_PROCESSING_LIMIT"):
        parse(aliases, limits=ExecutionLimits(max_output_bytes=1024))


def test_stable_repeated_fake_render_and_snapshot_cleanup():
    fake = FakeExecutor()
    engine = HelmCliRenderer(fake)
    result = check_reproducibility(request(), engine)
    assert result.status == CheckStatus.NO_DIFFERENCES_OBSERVED
    assert result.complete and result.differences_observed is False
    assert len(result.samples) == 3
    assert len({r.fingerprint for r in result.samples}) == 1
    assert not fake.calls[0].cwd.exists()
    assert "guarantee" in result.limitations[0]


def test_observable_nondeterminism_without_function_attribution():
    fake = FakeExecutor([manifest(data={"nonce": x}) for x in ("a", "b", "a")])
    result = check_reproducibility(request(), HelmCliRenderer(fake))
    assert result.status == CheckStatus.DIFFERENCES_OBSERVED
    assert result.differences_observed is True
    assert len(result.comparisons[0].changes) == 1
    assert result.comparisons[1].changes == ()
    assert result.comparisons[0].changes[0].fields[0].path == ("data", "nonce")


def test_secret_only_changes_detected_but_all_content_withheld():
    private_name, private_key, private_value = (
        "private-object-name",
        "private-key",
        "private-payload",
    )
    fake = FakeExecutor(
        [
            manifest(private_name, "Secret", data={private_key: private_value + str(i)})
            for i in range(3)
        ]
    )
    engine = HelmCliRenderer(fake)
    result = check_reproducibility(request(), engine)
    report = json.dumps(safe_report(result, engine.semantics))
    assert result.status == CheckStatus.DIFFERENCES_OBSERVED
    for secret in (private_name, private_key, private_value):
        assert secret not in report
        assert secret not in repr(result) + repr(result.samples) + repr(result.comparisons)
    assert result.samples[0].resources[0].manifest["data"][private_key] == private_value + "0"
    assert report.count('"path": "/data"') == 2
    a = SemanticEngine()
    b = SemanticEngine()
    resources = parse(manifest())
    assert a.fingerprint(resources) == a.fingerprint(resources)
    assert a.fingerprint(resources) != b.fingerprint(resources)


def test_inputs_frozen_once_and_helm_receives_ordered_files_and_supported_overrides(
    tmp_path, monkeypatch
):
    chart = tmp_path / "chart"
    shutil.copytree(FIXTURE, chart)
    values = [tmp_path / "one.yaml", tmp_path / "two.yaml"]
    for index, path in enumerate(values):
        path.write_text(f"message: layer-{index}\n")
    observed = []

    def inspect(spec):
        assert not any(
            k in spec.environment for k in ("AWS_SECRET_ACCESS_KEY", "HELM_BIN", "HTTPS_PROXY")
        )
        assert spec.environment["HOME"] != os.environ.get("HOME")
        observed.append([(spec.cwd / f"values-{i}.yaml").read_text() for i in range(2)])
        assert (spec.cwd / "chart/values.yaml").read_text() == "message: stable\nrandomize: false\n"
        # Deliberately mutate caller input between renders; the prepared snapshot remains constant.
        values[0].write_text("message: changed\n")
        (chart / "values.yaml").write_text("message: changed\n")

    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "do-not-inherit")
    fake = FakeExecutor(callback=inspect)
    result = check_reproducibility(
        replace(
            request(),
            chart=chart,
            values_files=tuple(values),
            overrides=(HelmOverride("--set-string", "message=--debug"),),
        ),
        HelmCliRenderer(fake),
    )
    assert result.complete
    assert observed == [["message: layer-0\n", "message: layer-1\n"]] * 3
    args = fake.calls[1].argv
    assert args.index(str(fake.calls[1].cwd / "values-0.yaml")) < args.index(
        str(fake.calls[1].cwd / "values-1.yaml")
    )
    assert "--set-string=message=--debug" in args
    assert "--dry-run=client" in args and "--skip-schema-validation" in args
    assert "--dependency-update" not in args and "--enable-dns" not in args


@pytest.mark.parametrize(
    "version,expected",
    [
        (b"v2.17.0", "INCOMPATIBLE_HELM_VERSION"),
        (b"v3.15.0", "INCOMPATIBLE_HELM_VERSION"),
        (b"v5.0.0", "INCOMPATIBLE_HELM_VERSION"),
        (b"private-version-output", "HELM_VERSION_UNAVAILABLE"),
    ],
)
def test_incompatible_or_invalid_helm_versions(version, expected):
    result = check_reproducibility(request(), HelmCliRenderer(FakeExecutor(version=version)))
    assert result.status == CheckStatus.INCONCLUSIVE
    assert result.diagnostics == (expected,)
    assert "private-version-output" not in repr(result)


def test_exact_version_pin_and_missing_executable():
    engine = HelmCliRenderer(FakeExecutor())
    assert check_reproducibility(request(expected_helm_version="v4.3.1"), engine).diagnostics == (
        "HELM_VERSION_MISMATCH",
    )
    missing = replace(request(), helm_executable="/nonexistent/helm-valuetrace-test")
    assert check_reproducibility(missing, engine).status == CheckStatus.INCONCLUSIVE


@pytest.mark.parametrize(
    "changes",
    [
        {"release_name": "--debug"},
        {"namespace": "bad space"},
        {"kube_version": "--bad"},
        {"overrides": (HelmOverride("--set-file", "key=/etc/passwd"),)},
        {"overrides": (HelmOverride("--set", "key=bad\0value"),)},
        {"limits": ExecutionLimits(timeout_seconds=float("nan"))},
        {"limits": ExecutionLimits(max_output_bytes=0)},
        {"limits": ExecutionLimits(max_input_bytes=8)},
        {"limits": ExecutionLimits(max_files=1)},
    ],
)
def test_unsupported_requests_fail_safely(changes):
    result = check_reproducibility(replace(request(), **changes), HelmCliRenderer(FakeExecutor()))
    assert result.status == CheckStatus.INCONCLUSIVE


@pytest.mark.parametrize("samples", [0, 1, 21, True])
def test_invalid_sample_count(samples):
    assert check_reproducibility(request(), HelmCliRenderer(FakeExecutor()), samples).status == (
        CheckStatus.INCONCLUSIVE
    )


def test_failed_samples_are_inconclusive_even_after_difference():
    failure = ExecutionResult(1, b"private-stdout", True)
    engine = HelmCliRenderer(
        FakeExecutor([manifest(data={"a": 1}), manifest(data={"a": 2}), failure])
    )
    result = check_reproducibility(request(), engine)
    assert result.status == CheckStatus.INCONCLUSIVE
    assert result.differences_observed is True
    assert not result.complete
    assert "private-stdout" not in json.dumps(safe_report(result, engine.semantics))


def test_invalid_yaml_and_unexpected_exception_never_escape():
    for output in (
        b"private-manifest: [invalid",
        RuntimeError("private-exception"),
        RenderFailure("private-exception"),
    ):
        engine = HelmCliRenderer(FakeExecutor([output]))
        result = check_reproducibility(request(), engine)
        assert result.status == CheckStatus.INCONCLUSIVE
        report = json.dumps(safe_report(result, engine.semantics))
        assert "private-manifest" not in report and "private-exception" not in report


def test_comparison_limit_returns_inconclusive():
    outputs = [manifest(data={"a": 1, "b": 1}), manifest(data={"a": 2, "b": 2})]
    result = check_reproducibility(
        request(limits=ExecutionLimits(max_changes=1)), HelmCliRenderer(FakeExecutor(outputs))
    )
    assert result.status == CheckStatus.INCONCLUSIVE
    assert result.differences_observed is True
    assert result.diagnostics == ("COMPARISON_LIMIT",)


@pytest.mark.parametrize("unsafe", ["symlink", "fifo", "archive", "missing-metadata"])
def test_untrusted_chart_inputs(unsafe, tmp_path):
    chart = tmp_path / "chart"
    shutil.copytree(FIXTURE, chart)
    if unsafe == "symlink":
        (chart / "escape").symlink_to(tmp_path)
    elif unsafe == "fifo":
        os.mkfifo(chart / "pipe")
    elif unsafe == "archive":
        (chart / "dependency.tgz").write_bytes(b"untrusted")
    else:
        (chart / "Chart.yaml").unlink()
    engine = HelmCliRenderer(FakeExecutor())
    assert (
        check_reproducibility(replace(request(), chart=chart), engine).status
        == CheckStatus.INCONCLUSIVE
    )


def test_runner_bounds_stdout_stderr_timeout_and_withholds_errors(tmp_path):
    def run(code, **limits):
        return execute(
            ProcessSpec((sys.executable, "-c", code), tmp_path, {}), ExecutionLimits(**limits)
        )

    assert run("print('ok')").stdout == b"ok\n"
    failure = run("import sys; print('private-error', file=sys.stderr); sys.exit(1)")
    assert failure.returncode == 1 and failure.had_stderr
    assert "private-error" not in repr(failure)
    for stream in ("1", "2"):
        with pytest.raises(RenderFailure, match="OUTPUT_LIMIT"):
            run(f"import os; os.write({stream}, b'x'*10000)", max_output_bytes=100)
    with pytest.raises(RenderFailure, match="EXECUTION_TIMEOUT"):
        run("import time; time.sleep(30)", timeout_seconds=0.05)
    # Closing both pipes must not bypass the wall-time limit.
    with pytest.raises(RenderFailure, match="EXECUTION_TIMEOUT"):
        run("import os,time; os.close(1); os.close(2); time.sleep(30)", timeout_seconds=0.05)


def test_runner_kills_descendants_holding_pipes(tmp_path):
    code = "import os,time; pid=os.fork(); time.sleep(30) if pid == 0 else None"
    with pytest.raises(RenderFailure, match="EXECUTION_TIMEOUT"):
        execute(
            ProcessSpec((sys.executable, "-c", code), tmp_path, {}),
            ExecutionLimits(timeout_seconds=0.05),
        )


@pytest.mark.parametrize("mode", ["timeout", "oversize", "failure"])
def test_cli_execution_failures_are_inconclusive_and_safe(mode, tmp_path, capsys):
    helm = tmp_path / "fake-helm"
    helm.write_text(
        f"#!{sys.executable}\n"
        "import os, sys, time\n"
        "if sys.argv[1] == 'version':\n"
        " print('v4.3.0')\n"
        " sys.exit(0)\n"
        + {
            "timeout": "time.sleep(30)\n",
            "oversize": "os.write(2, b'private-output' * 1000)\n",
            "failure": "print('private-output'); print('private-error', file=sys.stderr); "
            "sys.exit(1)\n",
        }[mode]
    )
    helm.chmod(0o700)
    assert (
        main(
            [
                "render-check",
                str(FIXTURE),
                "--helm-executable",
                str(helm),
                "--timeout",
                "0.2",
                "--max-output-bytes",
                "4096",
                "-o",
                "json",
            ]
        )
        == 3
    )
    report = capsys.readouterr()
    assert json.loads(report.out)["status"] == "INCONCLUSIVE"
    assert "private-output" not in report.out + report.err
    assert "private-error" not in report.out + report.err


@pytest.mark.parametrize("change", ["version", "context", "incomplete"])
def test_adapter_contract_rejects_incompatible_results(change):
    class Adapter:
        @contextlib.contextmanager
        def prepare(self, _request):
            yield self

        def render(self):
            from helm_valuetrace.rendering.contracts import RenderResult

            self.calls = getattr(self, "calls", 0) + 1
            result = RenderResult(
                RenderStatus.SUCCESS,
                fingerprint="same",
                helm_version="v4.3.0",
                context=render_context(request()),
                complete=True,
            )
            if self.calls == 2:
                return {
                    "version": replace(result, schema_version="unknown/v2"),
                    "context": replace(
                        result, context={**result.context, "kube_version": "1.31.0"}
                    ),
                    "incomplete": replace(result, complete=False),
                }[change]
            return result

    adapter = Adapter()
    result = check_reproducibility(request(), adapter)
    assert result.status == CheckStatus.INCONCLUSIVE
    assert adapter.calls == 2
    assert result.diagnostics == (
        "RENDER_CONTEXT_CHANGED" if change == "context" else "RENDER_COMPARISON_INCOMPLETE",
    )


def test_cli_usage_errors_do_not_expose_argument_values(capsys):
    assert main(["render-check", str(FIXTURE), "--samples", "private-argument"]) == 1
    assert "private-argument" not in capsys.readouterr().err
    assert main(["render-check", str(FIXTURE), "--no-redact"]) == 1


def test_cli_json_inconclusive_and_help(capsys):
    assert (
        main(["render-check", str(FIXTURE), "--helm-executable", "/nonexistent/helm", "-o", "json"])
        == 3
    )
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "INCONCLUSIVE" and output["complete"] is False
    with pytest.raises(SystemExit) as stopped:
        main(["render-check", "--help"])
    assert stopped.value.code == 0
    assert "Exit codes:" in capsys.readouterr().out


@pytest.mark.skipif(not HELM, reason="Installed Helm required; no downloads")
def test_real_stable_and_random_charts_with_cli_json_and_plugin_wrapper(tmp_path, capsys):
    renderer = HelmCliRenderer()
    stable = check_reproducibility(replace(request(), helm_executable=HELM), renderer)
    assert stable.status == CheckStatus.NO_DIFFERENCES_OBSERVED
    assert len(stable.samples[0].resources) == 2
    assert main(["render-check", str(FIXTURE), "--set", "randomize=true", "-o", "json"]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "DIFFERENCES_OBSERVED"
    assert {c["kind"] for c in report["comparisons"][0]["changes"]} == {"ConfigMap", "Secret"}
    wrapper = Path(__file__).parents[2] / "bin/valuetrace"
    # Exercise the wrapper's system-Python fallback without relying on an
    # unrelated, possibly incomplete developer .venv in the source checkout.
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / "src").symlink_to(wrapper.parents[1] / "src", target_is_directory=True)
    completed = subprocess.run(
        ["sh", str(wrapper), "render-check", str(FIXTURE), "-o", "json"],
        env=dict(os.environ, HELM_PLUGIN_DIR=str(plugin)),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["status"] == "NO_DIFFERENCES_OBSERVED"
    # Verify Helm's actual plugin dispatch too, without installing or updating
    # anything in the user's plugin directory or invoking install hooks.
    (plugin / "bin").mkdir()
    launcher = plugin / "bin/valuetrace"
    shutil.copyfile(wrapper, launcher)
    launcher.chmod(0o700)
    shutil.copyfile(wrapper.parents[1] / "plugin.yaml", plugin / "plugin.yaml")
    completed = subprocess.run(
        [HELM, "valuetrace", "render-check", str(FIXTURE.resolve()), "-o", "json"],
        env=dict(
            os.environ,
            HELM_PLUGINS=str(tmp_path),
            HELM_CONFIG_HOME=str(tmp_path / "config"),
            HELM_CACHE_HOME=str(tmp_path / "cache"),
            HELM_DATA_HOME=str(tmp_path / "data"),
        ),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["status"] == "NO_DIFFERENCES_OBSERVED"


@pytest.mark.skipif(not HELM, reason="Installed Helm required; no downloads")
def test_real_helm_values_order_supported_overrides_invalid_chart_and_failure_redaction(tmp_path):
    chart = tmp_path / "chart"
    shutil.copytree(FIXTURE, chart)
    one, two = tmp_path / "1.yaml", tmp_path / "2.yaml"
    one.write_text("message: first\n")
    two.write_text("message: second\n")
    renderer = HelmCliRenderer()
    req = replace(
        request(),
        chart=chart,
        helm_executable=HELM,
        values_files=(one, two),
        overrides=(HelmOverride("--set-string", "message=private-input"),),
    )
    result = check_reproducibility(req, renderer)
    assert result.complete
    resource = next(r for r in result.samples[0].resources if r.identity.kind == "ConfigMap")
    assert resource.manifest["data"]["message"] == "private-input"
    assert "private-input" not in json.dumps(safe_report(result, renderer.semantics))
    (chart / "templates/fail.yaml").write_text('{{ fail "private-helm-failure" }}')
    result = check_reproducibility(req, renderer)
    assert result.status == CheckStatus.INCONCLUSIVE
    assert "private-helm-failure" not in json.dumps(safe_report(result, renderer.semantics))
    (chart / "Chart.yaml").write_text("private-chart-input: [invalid")
    assert check_reproducibility(req, renderer).status == CheckStatus.INCONCLUSIVE


def test_existing_trace_and_explain_still_work():
    for args in (
        [str(FIXTURE), "-o", "json"],
        [str(FIXTURE), "--explain", "message", "-o", "json"],
    ):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            assert main(args) == 0
        assert "stable" in output.getvalue()
