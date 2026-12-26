"""``helm-valuetrace history`` and ``vt history``."""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import replace
from pathlib import Path

from helm_valuetrace import __version__
from helm_valuetrace.analysis.secrets import DEFAULT_SENSITIVE_PATTERNS
from helm_valuetrace.cli import (
    _detect_helm_major_version,
    _is_archive_path,
    add_value_source_arguments,
)
from helm_valuetrace.cli_errors import SafeArgumentParser, did_you_mean
from helm_valuetrace.exceptions import ValueTraceError
from helm_valuetrace.models import path_text
from helm_valuetrace.parsers.set_parser import _parse_key_path, parse_all_set_arguments

from .replay import History, read_history
from .report import render
from .states import HistoryRequest


def _program() -> str:
    """How this command was typed: ``vt history``, or as the Helm plugin."""
    name = Path(sys.argv[0]).name
    own = name if name in ("vt", "valuetrace-tui", "helm-valuetrace") else "helm valuetrace"
    return f"{own} history"


def build_parser(prog: str = "helm valuetrace history") -> argparse.ArgumentParser:
    parser = SafeArgumentParser(
        prog=prog,
        usage=f"{prog} [KEY] [CHART] [-f FILE]... [options]",
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Show which Git commits changed a final value, who made them and why it changed.\n\n"
            "The values are resolved again at every commit that touches the chart's values or\n"
            "the -f files. So it also finds what git blame cannot: a commit that deleted a line,\n"
            "after which another file's value took over. Reads local commits only; it never\n"
            "changes the repository and never uses the network."
        ),
        epilog=(
            "EXAMPLES\n"
            f"  {prog} replicas -f prod.yaml          one value of the chart you are in\n"
            f"  {prog} image ./chart -f prod.yaml     a whole section of another chart\n"
            f"  {prog} -f prod.yaml                   every value\n\n"
            "Give the -f files you deploy with, in the same order. --set options count as the\n"
            "same at every commit, because Git does not know them.\n\n"
            "EXIT CODES\n"
            "  0 success, 1 wrong usage or no Git history, 3 chart or dependency problem,\n"
            "  4 internal error"
        ),
    )
    parser.add_argument(
        "words",
        nargs="*",
        metavar="KEY / CHART",
        help="The value or section to follow (default: every value), and the chart folder "
        "(default: the current folder), in any order",
    )
    add_value_source_arguments(parser, reference=False)
    parser.add_argument(
        "--limit",
        type=int,
        metavar="N",
        help="Stop after the N newest commits that changed something",
    )
    parser.add_argument(
        "--helm-major-version",
        choices=("3", "4"),
        metavar="MAJOR",
        help="Follow the rules of Helm 3 or 4 without running Helm. "
        "Default: the version of HELM_BIN, else of helm on PATH, else 3",
    )
    parser.add_argument(
        "-o",
        "--output",
        choices=("table", "json", "yaml"),
        default="table",
        metavar="FORMAT",
        help="Output format: table, json or yaml (default: table)",
    )
    parser.add_argument("--wide", action="store_true", help="Table: never shorten a long value")
    parser.add_argument(
        "--redact-path",
        action="append",
        default=[],
        metavar="PATH",
        help="Also hide this exact key; repeatable",
    )
    parser.add_argument(
        "--redact-pattern",
        action="append",
        default=[],
        metavar="PATTERN",
        help="Also hide keys that match this pattern; repeatable",
    )
    parser.add_argument(
        "--no-redact", action="store_true", help="Show sensitive values, also old ones"
    )
    parser.add_argument(
        "-V", "--version", action="version", version=f"Helm ValueTrace {__version__}"
    )
    return parser


def _key_and_chart(words: list[str]) -> tuple[str | None, Path]:
    """Which word is the chart: a folder with Chart.yaml, or anything written as a path."""
    charts = [w for w in words if (Path(w) / "Chart.yaml").is_file() or _is_archive_path(Path(w))]
    paths = [w for w in words if w not in charts and (w in (".", "..") or w.endswith("/"))]
    paths += [w for w in words if w not in charts + paths and w.startswith(("/", "./", "../"))]
    keys = [w for w in words if w not in charts and w not in paths]
    if len(words) > 2 or len(keys) > 1 or len(charts) + len(paths) > 1:
        raise ValueTraceError(
            "history takes one KEY and one CHART (a folder that contains Chart.yaml), "
            "for example: history image.tag ./chart -f prod.yaml"
        )
    return (keys[0] if keys else None), Path((charts or paths or ["."])[0])


