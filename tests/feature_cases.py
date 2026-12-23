"""One real run for every command-line option: with it, and without it.

``docs/FEATURES.md`` is generated from this table, and ``test_every_flag.py`` runs
it. A new option without a row here fails the build.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Accepted on the command line but answered with "put it in a file and use -f".
REFUSED = {("render-check", "--set-file")} | {
    ("whynot", f"--{kind}") for kind in ("set", "set-string", "set-json", "set-literal", "set-file")
}
RULE = "SERVICE_SELECTOR_NO_RENDERED_DEPLOYMENT_MATCH"

# Fails the rendering unless Helm was started with the values the gate asks for.
GATE = """\
{{- $seen := dict "release" .Release.Name "namespace" .Release.Namespace
  "kube" .Capabilities.KubeVersion.Version "upgrade" (toString .Release.IsUpgrade)
  "api" (toString (.Capabilities.APIVersions.Has "example.test/v1")) }}
{{- range $name, $wanted := .Values.gate }}
{{- if ne (get $seen $name) $wanted }}{{ fail "gate" }}{{ end }}
{{- end }}
"""


@dataclass(frozen=True)
class Case:
    """``args`` must give ``code`` and show ``shows``; ``without`` must not."""

    command: str
    option: str
    args: str
    code: int = 0
    shows: str = ""
    without: str | None = None
    without_code: int = 0
    creates: str = ""


def helm() -> tuple[str, str, str]:
    """Return the Helm program, its major version and its exact version."""
    binary = os.environ.get("HELM_BIN") or shutil.which("helm") or ""
    if not binary:
        return "", "4", ""
    version = subprocess.run(
        [binary, "version", "--template", "{{.Version}}"],
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    ).stdout.strip()
    return binary, re.match(r"v?(\d+)", version)[1], version


def write(folder: Path) -> None:
    """Create the charts and files that the rows below refer to."""
    files = {
        "app/Chart.yaml": "apiVersion: v2\nname: app\nversion: 1.0.0\n"
        "dependencies:\n  - {name: child, version: 1.0.0}\n",
        "app/values.yaml": "port: 80\nname: web\npassword: CANARY-1\nunused: 1\n",
        "app/values.schema.json": '{"properties": {"port": {"type": "integer"}}}',
        "app/templates/a.yaml": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n"
        "  name: {{ .Values.name }}\ndata:\n  port: {{ .Values.port | quote }}\n",
        "app/charts/child/Chart.yaml": "apiVersion: v2\nname: child\nversion: 1.0.0\n",
        "app/charts/child/values.yaml": "size: 7\n",
        "plain/Chart.yaml": "apiVersion: v2\nname: plain\nversion: 1.0.0\n",
        "plain/values.yaml": "port: 80\n",
        "port.yaml": "port: 8081\n",
        "extra.yaml": "typo: 1\n",
        "bad-type.yaml": "port: text\n",
        "two-documents.yaml": "port: 1\n---\nport: 2\n",
        "reference.yaml": "port: 1\nname: x\npassword: x\nunused: 1\nrequired: here\n",
        "text.txt": "FROM-FILE",
        "gates/release.yaml": "gate: {release: shop}\n",
        "gates/namespace.yaml": "gate: {namespace: team-a}\n",
        "gates/kube.yaml": "gate: {kube: v1.31.0}\n",
        "gates/upgrade.yaml": 'gate: {upgrade: "true"}\n',
        "gates/api.yaml": 'gate: {api: "true"}\n',
    }
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    for name in ("before", "after-release", "after-selector"):
        shutil.copy(ROOT / f"examples/investigation/{name}.yaml", folder)
    shutil.copytree(ROOT / "examples/investigation/chart", folder / "web")
    (folder / "web/templates/gate.yaml").write_text(GATE)
    shutil.copytree(folder / "web", folder / "parent")
    with (folder / "parent/Chart.yaml").open("a") as chart:
        chart.write("dependencies:\n  - {name: child, version: 1.0.0}\n")
    shutil.copytree(folder / "app/charts/child", folder / "parent/charts/child")


def _trace() -> list[Case]:
    def row(option: str, args: str, shows: str, code: int = 0, without: str = "app", **more):
        return Case("trace", option, args, code, shows, without, **more)

    return [
        Case("trace", "chart", "app", shows="port"),
        Case("trace", "subcommand", "app explain port", shows="app/values.yaml"),
        Case("trace", "explain_key", "app explain name", shows="web"),
        row("--explain", "app --explain port -f port.yaml", "port.yaml"),
        row("--values", "app -f port.yaml", "8081"),
        row("--set", "app --set port=8082", "8082"),
        row("--set-string", "app --set-string port=0083 -o json", '"0083"'),
        row("--set-file", "app --set-file name=text.txt", "FROM-FILE"),
        row("--set-json", 'app --set-json name={"deep":5}', "name.deep"),
        row("--set-literal", "app --set-literal name=a,b=c", "a,b=c"),
        row("--reference-values", "app --reference-values reference.yaml", "required"),
        row(
            "--strict-unknown",
            "plain -f extra.yaml --strict-unknown",
            "Unknown key",
            2,
            "plain",
        ),
        row(
            "--strict-reference",
            "app --reference-values reference.yaml --strict-reference",
            "required",
            2,
        ),
        row("--deny-source", "app -f port.yaml --deny-source *port*", "port.yaml", 2),
        row("--deny-cli-overrides", "app --set port=1 --deny-cli-overrides", "--set", 2),
        row("--strict-schema", "app -f bad-type.yaml --strict-schema", "port", 2, "app"),
        row("--redact-path", "app --redact-path name", r"name +<redacted>"),
        row("--redact-pattern", "app --redact-pattern na*", r"name +<redacted>"),
        row("--no-redact", "app --no-redact", "CANARY-1"),
        row("--output", "app -o json", r'"values": \['),
        row("--only-overridden", "app -f port.yaml --only-overridden", r"\A(?!.*unused)"),
        row(
            "--wide",
            "app --set name=wwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwww --wide",
            "w{60}",
            without="app --set name=wwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwwww",
        ),
        row("--path", "app --path port", r"\A(?!.*unused)"),
        row("--template-analysis", "app --template-analysis", "(?i)template"),
        row("--experimental-subcharts", "app --experimental-subcharts", "Subcharts found"),
        row("--local-dependencies", "app --local-dependencies", "Validated local dependency scope"),
        row(
            "--helm-major-version",
            "app -f two-documents.yaml --helm-major-version 4",
            r"port +2 ",
            without="app -f two-documents.yaml --helm-major-version 3",
        ),
        row("--version", "--version", r"\d+\.\d+\.\d+"),
    ]


def _diff() -> list[Case]:
    base = "--before-chart app --after-chart app"
    rows = [
        Case("diff", "--before-chart", base, shows="0 changed:"),
        Case("diff", "--after-chart", base, shows="0 changed:"),
    ]

    def row(option: str, args: str, shows: str, code: int = 0, without: str = base, wcode: int = 0):
        rows.append(Case("diff", option, f"{base} {args}", code, shows, without, wcode))

    for side in ("before", "after"):
        for option, value, shows in (
            ("values", "port.yaml", "8081"),
            ("set", "port=8082", "8082"),
            ("set-string", "port=0083", '"0083"'),
            ("set-file", "name=text.txt", "FROM-FILE"),
            ("set-json", 'name={"deep":5}', '{"deep":5}'),
            ("set-literal", "name=a,b=c", "a,b=c"),
            ("source-root", ". --{side}-values port.yaml", "port.yaml"),
        ):
            row(f"--{side}-{option}", f"--{side}-{option} {value.replace('{side}', side)}", shows)
        other = "after" if side == "before" else "before"
        row(
            f"--{side}-helm-major-version",
            f"--{side}-helm-major-version 3 --{other}-helm-major-version 4",
            "Helm 3 -> 4 rules" if side == "before" else "Helm 4 -> 3 rules",
            without=f"{base} --helm-major-version 4",
        )
        row(
            f"--{side}-reference-values",
            f"--{side}-reference-values reference.yaml --{other}-reference-values "
            "app/values.yaml --strict-reference",
            f"{side.upper()} diagnostics: 0 unknown keys, 1 missing",
            2,
        )
        row(
            f"--{side}-deny-source",
            f"--{side}-values port.yaml --{side}-deny-source *port*",
            "(?i)denied",
            2,
        )
    row(
        "--helm-major-version",
        "--helm-major-version 4",
        r"\(Helm 4 rules\)",
        without=f"{base} --helm-major-version 3",
    )
    both = "--after-set port=1 --after-set name=x"
    row("--path", f"{both} --path port", "1 changed:", without=f"{base} {both}")
    row("--redact-path", f"{both} --redact-path name", "redacted", without=f"{base} {both}")
    row("--redact-pattern", f"{both} --redact-pattern na*", "redacted", without=f"{base} {both}")
    row("--output", "-o json", r"\A\s*\{")
    # C4: the default is two lines a key; --verbose is the full record.
    row("--verbose", f"{both} --verbose", "provenance_complete=true", without=f"{base} {both}")
    row("--fail-on-changes", f"{both} --fail-on-changes", "2 changed", 5, f"{base} {both} -o json")
    # B7: port=80 equals the default, so only its source changes; shown only with the option.
    row(
        "--include-source-changes",
        "--after-set port=80 --include-source-changes --fail-on-changes",
        "same value, set elsewhere",
        5,
        f"{base} --after-set port=80 --fail-on-changes",
    )
    rows.append(
        Case(
            "diff",
            "--strict-unknown",
            "--before-chart plain --after-chart plain --after-values extra.yaml --strict-unknown",
            2,
            "AFTER diagnostics: 1 unknown",
            base,
        )
    )
    row("--strict-schema", "--after-values bad-type.yaml --strict-schema", "(?i)schema", 2)
    row(
        "--strict-reference",
        "--before-reference-values reference.yaml --after-reference-values reference.yaml "
        "--strict-reference",
        "1 missing reference keys",
        2,
    )
    row("--deny-cli-overrides", "--after-set port=1 --deny-cli-overrides", "(?i)denied", 2)
    row(
        "--experimental-subcharts",
        "--experimental-subcharts --after-set child.size=8",
        "child.size",
        without=base,
    )
    rows.append(Case("diff", "--version", "--version", shows=r"\d+\.\d+\.\d+"))
    return rows


def _rendering(command: str) -> list[Case]:
    """Options that control how Helm is started, the same on every rendering command."""
    tail = {
        "render-check": "",
        "impact": "--helm-major-version {major}",
        "diagnose": "--helm-major-version {major}",
        "whynot": "--expect-kind Ingress --helm-major-version {major}",
        "autopsy": f"--rule {RULE} --helm-major-version {{major}}",
    }[command]

    def run(gate: str = "") -> str:
        file = f"gates/{gate}.yaml" if gate else "before.yaml"
        if command in ("render-check", "whynot"):
            return f"web -f {file} {tail}"
        return f"web --before-values {file} --after-values {file} " + (
            f"--after-values after-release.yaml {tail}"
        )

    good = run()
    rows = [Case(command, "chart", good)]
    for option, value, gate in (
        ("--release-name", "shop", "release"),
        ("--namespace", "team-a", "namespace"),
        ("--kube-version", "1.31.0", "kube"),
        ("--api-versions", "example.test/v1", "api"),
        ("--is-upgrade", "", "upgrade"),
    ):
        rows.append(Case(command, option, f"{run(gate)} {option} {value}", 0, "", run(gate), 3))
    for option, value in (
        ("--helm-executable", "./no-such-helm"),
        ("--helm-version", "v9.9.9"),
        ("--timeout", "0.001"),
        ("--max-output-bytes", "20"),
    ):
        rows.append(Case(command, option, f"{good} {option} {value}", 3, "", good))
    rows.append(Case(command, "--output", f"{good} -o json", 0, r"\A\s*\{", good))
    advice = "helm-valuetrace impact" if command == "diagnose" else "Use --samples"
    rows.append(Case(command, "--samples", f"{good} --samples 99", 3, advice, good))
    return rows


def all_cases() -> list[Case]:
    rows = [*_trace(), *_diff()]
    for command in ("render-check", "impact", "diagnose", "whynot", "autopsy"):
        rows += _rendering(command)
    release = "web --before-values before.yaml --after-values after-release.yaml"
    for command in ("impact", "diagnose"):
        tail = "--helm-major-version {major}"
        quiet = f"web --before-values before.yaml --after-values before.yaml {tail}"
        loud = f"{release} {tail}"
        shows = "Values: 4; " if command == "impact" else "findings: 1"
        rows += [
            Case(command, "--before-values", loud, 0, shows, quiet),
            Case(command, "--after-values", loud, 0, shows, quiet),
            Case(command, "--helm-major-version", loud, 0, "", f"{release} {tail}0", 1),
            Case(
                command,
                "--local-dependencies",
                f"{loud} --local-dependencies".replace("web ", "parent "),
                0,
                shows,
                loud.replace("web ", "parent "),
                3,
            ),
        ]
    goal = "web -f before.yaml --expect-kind Ingress --helm-major-version {major}"
    # whynot lists the --set options but works from files only: it must say so.
    rows += [
        Case("whynot", f"--{kind}", f"{goal} --{kind} useSecret=true", 3, "pass it with -f", goal)
        for kind in ("set", "set-string", "set-json", "set-literal", "set-file")
    ]
    rows += [
        Case("whynot", "--values", goal),
        Case("whynot", "--helm-major-version", goal, 0, "", f"{goal}0", 1),
        Case("whynot", "--expect-kind", goal, 0, "", goal.replace("Ingress", "Job"), 2),
        Case("whynot", "--expect-name", f"{goal} --expect-name other", 2, "", goal),
        Case("whynot", "--candidate", f"{goal} --candidate useSecret", 2, "", goal),
        Case(
            "whynot",
            "--max-candidates",
            f"{goal} --max-candidates 1",
            2,
            "exhausted: true",
            goal,
        ),
        Case("whynot", "--max-renders", f"{goal} --max-renders 1", 3, "", goal),
        Case("whynot", "--total-timeout", f"{goal} --total-timeout 0.01", 3, "", goal),
        Case("whynot", "--export-witnesses", f"{goal} --export-witnesses w", creates="w"),
    ]
    check = "web -f before.yaml"
    rows += [
        Case("render-check", "--values", "web -f gates/release.yaml", 3, "", check),
        Case("render-check", "--set", f"{check} --set gate.release=no", 3, "", check),
        Case("render-check", "--set-string", f"{check} --set-string gate.release=1", 3, "", check),
        Case(
            "render-check", "--set-json", f'{check} --set-json gate={{"release":"x"}}', 3, "", check
        ),
        Case(
            "render-check", "--set-literal", f"{check} --set-literal gate.release=a,b", 3, "", check
        ),
        Case(
            "render-check",
            "--set-file",
            f"{check} --set-file image=text.txt",
            3,
            "--set-file is not",
            check,
        ),
    ]
    reduce = f"{release} --rule {RULE} --helm-major-version {{major}}"
    other_rule = reduce.replace(RULE, "ENV_CONFIG_CHANGE_WITHOUT_POD_TEMPLATE_UPDATE")
    rows += [
        Case("autopsy", "--before-values", reduce),
        Case("autopsy", "--after-values", reduce),
        Case("autopsy", "--helm-major-version", reduce, 0, "", f"{reduce}0", 1),
        Case("autopsy", "--rule", reduce, 0, "MINIM", other_rule),
        Case("autopsy", "--max-changes", f"{reduce} --max-changes 1", 3, "", reduce),
        Case("autopsy", "--max-evaluations", f"{reduce} --max-evaluations 1", 3, "", reduce),
        Case("autopsy", "--max-renders", f"{reduce} --max-renders 1", 3, "", reduce),
        Case("autopsy", "--total-timeout", f"{reduce} --total-timeout 0.01", 3, "", reduce),
        Case("autopsy", "--export-reduction", f"{reduce} --export-reduction r", creates="r"),
    ]
    return rows


def parsers() -> dict:
    """Every argument parser of the engine, by command name."""
    from helm_valuetrace import cli, diff_cli
    from helm_valuetrace.autopsy.cli import build_autopsy_parser
    from helm_valuetrace.impact.cli import build_impact_parser
    from helm_valuetrace.rendering.cli import build_render_parser
    from helm_valuetrace.whynot.cli import build_whynot_parser

    return {
        "trace": cli.build_parser(),
        "diff": diff_cli.build_parser(),
        "render-check": build_render_parser(),
        "impact": build_impact_parser("impact"),
        "diagnose": build_impact_parser("diagnose"),
        "whynot": build_whynot_parser(),
        "autopsy": build_autopsy_parser(),
    }


def option_name(action) -> str:
    """The long spelling of an option, or the name of a positional argument."""
    return next((o for o in action.option_strings if o.startswith("--")), action.dest)
