"""Command line entry point: ``valuetrace-tui`` / ``python -m valuetrace_tui``."""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import signal
import sys
from pathlib import Path

from . import __version__
from .core import engine_api
from .core.config import RedactionPolicy, SetOption, normalize_path
from .core.discover import has_chart

# Helm's own rules for these names, so a value can never start with "-" and be read by
# Helm as another flag.
_RELEASE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,51}[a-z0-9])?")
_NAMESPACE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_KUBE_VERSION = re.compile(r"v?[0-9]+\.[0-9]+\.[0-9]+")
_API = re.compile(r"[A-Za-z0-9.][A-Za-z0-9./-]{0,199}")


def _checked(pattern: re.Pattern[str], expected: str):
    def check(text: str) -> str:
        if not pattern.fullmatch(text):
            raise argparse.ArgumentTypeError(f"{text!r} is not valid ({expected})")
        return text

    return check


def build_parser() -> argparse.ArgumentParser:
    p = engine_api.SafeArgumentParser(
        prog="valuetrace-tui",
        description=(
            "Interactive terminal UI for Helm ValueTrace. Read-only; never contacts a cluster."
        ),
        epilog=(
            "vt history KEY [chart] -f FILE: which commit changed a value (vt history --help). "
            "vt demo [any option]: the same program on a built-in example."
        ),
    )
    p.add_argument(
        "chart",
        nargs="?",
        type=Path,
        help="chart directory (default: the chart you are standing in, else choose interactively)",
    )
    p.add_argument(
        "-f",
        "--values",
        action=engine_api.ValuesFiles,
        default=[],
        metavar="FILE",
        help="values file; repeat for several, in order, or separate them with commas. "
        "- reads standard input (with --report, --usage or --where)",
    )
    set_kinds = {
        "set": "override one value",
        "set-string": "override one value, always as text",
        "set-file": "override one value with the content of a file",
        "set-json": "override one value with JSON",
        "set-literal": "override one value exactly as typed, commas included",
    }
    for kind, explanation in set_kinds.items():
        p.add_argument(
            f"--{kind}",
            action=engine_api.SetFile if kind == "set-file" else "append",
            default=[],
            dest=kind.replace("-", "_"),
            metavar="KEY=VALUE",
            help=explanation,
        )
    p.add_argument(
        "--reference-values",
        action=engine_api.ValuesFile,
        metavar="FILE",
        help="report keys that are missing from this values file",
    )
    p.add_argument(
        "--deny-source",
        action="append",
        default=[],
        metavar="PATTERN",
        help="report values that come from a matching source; repeatable",
    )
    p.add_argument(
        "--deny-cli-overrides", action="store_true", help="report values set with --set options"
    )
    p.add_argument(
        "--redact-pattern",
        action="append",
        default=[],
        metavar="PATTERN",
        help="also hide keys that match this pattern; repeatable",
    )
    p.add_argument(
        "--redact-path",
        action="append",
        default=[],
        metavar="PATH",
        help="also hide this exact key; repeatable",
    )
    p.add_argument(
        "--no-redact", action="store_true", help="show sensitive values (a warning stays visible)"
    )
    p.add_argument(
        "--helm-major-version",
        "--helm-major",
        dest="helm_major",
        type=int,
        choices=(3, 4),
        help="follow the rules of Helm 3 or 4 (same option as helm-valuetrace); "
        "default: the version of HELM_BIN, else of helm on PATH",
    )
    render = p.add_argument_group(
        "what Helm is told when values are rendered (--usage, --where, the Unused view)"
    )
    render.add_argument(
        "--release-name",
        type=_checked(_RELEASE, "lowercase letters, digits and '-', at most 53"),
        metavar="NAME",
        help="release name (default: vt-probe)",
    )
    render.add_argument(
        "-n",
        "--namespace",
        type=_checked(_NAMESPACE, "lowercase letters, digits and '-', at most 63"),
        metavar="NAME",
        help="namespace (default: Helm's, HELM_NAMESPACE or default)",
    )
    render.add_argument(
        "--kube-version",
        type=_checked(_KUBE_VERSION, "like 1.30.0"),
        metavar="VERSION",
        help="Kubernetes version the chart sees (default: Helm's)",
    )
    render.add_argument(
        "--api-versions",
        action="append",
        default=[],
        type=_checked(_API, "like monitoring.coreos.com/v1"),
        metavar="API",
        help="extra Kubernetes API the chart sees (.Capabilities.APIVersions); repeatable",
    )
    p.add_argument("--analyze", action="store_true", help="analyze immediately when CHART is given")
    p.add_argument(
        "--report",
        action="store_true",
        help="print a plain-text report (values, who set them, problems) and exit; no terminal UI",
    )
    p.add_argument(
        "--fail-on",
        choices=("error", "warning"),
        help="with --report: exit with status 2 if a problem of this level (or worse) is found",
    )
    p.add_argument(
        "--usage",
        action="store_true",
        help="print where every value ends up in the rendered manifests, and which are unused",
    )
    p.add_argument(
        "--where",
        metavar="KEY",
        help="print the full chain for one value: who set it, and where it ends up",
    )
    p.add_argument(
        "--fail-on-unused",
        action="store_true",
        help="with --usage: exit with status 2 if a value is never used by the chart",
    )
    p.add_argument("--no-session", action="store_true", help="do not read or write session memory")
    p.add_argument(
        "--clear-session", action="store_true", help="delete saved session memory and exit"
    )
    p.add_argument("--check", action="store_true", help="verify engine compatibility and exit")
    p.add_argument("-V", "--version", action="version", version=f"valuetrace-tui {__version__}")
    return p