def _check_chart(chart: Path) -> None:
    if _is_archive_path(chart):
        raise ValueTraceError("history needs a chart folder in a Git repository, not an archive")
    if not (chart / "Chart.yaml").is_file():
        here = "This folder" if chart == Path() else str(chart)
        raise ValueTraceError(
            f"{here} is not a chart: it has no Chart.yaml. Give the chart's folder: "
            "history KEY CHART"
        )


def _by_shown_name(request: HistoryRequest, name: str) -> History:
    """A deleted value whose name has a dot, or an error that suggests a close name."""
    history = _read(replace(request, key=(), name="", limit=None))
    paths = [*history.current, *(v.path for c in history.changes for v in c.values)]
    names = {path[:i]: path_text(path[:i]) for path in paths for i in range(1, len(path) + 1)}
    same = [path for path, shown in names.items() if shown == name]
    if len(same) != 1:
        hint = did_you_mean(name, sorted(set(names.values())))
        raise ValueTraceError(f"No commit has a value named {name!r}.{hint}")
    return _read(replace(request, key=same[0]))


class _Progress:
    """Says on a terminal that a long search is still running; asked at every commit."""

    def __init__(self) -> None:
        self.started = time.monotonic()
        self.commits = 0
        self.shown = 0.0

    def __call__(self) -> bool:
        self.commits += 1
        now = time.monotonic()
        if now - max(self.shown, self.started + 1) > 0.5 and sys.stderr.isatty():
            self.shown = now
            print(f"\rReading the Git history: {self.commits} commits", end="", file=sys.stderr)
            sys.stderr.flush()
        return False  # never stop because of this

    def clear(self) -> None:
        if self.shown:
            print("\r\x1b[K", end="", file=sys.stderr)


def _read(request: HistoryRequest) -> History:
    progress = _Progress()
    try:
        return read_history(request, progress)
    finally:
        progress.clear()


def run(args: argparse.Namespace) -> int:
    key, chart = _key_and_chart(args.words)
    _check_chart(chart)
    for path in args.values:
        if path.is_dir():
            raise ValueTraceError(f"{path} is a folder; -f needs a values file")
        if not path.is_file():
            raise ValueTraceError(f"Values file not found: {path}. Check the path after -f")
    major = _detect_helm_major_version(args.helm_major_version)
    entries = parse_all_set_arguments(
        set_args=args.set_values,
        set_string_args=args.set_string_values,
        set_file_args=args.set_file_values,
        set_json_args=args.set_json_values,
        set_literal_args=args.set_literal_values,
        helm_major_version=major,
    )
    patterns = [*DEFAULT_SENSITIVE_PATTERNS, *args.redact_pattern]
    for path in args.redact_path:
        _parse_key_path(path, argument_name="--redact-path")
        patterns.append("path:" + path)
    request = HistoryRequest(
        chart=chart,
        values_files=tuple(args.values),
        set_entries=tuple(entries),
        helm_major_version=major,
        patterns=None if args.no_redact else tuple(patterns),
        limit=args.limit,
    )
    if key is not None:
        request = replace(request, key=_parse_key_path(key, argument_name="KEY"), name=key)
    history = _read(request)
    if key is not None and not history.changes and not history.current:
        history = _by_shown_name(request, key)
    if args.no_redact:
        print("WARNING: redaction is OFF (--no-redact): secrets are shown.", file=sys.stderr)
    print(render(request, history, args.output, args.wide))
    return 0


def main(argv: list[str]) -> int:
    parser = build_parser(_program())
    args, unknown = parser.parse_known_intermixed_args(argv)
    if unknown:
        parser.error("unrecognized arguments: " + " ".join(unknown))
    return run(args)
