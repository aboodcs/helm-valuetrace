from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from valuetrace_tui import __version__, cli
from valuetrace_tui.core import engine_api


def test_parser_maps_options():
    args = cli.build_parser().parse_args(
        [
            "chart",
            "-f",
            "a.yaml",
            "-f",
            "b.yaml",
            "--set",
            "x=1",
            "--set-json",
            "y={}",
            "--deny-source",
            "*d*",
            "--no-redact",
            "--helm-major",
            "4",
            "--analyze",
        ]
    )
    assert [str(f) for f in args.values] == ["a.yaml", "b.yaml"]
    assert args.set == ["x=1"] and args.set_json == ["y={}"]
    assert args.no_redact and args.helm_major == 4 and args.analyze


def test_check_reports_engine(capsys):
    assert cli.main(["--check"]) == 0
    out = capsys.readouterr().out
    assert __version__ in out and "helm-valuetrace 0." in out


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0 and __version__ in capsys.readouterr().out


def test_refuses_to_run_without_a_terminal(capsys):
    # pytest's captured stdin/stdout are not TTYs
    assert cli.main([]) == 1
    assert "interactive terminal" in capsys.readouterr().err


def test_missing_engine_gives_install_instructions(monkeypatch, capsys):
    monkeypatch.setattr(engine_api, "ENGINE_IMPORT_ERROR", "ImportError: nope")
    assert cli.main([]) == 1
    err = capsys.readouterr().err
    assert "0.3.0 pre-release" in err and "  pip install helm-valuetrace\n" in err
    assert "pip install -e . -e ./tui" in err  # the steps for a checkout stay


def test_incompatible_engine_version_is_rejected(monkeypatch):
    monkeypatch.setattr(engine_api.helm_valuetrace, "__version__", "0.3.1")
    status = engine_api.check_engine()
    assert not status.ok and "supports 0.3.0 pre-releases" in status.message
    monkeypatch.setattr(engine_api.helm_valuetrace, "__version__", "0.1.9")
    assert not engine_api.check_engine().ok
    monkeypatch.setattr(engine_api.helm_valuetrace, "__version__", "0.3.0")
    assert not engine_api.check_engine().ok  # final 0.3.0 needs a deliberate bump


def test_engine_prereleases_of_this_repo_are_accepted(monkeypatch):
    for version in ("0.3.0rc6.dev15", "0.3.0rc1", "0.3.0a2", "0.3.0.dev3"):
        monkeypatch.setattr(engine_api.helm_valuetrace, "__version__", version)
        assert engine_api.check_engine().ok, version
    # 0.2.x lacks functions the TUI now needs; it used to be listed as supported.
    for version in ("0.3.1rc1", "0.4.0.dev1", "0.3.0rc1x", "0.2.0", "0.2.9"):
        monkeypatch.setattr(engine_api.helm_valuetrace, "__version__", version)
        assert not engine_api.check_engine().ok, version


def test_missing_engine_function_is_detected(monkeypatch):
    from helm_valuetrace import cli as engine_cli

    monkeypatch.delattr(engine_cli, "_schema_permits_key")
    status = engine_api.check_engine()
    assert not status.ok
    assert "helm_valuetrace.cli._schema_permits_key" in status.message