def _find_chart_here() -> Path | None:
    """Preselect the chart we are standing in (like k9s uses your current context)."""
    here = Path.cwd()
    for folder in (here, *here.parents[:3]):
        if has_chart(folder):
            return folder
    return None


def _report(options, fail_on: str | None) -> int:
    """Non-interactive report: same engine, same redaction, plain text."""
    from .core import engine_api as eng
    from .core import plain
    from .core.analysis import AnalysisError, run_analysis
    from .core.config import AnalysisRequest
    from .core.diagnostics import build_diagnostics
    from .core.engine_api import path_text
    from .ui.text import clip

    if options.chart is None:
        print(
            "--report needs a chart: run it inside a chart folder or pass CHART.", file=sys.stderr
        )
        return 1
    request = AnalysisRequest(
        options.chart,
        options.files,
        options.sets,
        options.reference_values,
        options.deny_source,
        options.deny_cli_overrides,
    )
    try:
        a = run_analysis(request, options.redaction, options.helm)
    except AnalysisError as exc:
        print(f"Cannot analyze: {exc}", file=sys.stderr)
        return 1
    rows = plain.rows(a)
    print(f"Chart: {a.chart.name} {a.chart.version}    Helm: {options.helm.version or 'unknown'}")
    print(
        "Order (lowest to highest; later wins): " + " -> ".join(layer.display for layer in a.layers)
    )
    print()
    # Only the value may be shortened: a cut name or line number would be no answer at all.
    table = [("NAME", "VALUE", "FROM", "STATE")]
    table += [(r.name, clip(r.value, 30), r.source, r.state) for r in rows]
    widths = [max(len(line[i]) for line in table) for i in range(4)]
    for flag, line in zip([" ", *(r.flag or " " for r in rows)], table, strict=True):
        print(
            f"{flag} " + "  ".join(c.ljust(w) for c, w in zip(line, widths, strict=True)).rstrip()
        )
    removed = eng.removed_by_null(a.result)
    if removed:
        print("\nRemoved by null (Helm deletes a key set to null; it is not in the result):")
        width = max(len(path_text(path)) for path, _ in removed)
        for path, assignment in removed:
            print(f"  {path_text(path).ljust(width)}  {a.short_location(assignment.location)}")
    found = [d for d in build_diagnostics(a) if d.severity in ("error", "warning")]
    print()
    removed_text = f", {len(removed)} removed by null" if removed else ""
    print(f"{len(rows)} values{removed_text}, {len(found)} problem(s)")
    for d in found:
        print(f"  [{d.severity}] {d.title}")
        print(f"      {d.detail}")
        if d.category == "yaml trap":
            print(f"      {d.why}")
    levels = {"error": ("error",), "warning": ("error", "warning")}
    if fail_on and any(d.severity in levels[fail_on] for d in found):
        return 2
    return 0


