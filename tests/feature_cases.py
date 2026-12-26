"""One real run for every command-line option: with it, and without it.

``docs/FEATURES.md`` is generated from this table, and ``test_every_flag.py`` runs
it. A new option without a row here fails the build.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path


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
    }
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    # Two commits, for history: the first one has another port.
    (folder / "port.yaml").write_text("port: 8080\n")
    commit(folder, "First")
    (folder / "port.yaml").write_text(files["port.yaml"])
    commit(folder, "Second")


def commit(folder: Path, subject: str) -> None:
    git = ["git", "-C", str(folder), "-c", "user.name=Sam", "-c", "user.email=sam@example.test"]
    git += ["-c", "commit.gpgSign=false", "-c", "init.defaultBranch=main"]
    for words in (["init", "-q"], ["add", "-A"], ["commit", "-qm", subject]):
        subprocess.run([*git, *words], check=True, capture_output=True, timeout=30)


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


def _history() -> list[Case]:
    base = "port app -f port.yaml"

    def row(option: str, args: str, shows: str, without: str = base, **more) -> Case:
        return Case("history", option, args, 0, shows, without, **more)

    return [
        row("words", base, "8080 -> 8081", "size app -f port.yaml", without_code=1),
        row("--values", base, "8080 -> 8081", "port app"),
        row("--set", f"{base} --set port=9", r"Now: 9  \(--set\[1\]\)"),
        row("--set-string", f"{base} --set-string port=9", 'Now: "9"'),
        row("--set-json", f"{base} --set-json port=[1]", r"Now: \[1\]"),
        row("--set-file", f"{base} --set-file port=text.txt", "FROM-FILE"),
        row("--set-literal", f"{base} --set-literal port=a,b", "a,b"),
        row("--limit", f"{base} --limit 1", "There are older changes"),
        row(
            "--helm-major-version",
            "port app -f two-documents.yaml --helm-major-version 4",
            "Now: 2",
            "port app -f two-documents.yaml --helm-major-version 3",
        ),
        row("--output", f"{base} -o json", r'"reason": "port.yaml:1 was changed"'),
        row(
            "--wide",
            f"name app --set name={'w' * 80} --wide",
            "w{80}",
            f"name app --set name={'w' * 80}",
        ),
        row("--redact-path", f"{base} --redact-path port", "<redacted> -> <redacted>"),
        row("--redact-pattern", f"{base} --redact-pattern po*", "<redacted> -> <redacted>"),
        row("--no-redact", "password app --no-redact", "CANARY-1", "password app"),
        row("--version", "--version", r"\d+\.\d+\.\d+"),
    ]


def all_cases() -> list[Case]:
    return [*_trace(), *_diff(), *_history()]


def parsers() -> dict:
    """Every argument parser of the engine, by command name."""
    from helm_valuetrace import cli, diff_cli
    from helm_valuetrace.history import cli as history_cli

    return {
        "trace": cli.build_parser(),
        "diff": diff_cli.build_parser(),
        "history": history_cli.build_parser(),
    }


def option_name(action) -> str:
    """The long spelling of an option, or the name of a positional argument."""
    return next((o for o in action.option_strings if o.startswith("--")), action.dest)
