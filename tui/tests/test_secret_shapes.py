"""Every common shape of a secret stays hidden in every output of both programs (N4)."""

from __future__ import annotations

import base64
import time

import helm_valuetrace.cli as engine_cli
import pytest
import yaml
from helm_valuetrace.analysis.secrets import looks_like_secret
from helpers import command, main_screen, make_options, press, run, screen_text, select, settle

from valuetrace_tui import cli

B64 = base64.b64encode(b'{"auths": {"r": {"auth": "bWU6enE3bWFkZXVw"}}}').decode()
S = "zq7madeup"  # every secret below starts with this and has its own number


def _tree(s: str, other: str) -> dict:
    """One value for each shape. ``other`` makes the overriding file differ."""
    n = iter(range(100, 200))

    def x() -> str:
        return f"{s}{other}{next(n)}"

    # Built from pieces, so that no scanner takes these for real tokens.
    return {
        "names": {
            "SESSION_KEY": x(),
            "MASTERKEY": x(),
            "masterKey": x(),
            "licenseKey": x(),
            "JWT": x(),
            "GITHUB_PAT": x(),
            "api-key": x(),
        },
        "env": [
            {"name": "JWT", "value": x()},
            {"name": "GITHUB_PAT", "value": x()},
            {"key": "DB_PASSWORD", "value": x()},
        ],
        "args": [
            f"--password={x()}",
            f"--token={x()}",
            "--password",
            x(),
            f"--redis-auth={x()}",
        ],
        "command": f"run --verbose --password {x()} now",
        "client": ["mysql", "-uroot", f"-p{x()}"],
        "job": {"command": ["mysqladmin"], "args": ["ping", f"-p{x()}"]},
        "jwt": {"key": x()},
        "texts": {
            "yaml": f"user: a\npassword: {x()}\nport: 1",
            "ini": f"[db]\npassword = {x()}\n",
            "words": f"connect with token={x()} please",
            "json": '{"password": "' + x() + '"}',
            "camel": f"dbPass={x()}",
            "header": f"Authorization: Bearer {x()}",
            "bearer": f"Bearer {x()}",
            "mysql": f"mysql -uroot -p{x()} -e 'select 1'",
            "curl": f"curl -u me:{x()} https://host",
            "docker": f"FROM a\nENV PASSWORD {x()}\n",
            "login": '{"auths": {"r": {"username": "me", "password": "' + x() + '"}}}',
            "harmless": "mkdir -p dir -p 8080:80, a Bearer token",
        },
        "urls": {
            "jdbc": f"jdbc:postgresql://db/x?user=a&password={x()}",
            "userinfo": f"https://{x()}@host/",
            "azure": f"Endpoint=a;AccountKey={x()};b=c",
            "slack": "https://hooks." + f"slack.com/services/T0/B0/{x()}",
        },
        "known": {
            "login": B64 if other == "a" else B64.rstrip("="),
            "a": "gh" + f"p_{x()}",
            "b": "github" + f"_pat_{x()}",
            "c": "gl" + f"pat-{x()}",
            "d": "xo" + f"xb-{x()}",
            "e": "AK" + f"IA{x().upper()}",
        },
    }