def _usage_analysis(options):
    from .core.analysis import AnalysisError, run_analysis
    from .core.config import AnalysisRequest

    if options.chart is None:
        print("This needs a chart: run it inside a chart folder or pass CHART.", file=sys.stderr)
        return None
    request = AnalysisRequest(
        options.chart,
        options.files,
        options.sets,
        options.reference_values,
        options.deny_source,
        options.deny_cli_overrides,
    )
    try:
        return run_analysis(request, options.redaction, options.helm)
    except AnalysisError as exc:
        print(f"Cannot analyze: {exc}", file=sys.stderr)
        return None


def _usage(options, fail_unused: bool) -> int:
    from .core import usage as use
    from .core.engine_api import path_text

    a = _usage_analysis(options)
    if a is None:
        return 1
    rep = use.build_usage(a)
    if not rep.ok:
        print(f"Cannot map values: {rep.reason}", file=sys.stderr)
        return 1
    print(f"Chart: {a.chart.name} {a.chart.version}    Helm: {options.helm.version or 'unknown'}")
    print("Where each value ends up (found by rendering the chart with marked probe values).\n")
    order = {use.USED: 0, use.CONDITIONAL: 1, use.UNUSED: 2, use.UNSURE: 3, use.NOT_PROBED: 4}
    items = sorted(rep.verdict.items(), key=lambda kv: (order[kv[1]], path_text(kv[0])))
    for path, verdict in items:
        uses = rep.uses.get(path, [])
        name = path_text(path)
        if verdict == use.USED:
            first = uses[0] if uses else None
            extra = f"  (+{len(uses) - 1} more)" if len(uses) > 1 else ""
            where = f"{first.resource}  {first.field}{extra}" if first else ""
            print(f"  used         {name:<34} {where}")
        elif verdict == use.CONDITIONAL:
            first = uses[0]
            print(f"  conditional  {name:<34} {first.resource}  {first.field}  [{rep.when[path]}]")
        elif verdict == use.UNUSED:
            print(f"  NOT SEEN     {name:<34} no rendered field changed with this value")
        elif verdict == use.UNSURE:
            reason = rep.why.get(path, "not seen, but some switch tests could not run")
            print(f"  not sure     {name:<34} {reason}")
        elif verdict == use.NOT_PROBED:
            print(f"  not tested   {name:<34} {rep.why.get(path, 'not tested')}")
    skipped = rep.count(use.NOT_PROBED)
    unused = rep.count(use.UNUSED)
    unsure = rep.count(use.UNSURE)
    print(
        f"\n{len(rep.verdict)} values: {rep.count(use.USED)} used, "
        f"{rep.count(use.CONDITIONAL)} only under a condition, {unused} not seen, "
        f"{unsure} not sure, {skipped} not tested ({rep.renders} renders)."
    )
    for note in rep.notes:
        print(f"Note: {note}")
    if unused:
        print(
            "NOT SEEN means the marker never reached the output. The chart may ignore the value, "
            "or use it in a way that hides it (a hash, tpl). Check before deleting."
        )
    return 2 if (fail_unused and unused) else 0


