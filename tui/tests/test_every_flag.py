"""Run every command-line option of the terminal UI for real."""

from __future__ import annotations

import argparse
import re

import pytest
from conftest import DEMO

from valuetrace_tui import cli
from valuetrace_tui.core.helm import detect_helm
from valuetrace_tui.ui import app as ui

CHART = str(DEMO / "chart")
STAGING = str(DEMO / "staging.yaml")
REPORT = f"--report {CHART}"
USAGE = f"--usage {CHART} -f {STAGING}"

# option: (arguments, exit code, what must appear, arguments without the option)
ROWS = {
    "chart": (REPORT, 0, "Chart: demo-app", None),
    "--report": (REPORT, 0, "NAME +VALUE +FROM", None),
    "--values": (f"{REPORT} -f {STAGING}", 0, "staging.yaml", REPORT),
    "--set": (f"{REPORT} --set image.tag=v9", 0, "v9", REPORT),
    "--set-string": (f"{REPORT} --set-string image.tag=0012", 0, '"0012"', REPORT),
    "--set-file": (f"{REPORT} --set-file image.tag=TEXT", 0, "FROM-FILE", REPORT),
    "--set-json": (f'{REPORT} --set-json image.tag="v8"', 0, "v8", REPORT),
    "--set-literal": (f"{REPORT} --set-literal image.tag=a,b", 0, "a,b", REPORT),
    "--reference-values": (f"{REPORT} --reference-values EXTRA", 0, "required", REPORT),
    "--deny-source": (f"{REPORT} -f {STAGING} --deny-source *staging*", 0, "(?i)denied", REPORT),
    "--deny-cli-overrides": (
        f"{REPORT} --set a.b=1 --deny-cli-overrides",
        0,
        "(?i)denied|not allowed",
        f"{REPORT} --set a.b=1",
    ),
    "--redact-pattern": (f"{REPORT} --redact-pattern tag*", 0, r"image\.tag +<?redacted", REPORT),
    "--redact-path": (f"{REPORT} --redact-path image.tag", 0, r"image\.tag +<?redacted", REPORT),
    "--no-redact": (f"{REPORT} --set db.password=CANARY --no-redact", 0, "CANARY", REPORT),
    "--helm-major-version": (
        f"{REPORT} -f TWO --helm-major-version 4",
        0,
        "second",
        f"{REPORT} -f TWO --helm-major-version 3",
    ),
    "--fail-on": (f"{REPORT} -f BAD --fail-on error", 2, "port", REPORT),
    "--usage": (USAGE, 0, "(?i)not seen|unused", None),
    "--where": (f"--where image.tag {CHART}", 0, r"image\.tag", None),
    "--fail-on-unused": ("--usage CHART --fail-on-unused", 2, "NOT SEEN", "--usage CHART"),
    "--check": ("--check", 0, "engine", None),
    "--version": ("--version", 0, r"valuetrace-tui \d", None),
    "--clear-session": ("--clear-session", 0, "(?i)session", None),
    # Each renders a ConfigMap only under its own condition (CTX/templates/a.yaml).
    "--namespace": ("--usage CTX -n prod", 0, r"used +ns ", "--usage CTX"),
    "--release-name": ("--usage CTX --release-name shop", 0, r"used +rel ", "--usage CTX"),
    "--kube-version": ("--usage CTX --kube-version 1.19.0", 0, r"used +kube ", "--usage CTX"),
    "--api-versions": (
        "--usage CTX --api-versions example.com/v9",
        0,
        r"used +api ",
        "--usage CTX",
    ),
}
RENDERS = {"--usage", "--where", "--fail-on-unused", "--namespace", "--release-name"}
RENDERS |= {"--kube-version", "--api-versions"}
OPENS_THE_SCREEN = {"--analyze", "--no-session"}


def run(capsys, words: list[str]) -> tuple[int, str]:
    capsys.readouterr()
    try:
        code = cli.main(words)
    except SystemExit as stopped:
        code = int(stopped.code or 0)
    shown = capsys.readouterr()
    assert "Traceback" not in shown.err
    return code, shown.out + shown.err


