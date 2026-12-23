"""The documentation must agree with the programs.

Fails when a version differs between the files that state it, when a link in the README
or the user docs points at a file or heading that does not exist, or when the docs show
an option that helm-valuetrace, valuetrace-tui or vt does not accept.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from helm_valuetrace import __version__ as ENGINE_VERSION
from helm_valuetrace.autopsy.cli import build_autopsy_parser
from helm_valuetrace.cli import build_parser as build_trace_parser
from helm_valuetrace.diff_cli import build_parser as build_diff_parser
from helm_valuetrace.impact.cli import build_impact_parser
from helm_valuetrace.rendering.cli import build_render_parser
from helm_valuetrace.whynot.cli import build_whynot_parser

ROOT = Path(__file__).resolve().parents[1]
REPO_URL = "https://github.com/aboodcs/helm-valuetrace"
RAW_URL = "https://raw.githubusercontent.com/aboodcs/helm-valuetrace/main/"

# The user-facing docs. docs/pilot/ is a record of an old pilot kit, and the changelog
# describes earlier versions, so neither has to match today's programs.
TOP_DOCS = ("README.md", "tui/README.md", "CONTRIBUTING.md", "SECURITY.md")
USER_DOCS = sorted(
    {ROOT / name for name in TOP_DOCS}
    | {p for p in (ROOT / "docs").rglob("*.md") if "pilot" not in p.relative_to(ROOT).parts}
)


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def project_version(pyproject: str) -> str:
    """The [project] version (no tomllib: Python 3.10 is supported)."""
    return re.search(r'^version = "([^"]+)"', read(ROOT / pyproject), re.M).group(1)


# --- versions ---------------------------------------------------------------------------


def semver(version: str) -> str:
    """0.3.0rc6.dev17 (PEP 440) -> 0.3.0-rc.6.dev17 (the Helm plugin's SemVer)."""
    match = re.fullmatch(r"(\d+\.\d+\.\d+)(?:(a|b|rc)(\d+))?(?:\.dev(\d+))?", version)
    assert match, version
    base, kind, number, dev = match.groups()
    text = base + (f"-{kind}.{number}" if kind else "")
    return text + (f".dev{dev}" if dev else "")


def test_the_engine_version_is_the_same_everywhere():
    project = project_version("pyproject.toml")
    plugin = re.search(r"^version:\s*(\S+)", read(ROOT / "plugin.yaml"), re.M).group(1)
    assert project == ENGINE_VERSION, "pyproject.toml and src/helm_valuetrace/__init__.py"
    assert plugin == semver(project), "plugin.yaml"
    for name in ("docs/versioning.md", "docs/engine-cli.md"):
        text = read(ROOT / name)
        assert f"`{project}`" in text or f"**{project}**" in text, name
        assert semver(project) in text, name
    assert f"version-v{project}-" in read(ROOT / "docs/engine-cli.md"), "the version badge"
    assert f"`helm-valuetrace` {project}," in read(ROOT / "docs/FEATURES.md")
    base = re.match(r"\d+\.\d+\.\d+(?:rc\d+)?", project).group(0)
    assert f"Version {base} (engine)" in read(ROOT / "README.md"), "the README preview note"


def test_the_terminal_app_version_is_the_same_everywhere():
    # The app ships in the engine's package; its own version is only in the module.
    project = re.search(
        r'__version__ = "([^"]+)"', read(ROOT / "tui/src/valuetrace_tui/__init__.py")
    ).group(1)
    assert f"and {project} (terminal app)" in read(ROOT / "README.md")
    assert f"`{project}`" in read(ROOT / "docs/versioning.md")
    assert f"`valuetrace-tui` {project}." in read(ROOT / "docs/FEATURES.md")


# --- links ------------------------------------------------------------------------------


def slug(heading: str) -> str:
    """GitHub's anchor for a heading."""
    text = re.sub(r"<[^>]+>", "", heading).strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def anchors(path: Path) -> set[str]:
    text = re.sub(r"```.*?```", "", read(path), flags=re.S)
    found = {slug(h) for h in re.findall(r"^#{1,6}\s+(.+?)\s*#*\s*$", text, flags=re.M)}
    return found | set(re.findall(r'<a (?:name|id)="([^"]+)"', text))


def links(path: Path) -> list[str]:
    text = re.sub(r"```.*?```", "", read(path), flags=re.S)
    found = re.findall(r"\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)", text)
    return found + re.findall(r'<img [^>]*src="([^"]+)"', text)


def broken(path: Path, target: str) -> str | None:
    if target.startswith(RAW_URL):
        local, anchor = ROOT / target[len(RAW_URL) :], ""
    elif target.startswith(REPO_URL):
        rest = target[len(REPO_URL) :]
        match = re.fullmatch(r"(?:/(?:blob|tree)/main/([^#]*))?(?:#(.*))?", rest)
        if not match:
            elsewhere = ("/releases", "/issues", "/pulls", "/actions", ".git")
            return None if rest.startswith(elsewhere) else target
        local = ROOT / (match.group(1) or "README.md")
        anchor = match.group(2) or ""
    elif re.match(r"[a-z]+:", target):
        return None  # another site: not checked here, the tests run without a network
    else:
        file_part, _, anchor = target.partition("#")
        local = (path.parent / file_part) if file_part else path
    if not local.exists():
        return f"{target}: {local.relative_to(ROOT) if ROOT in local.parents else local} is missing"
    if anchor and local.suffix == ".md" and anchor not in anchors(local):
        return f"{target}: no heading #{anchor} in {local.relative_to(ROOT)}"
    return None


@pytest.mark.parametrize("path", USER_DOCS, ids=lambda p: str(p.relative_to(ROOT)))
def test_every_link_points_at_something_that_exists(path):
    problems = [problem for target in links(path) if (problem := broken(path, target))]
    assert not problems, "\n".join(problems)


# --- documented options -----------------------------------------------------------------


def parser_options(parser) -> set[str]:
    return {option for action in parser._actions for option in action.option_strings}


def engine_parsers() -> dict[str, set[str]]:
    return {
        "": parser_options(build_trace_parser()),
        "diff": parser_options(build_diff_parser()),
        "render-check": parser_options(build_render_parser()),
        "impact": parser_options(build_impact_parser("impact")),
        "diagnose": parser_options(build_impact_parser("diagnose")),
        "whynot": parser_options(build_whynot_parser()),
        "autopsy": parser_options(build_autopsy_parser()),
    }


def tui_options() -> set[str]:
    if os.environ.get("GITHUB_ACTIONS") != "true":
        pytest.importorskip("valuetrace_tui", reason="the terminal app is not installed")
    from valuetrace_tui import cli

    return parser_options(cli.build_parser())


# How a command starts in the docs, and which program reads its options.
ENGINE_START = re.compile(
    r"(?:^|[\s(`$])(?:helm-valuetrace|helm valuetrace|\./bin/valuetrace|"
    r"python3? -m helm_valuetrace(?:\.cli)?)(?=\s|$)"
)
TUI_START = re.compile(r"(?:^|[\s(`$])(?:valuetrace-tui|vt|helm valuetrace tui)(?=\s|$)")
SUBCOMMANDS = ("diff", "render-check", "impact", "diagnose", "whynot", "autopsy")
END = re.compile(r"\s(?:#|\||&&|;|>)")


def code_lines(text: str) -> list[str]:
    """Shell lines from fenced blocks (continuations joined) and inline code spans."""
    lines = []
    for block in re.findall(r"```[a-z]*\n(.*?)```", text, flags=re.S):
        lines += block.replace("\\\n", " ").splitlines()
    outside = re.sub(r"```.*?```", "", text, flags=re.S)
    return lines + re.findall(r"`([^`\n]+)`", outside)


def documented_commands():
    """(file, program, subcommand, option) for every option shown after a command."""
    for path in USER_DOCS:
        for line in code_lines(read(path)):
            line = END.split(line)[0]
            tui = TUI_START.search(line)
            engine = ENGINE_START.search(line)
            if tui and (not engine or tui.start() <= engine.start() or " tui" in tui.group(0)):
                words, program, sub = line[tui.end() :].split(), "tui", ""
            elif engine:
                words, program = line[engine.end() :].split(), "engine"
                sub = words[0] if words and words[0] in SUBCOMMANDS else ""
                if words[:1] == ["tui"]:
                    words, program = words[1:], "tui"
            else:
                continue
            for word in words:
                if re.fullmatch(r"--[a-z][a-z0-9-]*(=.*)?", word):
                    yield path.relative_to(ROOT), program, sub, word.split("=")[0]


def test_every_documented_option_exists():
    engine = engine_parsers()
    tui = tui_options()
    missing = sorted(
        {
            f"{path}: {'valuetrace-tui/vt' if program == 'tui' else 'helm-valuetrace'}"
            f"{' ' + sub if sub else ''} {option}"
            for path, program, sub, option in documented_commands()
            if option not in (tui if program == "tui" else engine[sub])
        }
    )
    assert not missing, "options the programs do not accept:\n" + "\n".join(missing)


def test_the_check_finds_commands_in_the_docs():
    """Guards the check itself: it must see the README's commands, or it proves nothing."""
    seen = {(program, option) for _, program, _, option in documented_commands()}
    assert ("engine", "--explain") in seen and ("tui", "--usage") in seen
    assert ("tui", "--helm-major-version") in seen or ("engine", "--helm-major-version") in seen


CURRENT_DOCS = [
    path
    for path in [
        ROOT / "README.md",
        ROOT / "CONTRIBUTING.md",
        ROOT / "tui" / "README.md",
        *sorted((ROOT / "docs").rglob("*.md")),
    ]
    if "pilot" not in path.relative_to(ROOT).parts  # kept as history
]


def test_no_document_describes_two_packages():
    # D6: one package holds both programs; tui/ alone cannot be installed any more.
    old = re.compile(
        r"\[tui\]|tui\[dev\]|subdirectory=tui|pipx inject|pip install[^`\n]* \S*\./tui\b"
    )
    found = [
        f"{path.relative_to(ROOT)}: {match.group(0)}"
        for path in CURRENT_DOCS
        for match in old.finditer(read(path))
    ]
    assert found == []


def test_readme_links_work_on_pypi():
    # PyPI shows this file on its own page, where a link such as docs/x.md goes nowhere.
    links = re.findall(r"\]\(([^)\s]+)\)|(?:src|href)=\"([^\"]+)\"", read(ROOT / "README.md"))
    targets = [a or b for a, b in links]
    assert targets
    assert [t for t in targets if not t.startswith(("https://", "#"))] == []


def test_plugin_requirements_are_the_package_dependencies():
    block = re.search(
        r"^dependencies = \[(.*?)^\]", read(ROOT / "pyproject.toml"), re.MULTILINE | re.DOTALL
    ).group(1)
    listed = [
        line
        for name in ("requirements.txt", "requirements-tui.txt")
        for line in read(ROOT / name).splitlines()
        if line and not line.startswith("#")
    ]
    assert sorted(listed) == sorted(re.findall(r'"([^"]+)"', block))