def test_clear_session(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    from valuetrace_tui.core.session import SessionStore, default_session_path

    SessionStore(default_session_path()).remember(tmp_path, ())
    assert cli.main(["--clear-session"]) == 0
    assert "Removed" in capsys.readouterr().out
    assert not default_session_path().exists()


def test_module_entry_point_runs():
    proc = subprocess.run(
        [sys.executable, "-m", "valuetrace_tui", "--check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0 and "engine" in proc.stdout


def test_engine_contract_surface_exists():
    for name in (
        "trace_values",
        "final_assignment",
        "flatten_values",
        "load_values_file",
        "format_explain",
        "redact_value",
        "parse_all_set_arguments",
        "discover_subcharts",
        "helm3_values_documents",
        "load_schema",
    ):
        assert callable(getattr(engine_api, name)), name


def test_report_prints_table_problems_and_never_secrets(capsys, monkeypatch):
    from conftest import DEMO

    monkeypatch.setenv("NO_COLOR", "1")
    code = cli.main(
        [
            "--report",
            str(DEMO / "chart"),
            "-f",
            str(DEMO / "staging.yaml"),
            "-f",
            str(DEMO / "local-debug.yaml"),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0  # no --fail-on: reporting never fails the shell
    assert "NAME" in out and "image.tag" in out and "local-debug.yaml" in out
    assert "Did you mean 'image.pullPolicy'?" in out
    assert "staging-password-123" not in out and "<redacted>" in out


def test_report_fail_on_sets_exit_status(capsys):
    from conftest import DEMO

    clean = ["--report", str(DEMO / "chart"), "-f", str(DEMO / "staging.yaml")]
    assert cli.main([*clean, "--fail-on", "error"]) == 0  # staging.yaml has no errors
    bad = ["--report", str(DEMO / "chart"), "-f", str(DEMO / "local-debug.yaml")]
    assert cli.main([*bad, "--fail-on", "warning"]) == 2
    assert cli.main([*bad, "--fail-on", "error"]) == 2  # schema rejects replicaCount: "3"
    assert cli.main(bad) == 0
    capsys.readouterr()


def test_report_friendly_error_for_missing_chart(capsys, tmp_path):
    code = cli.main(["--report", str(tmp_path / "nope")])
    err = capsys.readouterr().err
    assert code == 1 and "Cannot analyze" in err and "does not exist" in err


def test_report_never_cuts_a_name_or_the_line_number(tmp_path, capsys):
    """The file and line are the answer; only a long value may be shortened, visibly."""
    chart = tmp_path / "chart"
    chart.mkdir()
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: a\nversion: 1.0.0\n")
    key = "a-very-long-name-for-a-setting-that-does-not-fit"
    (chart / "values.yaml").write_text(f"{key}:\n  inner: short\ntext: {'x' * 60}\n")
    override = tmp_path / "environments" / "production-europe-west" / "values-override.yaml"
    override.parent.mkdir(parents=True)
    override.write_text(f"# comment\n{key}:\n  inner: other\n")
    assert cli.main(["--report", str(chart), "-f", str(override)]) == 0
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if f"{key}.inner" in line)
    assert "values-override.yaml:3 " in row and row.rstrip().endswith("changed")
    assert "x…" in next(line for line in out.splitlines() if line.startswith("  text "))


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--usage", "--fail-on", "warning"], "--fail-on needs --report"),
        (["--fail-on", "error"], "--fail-on needs --report"),
        (["--report", "--fail-on-unused"], "--fail-on-unused needs --usage"),
        (["--fail-on-unused"], "--fail-on-unused needs --usage"),
        (["--report", "--usage"], "--report and --usage cannot be used together"),
        (["--report", "--where", "x"], "--report and --where cannot be used together"),
        (["--usage", "--where", "x"], "--usage and --where cannot be used together"),
    ],
)
def test_options_that_would_be_ignored_are_refused(argv, message, capsys):
    # B9: each of these used to run with one option silently ignored.
    from helpers import DEMO

    assert cli.main([str(DEMO / "chart"), *argv]) == 1
    captured = capsys.readouterr()
    assert message in captured.err and captured.out == ""


@pytest.mark.parametrize("extra", [["--report"], ["--usage"]])
def test_closed_pipe_ends_quietly(tmp_path, extra):
    # B1: ``vt CHART --report | head -1`` printed a traceback.
    import os

    chart = tmp_path / "c"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text("".join(f"k{i}: v{i}\n" for i in range(4000)))
    (chart / "templates" / "cm.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: x}\ndata: {a: {{ .Values.k1 }}}\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-m", "valuetrace_tui", str(chart), *extra],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=dict(os.environ),
    )
    process.stdout.readline()
    process.stdout.close()
    error = process.stderr.read().decode()
    assert (process.wait(timeout=300), error) == (141, "")


def test_report_lists_keys_removed_by_null(tmp_path, capsys):
    # B5: a file with ``db: null`` deleted a section and the report said "0 problems".
    chart = tmp_path / "c"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text("db:\n  host: x\nkeep: 1\n")
    (tmp_path / "o.yaml").write_text("db: null\n")
    assert cli.main([str(chart), "-f", str(tmp_path / "o.yaml"), "--report"]) == 0
    out = capsys.readouterr().out
    assert "Removed by null" in out
    assert any(
        line.split()[:1] == ["db"] and line.endswith("o.yaml:1") for line in out.splitlines()
    )
    assert "1 values, 1 removed by null, 0 problem(s)" in out


def test_report_names_a_values_folder(tmp_path, capsys):
    # C9: vt -f DIRECTORY said "Unsafe or changing local input".
    chart = tmp_path / "c"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    assert cli.main([str(chart), "-f", str(chart / "templates"), "--report"]) == 1
    err = capsys.readouterr().err
    assert "templates is a folder; -f needs a values file" in err
    assert "Unsafe" not in err


def _packaged_demo(tmp_path):
    import shutil
    import tarfile

    source = Path(__file__).resolve().parents[1] / "src/valuetrace_tui/demo/shop"
    shutil.copytree(source, tmp_path / "shop")
    archive = tmp_path / "shop-1.0.0.tgz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(tmp_path / "shop", arcname="shop")
    return archive


def test_report_reads_a_chart_archive(tmp_path, capsys):
    # B13: vt chart.tgz said "chart archives are not supported".
    archive = _packaged_demo(tmp_path)
    assert cli.main([str(archive), "-f", str(tmp_path / "shop/prod.yaml"), "--report"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("Chart: shop 1.0.0")
    assert "prod.yaml:4" in out


def test_archive_stays_unpacked_while_the_app_runs(tmp_path, monkeypatch):
    archive = _packaged_demo(tmp_path)
    seen = {}

    def fake_launch(args, chart_arg, sets):
        seen["chart"] = Path(chart_arg)
        seen["exists"] = (Path(chart_arg) / "Chart.yaml").is_file()
        seen["no_session"] = args.no_session
        return 0

    monkeypatch.setattr(cli, "_launch", fake_launch)
    assert cli.main([str(archive)]) == 0
    assert seen["exists"] and seen["no_session"]
    assert not seen["chart"].exists()  # removed when vt returns


def test_missing_archive_is_named(tmp_path, capsys):
    assert cli.main([str(tmp_path / "nope.tgz"), "--report"]) == 1
    assert "Chart archive not found" in capsys.readouterr().err


_CONTEXT_TEMPLATE = """\
{{- if eq .Release.Namespace "prod" }}
apiVersion: v1
kind: ConfigMap
metadata: {name: ns}
data: {v: {{ .Values.nsValue | quote }}}
{{- end }}
{{- if semverCompare "<1.20.0" .Capabilities.KubeVersion.Version }}
---
apiVersion: v1
kind: ConfigMap
metadata: {name: kube}
data: {v: {{ .Values.kubeValue | quote }}}
{{- end }}
{{- $api := "example.com/v9" }}
{{- if .Capabilities.APIVersions.Has $api }}
---
apiVersion: v1
kind: ConfigMap
metadata: {name: api}
data: {v: {{ .Values.apiValue | quote }}}
{{- end }}
{{- if eq .Release.Name "shop" }}
---
apiVersion: v1
kind: ConfigMap
metadata: {name: rel}
data: {v: {{ .Values.relValue | quote }}}
{{- end }}
"""


@pytest.fixture
def context_chart(tmp_path):
    chart = tmp_path / "c"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text("nsValue: a\nkubeValue: b\napiValue: c\nrelValue: d\n")
    (chart / "templates" / "cm.yaml").write_text(_CONTEXT_TEMPLATE)
    return chart


def _used(out: str) -> set[str]:
    return {line.split()[1] for line in out.splitlines() if line.strip().startswith("used ")}


def test_render_context_options_reach_helm(context_chart, capsys, monkeypatch):
    # B15: without them these four values could only be "not sure".
    from valuetrace_tui.core import usage

    monkeypatch.setattr(usage, "_CONTEXT", usage.RenderContext())
    assert cli.main([str(context_chart), "--usage"]) == 0
    assert _used(capsys.readouterr().out) == set()
    argv = [str(context_chart), "--usage", "-n", "prod", "--kube-version", "1.19.0"]
    argv += ["--api-versions", "example.com/v9", "--release-name", "shop"]
    assert cli.main(argv) == 0
    assert _used(capsys.readouterr().out) == {"nsValue", "kubeValue", "apiValue", "relValue"}
    assert cli.main([str(context_chart), "--where", "nsValue", "-n", "prod"]) == 0
    assert "ConfigMap/ns" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv",
    [
        ["--release-name=--post-renderer=x"],
        ["--release-name", "Shop"],
        ["--namespace=-x"],
        ["--kube-version", "latest"],
        ["--api-versions=-x"],
    ],
)
def test_render_context_values_that_could_be_flags_are_refused(context_chart, argv, capsys):
    assert cli.main([str(context_chart), "--usage", *argv]) == 1
    assert "invalid value" in capsys.readouterr().err


def test_render_context_flags_are_single_arguments():
    from valuetrace_tui.core.usage import RenderContext

    flags = RenderContext("r", "prod", "1.30.0", ("a/v1",)).flags()
    assert flags == ("--namespace=prod", "--kube-version=1.30.0", "--api-versions=a/v1")
    assert RenderContext().flags() == ()


@pytest.fixture
def null_chart(tmp_path):
    chart = tmp_path / "c"
    (chart / "templates").mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (chart / "values.yaml").write_text("resources:\n  limits:\n    cpu: 1\nkeep: 1\n")
    (chart / "templates" / "cm.yaml").write_text("apiVersion: v1\nkind: ConfigMap\n")
    (tmp_path / "o.yaml").write_text("resources:\n  limits: null\n")
    return chart


def test_where_tells_the_story_of_a_key_removed_by_null(null_chart, capsys):
    # C8: it said "No value named" and exited 1.
    over = str(null_chart.parent / "o.yaml")
    assert cli.main([str(null_chart), "-f", over, "--where", "resources.limits.cpu"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "resources.limits.cpu = <removed>"
    assert out[1] == "  set by : chart defaults (values.yaml):3"
    assert out[2].startswith("  removed: ") and "o.yaml:2 sets resources.limits to null" in out[2]
    assert cli.main([str(null_chart), "-f", over, "--where", "resources.limits"]) == 0
    out = capsys.readouterr().out
    assert "(resources.limits.cpu)" in out and "sets it to null" in out


def test_where_still_says_no_value_for_unknown_names(null_chart, capsys):
    assert cli.main([str(null_chart), "--where", "nothing.here"]) == 1
    assert "No value named" in capsys.readouterr().err