def _where(options, key: str) -> int:
    from .core import plain
    from .core import usage as use
    from .core.engine_api import path_text

    a = _usage_analysis(options)
    if a is None:
        return 1
    needle = key.strip().lower()
    matches = [p for p in a.leaf_paths if path_text(p).lower() == needle] or [
        p for p in a.leaf_paths if needle in path_text(p).lower()
    ]
    if not matches:
        if _print_removed(a, needle):
            return 0
        print(f"No value named {key!r}. Try --report to list the names.", file=sys.stderr)
        return 1
    rep = use.build_usage(a)
    for path in matches[:10]:
        print(f"{path_text(path)} = {a.preview(path, 80)}")
        print(f"  set by : {a.short_location(a.final_location(path))}  [{plain.state_of(a, path)}]")
        if not rep.ok:
            print(f"  used in: unknown ({rep.reason})")
            continue
        path = rep.origin(path)
        uses = rep.uses.get(path, [])
        verdict = rep.of(path)
        if path not in rep.verdict:  # a list: its items were probed one by one
            inner = [p for p in rep.verdict if p[: len(path)] == path and len(p) > len(path)]
            uses = [u for p in sorted(inner, key=path_text) for u in rep.uses.get(p, [])]
            verdict = use.USED if uses else rep.of(inner[0]) if inner else verdict
        if not uses:
            msg = (
                "not seen in the rendered output (see --usage for what that means)"
                if verdict == use.UNUSED
                else f"not sure: {rep.why.get(path, 'some switch tests could not run')}"
                if verdict == use.UNSURE
                else f"not tested: {rep.why.get(path, 'not reached by the probe')}"
            )
            print(f"  used in: {msg}")
        for u in uses[:12]:
            tag = "" if u.how == use.HOW_EXACT else f"  ({u.how})"
            cond = f"  [{rep.when[path]}]" if path in rep.when else ""
            print(f"  used in: {u.resource}  {u.field}{tag}{cond}")
    if len(matches) > 10:
        print(f"... and {len(matches) - 10} more matches; give a longer name to narrow it.")
    return 0


def _print_removed(a, needle: str) -> bool:
    """C8: a key a null removed is not "no value": say where it was set and what removed it,
    as --explain does."""
    from .core.engine_api import path_text, removed_by_null

    removed = removed_by_null(a.result)
    found = False
    for path, assignments in sorted(a.result.history.items(), key=lambda i: path_text(i[0])):
        if path_text(path).lower() != needle:
            continue
        remover = next(
            ((r, why) for r, why in removed if path[: len(r)] == r),
            None,
        )
        if remover is None:
            continue
        found = True
        top, null = remover
        print(f"{path_text(path)} = <removed>")
        for given in assignments:
            if given is not null and given.value is not None:
                print(f"  set by : {a.short_location(given.location)}")
        for inner, given_inner in sorted(a.result.history.items(), key=lambda i: path_text(i[0])):
            if inner[: len(path)] == path and len(inner) > len(path):
                for given in given_inner:
                    if given.value is not None:
                        where = a.short_location(given.location)
                        print(f"  set by : {where}  ({path_text(inner)})")
        what = "it" if top == path else path_text(top)
        print(
            f"  removed: {a.short_location(null.location)} sets {what} to null; Helm deletes "
            "the key, so the chart never sees it (see --report, REMOVED BY NULL)"
        )
    return found


def _option_conflict(args) -> str | None:
    """Options that would be ignored without a word: refuse them instead."""
    chosen = [
        name
        for name, on in (
            ("--report", args.report),
            ("--usage", args.usage),
            ("--where", args.where),
        )
        if on
    ]
    if len(chosen) > 1:
        return f"{' and '.join(chosen)} cannot be used together; choose one."
    if args.fail_on and not args.report:
        return "--fail-on needs --report (it sets the problem level that fails the report)."
    if args.fail_on_unused and not args.usage:
        return "--fail-on-unused needs --usage (it fails when --usage finds a NOT SEEN value)."
    return None


def main(argv: list[str] | None = None) -> int:
    from helm_valuetrace.console import run_main

    return run_main(_main, argv)