@pytest.mark.parametrize("option", ROWS)
def test_option(option, tmp_path, capsys, monkeypatch):
    arguments, code, shows, without = ROWS[option]
    if option in RENDERS and not detect_helm().binary:
        pytest.skip("finding unused values renders with Helm")
    files = {
        "TEXT": "FROM-FILE",
        "EXTRA": "required: 1\n",
        "TWO": "image: {tag: first}\n---\nimage: {tag: second}\n",
        "BAD": "service: {port: not-a-number}\n",
    }
    files["CHART/Chart.yaml"] = "apiVersion: v2\nname: small\nversion: 1.0.0\n"
    files["CHART/values.yaml"] = "name: web\nforgotten: something\n"
    files["CHART/templates/a.yaml"] = (
        "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: {{ .Values.name }}\n"
    )
    files["CTX/Chart.yaml"] = "apiVersion: v2\nname: ctx\nversion: 1.0.0\n"
    files["CTX/values.yaml"] = "ns: a\nrel: b\nkube: c\napi: d\n"
    files["CTX/templates/a.yaml"] = "".join(
        f"{{{{- if {test} }}}}\n---\napiVersion: v1\nkind: ConfigMap\n"
        f"metadata: {{name: {key}}}\ndata: {{v: {{{{ .Values.{key} | quote }}}}}}\n{{{{- end }}}}\n"
        for key, test in (
            ("ns", 'eq .Release.Namespace "prod"'),
            ("rel", 'eq .Release.Name "shop"'),
            ("kube", 'semverCompare "<1.20.0" .Capabilities.KubeVersion.Version'),
            ("api", '.Capabilities.APIVersions.Has (print "example.com/" "v9")'),
        )
    )
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    actual, text = run(capsys, arguments.split())
    assert actual == code, text
    assert re.search(shows, text), text
    if without:
        plain_code, plain = run(capsys, without.split())
        assert (plain_code, plain) != (actual, text), "the option made no visible difference"


@pytest.mark.parametrize("option", sorted(OPENS_THE_SCREEN))
def test_option_reaches_the_screen(option, monkeypatch):
    started = []
    monkeypatch.setattr(ui.ValueTraceApp, "run", lambda app: started.append(app))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: True, raising=False)
    cli.main([CHART, option])
    assert started, "the terminal UI did not start"


def test_every_option_has_a_row_and_a_help_text():
    options = {}
    for action in cli.build_parser()._actions:
        if not isinstance(action, argparse._HelpAction):
            name = next((o for o in action.option_strings if o.startswith("--")), action.dest)
            options[name] = action.help
    assert set(options) == set(ROWS) | OPENS_THE_SCREEN
    assert all(options.values()), [name for name, text in options.items() if not text]


@pytest.mark.parametrize(
    "words,fix",
    [
        (["--password=hunter2"], "values omitted"),
        (["--fail-on", "hunter2"], "Use one of: error, warning"),
        (["--valeus", "hunter2"], "Did you mean '--values'?"),
    ],
)
def test_wrong_options_say_the_fix_and_never_repeat_input(capsys, words, fix):
    """Status 1, not argparse's 2: 2 means that problems were found in the chart."""
    code, text = run(capsys, words)
    assert code == 1 and fix in text and "hunter2" not in text


@pytest.mark.parametrize("spelling", ["--helm-major-version", "--helm-major"])
@pytest.mark.parametrize("major", [3, 4])
def test_helm_major_version_has_the_engines_name_and_keeps_the_old_one(spelling, major):
    """The README documents --helm-major-version, the engine's name; --helm-major still works."""
    args = cli.build_parser().parse_args([CHART, spelling, str(major)])
    assert args.helm_major == major


def test_helm_major_version_rejects_other_versions(capsys):
    code, text = run(capsys, [CHART, "--report", "--helm-major-version", "5"])
    assert code == 1 and "Use one of: 3, 4" in text