@pytest.fixture
def chart(tmp_path):
    root = tmp_path / "c"
    (root / "templates").mkdir(parents=True)
    (root / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    comment = f"\n# password: {S}commented\nplain: shown  # token={S}trailing\n"
    (root / "values.yaml").write_text(yaml.safe_dump(_tree(S, "a")) + comment)
    (tmp_path / "over.yaml").write_text(yaml.safe_dump(_tree(S, "b")) + comment)
    (root / "templates" / "a.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: c}\ndata:\n"
        "{{- range $k, $v := .Values.texts }}\n  {{ $k }}: {{ $v | quote }}\n{{- end }}\n"
        '  args: {{ join " " .Values.args | quote }}\n'
    )
    return root


SETS = ["--set", f"args[1]=--token={S}set", "--set", f"env[1].value={S}set2"]


def _hidden(shown: str) -> None:
    low = shown.lower()
    assert B64[:24].lower() not in low, "the login file is shown"
    at = low.find(S)
    assert at == -1, shown[max(0, at - 200) : at + 40]


@pytest.mark.parametrize(
    "extra",
    [
        [],
        ["-o", "json"],
        ["-o", "yaml"],
        ["--only-overridden"],
        ["explain", "args[1]"],
        ["explain", "args[3]"],
        ["explain", "texts.yaml"],
        ["explain", "env[2].value"],
        ["--strict-unknown"],
        ["--deny-source", "*over*", "--deny-cli-overrides"],
    ],
    ids=" ".join,
)
def test_engine_outputs(chart, capsys, extra):
    code = engine_cli.main([str(chart), "-f", str(chart.parent / "over.yaml"), *SETS, *extra])
    done = capsys.readouterr()
    assert code in (0, 2), done.err
    assert "redacted" in (done.out + done.err) or extra[:1] == ["--only-overridden"]
    _hidden(done.out + done.err)
    if extra == ["-o", "json"]:
        assert "mkdir -p dir -p 8080:80, a Bearer token" in done.out


@pytest.mark.parametrize("extra", [[], ["--verbose"], ["-o", "json"]], ids=" ".join)
def test_diff_output(chart, capsys, extra):
    side = ["--before-chart", str(chart), "--after-chart", str(chart)]
    engine_cli.main(["diff", *side, "--after-values", str(chart.parent / "over.yaml"), *extra])
    done = capsys.readouterr()
    assert "texts.yaml" in done.out, done.err
    _hidden(done.out + done.err)


@pytest.mark.parametrize(
    "extra", [["--report"], ["--where", "args"], ["--where", "texts"], ["--usage"]], ids=" ".join
)
def test_vt_outputs(chart, capsys, extra):
    files = ["-f", str(chart.parent / "over.yaml")]
    cli.main([str(chart), *files, *SETS, *extra, "--no-session"])
    done = capsys.readouterr()
    assert done.out, done.err
    _hidden(done.out + done.err)


def test_errors_do_not_show_values(chart, tmp_path, capsys):
    (chart / "values.schema.json").write_text(
        '{"properties": {"args": {"items": {"type": "integer"}}, "texts": {"type": "string"}}}'
    )
    broken = tmp_path / "broken.yaml"
    broken.write_text(f"password: {S}\n  x: [{S}\n")
    for argv in ([], ["-f", str(broken)], ["--set-json", f"a={{{S}"]):
        engine_cli.main([str(chart), *argv])
        cli.main([str(chart), *argv, "--report", "--no-session"])
        done = capsys.readouterr()
        _hidden(done.out + done.err)


@pytest.mark.parametrize("view", ["values", "problems", "sources", "compare"])
def test_every_view_of_the_app(chart, view):
    async def scenario():
        options = make_options(files=(str(chart.parent / "over.yaml"),), chart=chart)
        async with main_screen(options, size=(170, 110)) as (app, pilot):
            await command(app, pilot, view)
            await settle(pilot, 1.0)
            assert "shown" in screen_text(app) or view != "sources"
            _hidden(screen_text(app))
            for _ in range(45 if view in ("values", "compare") else 6):
                await press(pilot, "down", wait=0.02)
                _hidden(screen_text(app))
            for key in ("enter", "end", "escape"):
                await press(pilot, key)
                _hidden(screen_text(app))

    run(scenario)


def test_the_tree_and_the_search(chart):
    async def scenario():
        options = make_options(files=(str(chart.parent / "over.yaml"),), chart=chart)
        async with main_screen(options, size=(170, 110)) as (app, pilot):
            for name in ("args[1]", "args[3]", "texts.yaml", "env[2].value", "names.JWT"):
                await select(app, pilot, name)
                assert "redacted" in screen_text(app)
                _hidden(screen_text(app))
            await press(pilot, "t")
            for _ in range(45):
                await press(pilot, "right", "down", wait=0.02)
            _hidden(screen_text(app))
            await press(pilot, "/")
            await press(pilot, *S)  # a search by value must not find a secret
            text = screen_text(app).lower()
            assert text.count(S) == 1, text  # only what was typed

    run(scenario)


def test_the_file_view_masks_every_shape(chart):
    from valuetrace_tui.core.analysis import build_patterns, run_analysis
    from valuetrace_tui.core.config import AnalysisRequest, RedactionPolicy
    from valuetrace_tui.core.source import load_source

    over = chart.parent / "over.yaml"
    a = run_analysis(AnalysisRequest(chart, (over,)), RedactionPolicy())
    assert build_patterns(RedactionPolicy())
    for file in (chart / "values.yaml", over):
        view = load_source(file, a.is_sensitive)
        assert view.error is None
        assert "plain: shown" in view.text
        _hidden(view.text)
    flow = chart.parent / "flow.yaml"
    flow.write_text(f"args: [run, --password, {S}1, --token={S}2, end]\n# --token {S}3\nb: 1\n")
    text = load_source(flow, lambda _p: False).text
    _hidden(text)
    assert "end]" in text and "b: 1" in text


@pytest.mark.parametrize(
    "seed",
    [
        "https://",
        "://:",
        "password ",
        "--password ",
        'token\\"',
        "-----BEGIN A ",
        "key",
        "authorization: ",
        "?sig",
        "xox",
        "{{",
        "a.ey",
        "password: {{",
        "access_key  ",
        "@",
        "-",
    ],
)
def test_a_hostile_megabyte_is_read_in_linear_time(seed):
    text = seed * (1_000_000 // len(seed))
    start = time.process_time()
    looks_like_secret(text)
    assert time.process_time() - start < 1