def _main(argv: list[str] | None = None) -> int:
    status = engine_api.check_engine()
    words = list(sys.argv[1:] if argv is None else argv)
    if status.ok and words[:1] == ["history"]:  # a chart folder with this name: ./history
        return engine_api.run_history_command(words[1:])
    if status.ok and words[:1] == ["demo"]:
        return _demo(words[1:])
    try:
        args = build_parser().parse_args(argv)
    except Exception as exc:
        if engine_api.ENGINE_IMPORT_ERROR is None and isinstance(exc, engine_api.ValueTraceError):
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        raise

    if args.clear_session:
        from .core.session import SessionStore, default_session_path

        path = default_session_path()
        print(f"Removed {path}" if SessionStore.clear(path) else f"No session file at {path}")
        return 0
    if args.check:
        print(f"valuetrace-tui {__version__}; engine: {status.message}")
        return 0 if status.ok else 1
    if not status.ok:
        print(status.message, file=sys.stderr)
        return 1
    problem = _option_conflict(args)
    if problem:
        print(f"Error: {problem}", file=sys.stderr)
        return 1
    sets: list[SetOption] = []
    for kind in ("set", "set-string", "set-file", "set-json", "set-literal"):
        sets.extend(SetOption(kind, raw) for raw in getattr(args, kind.replace("-", "_")))
    chart_arg = args.chart or _find_chart_here()
    from .core.usage import RenderContext, set_render_context

    set_render_context(
        RenderContext(
            release_name=args.release_name or "vt-probe",
            namespace=args.namespace,
            kube_version=args.kube_version,
            api_versions=tuple(args.api_versions),
        )
    )
    with contextlib.ExitStack() as stack:
        # Reset on return, so one call (a test, a library user) never leaks into the next.
        stack.callback(set_render_context, RenderContext())
        if chart_arg is not None and engine_api.is_chart_archive(Path(chart_arg)):
            # B13: unpack with the engine's bounded loader; the folder lives until we return.
            try:
                chart_arg = stack.enter_context(
                    engine_api.TgzChartLoader(Path(chart_arg).resolve())
                )
            except (engine_api.ValueTraceError, engine_api.ChartError, OSError) as exc:
                print(
                    engine_api.terminal_safe(f"Cannot open the chart archive: {exc}"),
                    file=sys.stderr,
                )
                return 1
            args.no_session = True  # the unpacked path changes every run
        return _launch(args, chart_arg, sets)


def _demo(rest: list[str]) -> int:
    """``vt demo``: the app, or any other vt command, in the built-in demo's folder."""
    from .core import demo

    folder = demo.folder()
    if folder is None:
        print("The built-in demo is missing from this installation.", file=sys.stderr)
        return 1
    here = Path.cwd()
    os.chdir(folder)
    try:
        return _main(demo.words(rest))
    finally:
        os.chdir(here)


def _launch(args: argparse.Namespace, chart_arg: Path | None, sets: list[SetOption]) -> int:
    from .core.helm import detect_helm
    from .core.session import SessionStore, default_session_path
    from .ui.app import LaunchOptions, ValueTraceApp

    options = LaunchOptions(
        chart=normalize_path(chart_arg) if chart_arg else None,
        files=tuple(normalize_path(f) for f in args.values),
        sets=tuple(sets),
        reference_values=normalize_path(args.reference_values) if args.reference_values else None,
        deny_source=tuple(args.deny_source),
        deny_cli_overrides=args.deny_cli_overrides,
        redaction=RedactionPolicy(
            enabled=not args.no_redact,
            extra_patterns=tuple(args.redact_pattern),
            extra_paths=tuple(args.redact_path),
        ),
        helm=detect_helm(args.helm_major),
        autorun=args.analyze or bool(args.chart and args.values),
    )
    if args.no_redact and (args.report or args.usage or args.where):
        # --help promises a visible warning; stdout stays unchanged for scripts.
        print(
            "WARNING: redaction is OFF (--no-redact): sensitive values are shown.", file=sys.stderr
        )
    if args.report:
        return _report(options, args.fail_on)
    if args.usage:
        return _usage(options, args.fail_on_unused)
    if args.where:
        return _where(options, args.where)
    if engine_api.stdin_was_read(args):
        print(
            "Standard input (-) works with --report, --usage or --where; "
            "the interactive app needs the terminal on standard input.",
            file=sys.stderr,
        )
        return 1
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(
            "valuetrace-tui needs an interactive terminal (stdin and stdout must be a TTY).",
            file=sys.stderr,
        )
        return 1

    session = SessionStore(default_session_path(), enabled=not args.no_session)
    app = ValueTraceApp(options, session)
    try:
        app.run()
    except KeyboardInterrupt:
        # Python 3.11+ asyncio turns SIGINT into cancellation of the app's
        # main task and Textual quits normally (exit 0). On 3.10 the interrupt
        # escapes the event loop after asyncio.run() cancelled the app's tasks
        # (so the terminal is already restored); end the same way, quietly.
        return 0
    finally:
        # However the app ended, Python waits for the unused check's thread at
        # exit: end its helm now, so that quitting never waits for a render.
        from .core.background import stop_all

        stop_all()
    if app.ended_by is not None and app.ended_by != signal.SIGINT:
        return 128 + app.ended_by
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
