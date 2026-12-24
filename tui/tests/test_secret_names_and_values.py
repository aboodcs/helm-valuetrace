"""Secrets found by name, by an env entry's name and by value (A1, A2, B10), in every
place the terminal app shows values: the views, the file text, the report, --where,
--usage, search and Compare. Every made-up secret contains ``CANARY``."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers import main_screen, make_options, press, run, screen_text, select, settle
from test_redaction import display_surface

from valuetrace_tui import cli
from valuetrace_tui.core.analysis import REDACTED_TEXT, run_analysis
from valuetrace_tui.core.config import AnalysisRequest, RedactionPolicy
from valuetrace_tui.core.source import load_source

PEM = "-----BEGIN " + "RSA PRIVATE KEY-----\n  CANARY-PEM\n  -----END " + "RSA PRIVATE KEY-----"

# In pieces, so that secret scanners do not report these made-up values as real ones.
C = "CANARY"
AT = "@"

VALUES = f"""\
db:
  passphrase: {C}-PHRASE
  pwd: {C}-PWD
  dbPass: {C}-PASS
  dsn: {C}-DSN
  connectionString: "Server=db;User Id=app;Password={C}-CS"
  url: postgres://admin:{C}-URL{AT}db/app
  existingSecret: shown-existing-secret
tls:
  key: {C}-TLSKEY
  crt: shown-public-cert
pem: |
  {PEM}
mirrors:
  - redis://:{C}-LISTURL{AT}cache:6379
  - shown-mirror
passive: shown-passive
cache:
  key: shown-cache-key
auth:
  enabled: true
env:
  - name: DB_PASSWORD
    value: {C}-ENV
  - name: LOG_LEVEL
    value: shown-log-level
"""

OVERRIDE = f"""\
env:
  - name: DB_PASSWORD
    value: {C}-ENV-OVERRIDE
  - name: LOG_LEVEL
    value: shown-log-level
db:
  url: "mysql://root:{C}-URL2{AT}db/app"
  dsn: {C}-DSN2
"""

TEMPLATE = """\
apiVersion: v1
kind: ConfigMap
metadata:
  name: {{ .Release.Name }}-cfg
data:
  url: {{ .Values.db.url | quote }}
  level: {{ (index .Values.env 1).value | quote }}
"""

SHOWN = [
    "shown-existing-secret",
    "shown-public-cert",
    "shown-mirror",
    "shown-passive",
    "shown-cache-key",
    "shown-log-level",
]


@pytest.fixture
def chart(tmp_path: Path) -> Path:
    root = tmp_path / "chart"
    (root / "templates").mkdir(parents=True)
    (root / "Chart.yaml").write_text("apiVersion: v2\nname: secrets\nversion: 1.0.0\n")
    (root / "values.yaml").write_text(VALUES)
    (root / "templates" / "cm.yaml").write_text(TEMPLATE)
    (tmp_path / "override.yaml").write_text(OVERRIDE)
    return root


def assert_no_canary(text: str) -> None:
    at = text.find("CANARY")
    assert at == -1, text[max(0, at - 200) : at + 60]


def request(chart: Path, sets=()) -> AnalysisRequest:
    from valuetrace_tui.core.config import SetOption

    return AnalysisRequest(
        chart, (chart.parent / "override.yaml",), tuple(SetOption(k, v) for k, v in sets)
    )


def test_no_secret_in_any_display_api(chart, analyze):
    a = analyze(request(chart, [("set", "env[0].value=CANARY-SET")]))
    other = analyze(AnalysisRequest(chart, (), ()))
    surface = display_surface(a, other)
    assert_no_canary(surface)
    for shown in SHOWN:
        assert shown in surface, shown
    assert REDACTED_TEXT in surface


def test_the_scan_can_fail(chart, analyze):
    a = analyze(request(chart), RedactionPolicy(enabled=False))
    assert "CANARY-ENV-OVERRIDE" in display_surface(a)


def test_file_text_hides_values_found_by_value_and_env_name(chart, analyze):
    # From the text alone, without any name rule from the analysis:
    text = load_source(chart / "values.yaml", lambda _p: False).text
    for secret in ("CANARY-URL", "CANARY-LISTURL", "CANARY-ENV", "CANARY-CS", "CANARY-PEM"):
        assert secret not in text, secret
    assert "shown-mirror" in text and "shown-log-level" in text and "name: DB_PASSWORD" in text
    # And with the analysis's rules, as the Sources view uses it:
    a = analyze(request(chart))
    for file in (chart / "values.yaml", chart.parent / "override.yaml"):
        text = load_source(file, a.is_sensitive).text
        assert_no_canary(text)
    assert "CANARY-ENV" in load_source(chart / "values.yaml", None).text  # masking off


def test_booleans_are_shown(chart, analyze):
    a = analyze(request(chart))
    assert not a.is_sensitive(("auth", "enabled"))
    assert a.preview(("auth", "enabled")) == "true"


@pytest.mark.parametrize(
    "extra",
    [
        ["--report"],
        ["--where", "env[0].value"],
        ["--where", "db.url"],
        ["--where", "env"],
        ["--usage"],
    ],
)
def test_printed_commands_hide_every_secret(chart, capsys, extra):
    cli.main([str(chart), "-f", str(chart.parent / "override.yaml"), *extra])
    captured = capsys.readouterr()
    assert_no_canary(captured.out + captured.err)


def test_screens_hide_every_secret(chart):
    async def scenario():
        opts = make_options(files=(str(chart.parent / "override.yaml"),), chart=chart)
        async with main_screen(opts) as (app, pilot):
            seen = []
            for name in ("env", "env[0].value", "db.url", "db.dsn", "tls.key", "pem", "mirrors"):
                await select(app, pilot, name)
                seen.append(screen_text(app))
            for key in ("2", "3", "4"):
                await press(pilot, key)
                await settle(pilot)
                seen.append(screen_text(app))
            text = "\n".join(seen)
            assert_no_canary(text)
            assert REDACTED_TEXT in text

    run(scenario)


def test_plain_settings_about_secrets_are_shown_and_secrets_are_not(tmp_path, capsys):
    # N6: the engine and vt give the same answer, also in the file view.
    from valuetrace_tui.core.source import load_source

    (tmp_path / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    values = tmp_path / "values.yaml"
    values.write_text(
        "authentication:\n  type: ldapx\n  issuer: idx\n  password: CANARY1\n  other: CANARY2\n"
        "authMethod: oidcx\noauth2:\n  port: 4180\n  clientSecret: CANARY3\nmaxTokens: 4096\n"
        "tokenExpiry: 24h\ntlsKeyName: namex\npwdPolicy: strictx\ntoken: CANARY4\n"
        "password: 12345678\n"
    )
    assert cli.main([str(tmp_path), "--report", "--no-session"]) == 0
    report = capsys.readouterr().out
    a = run_analysis(AnalysisRequest(tmp_path), RedactionPolicy())
    for text in (report, load_source(values, a.is_sensitive).text):
        for wanted in ("ldapx", "idx", "oidcx", "4180", "4096", "24h", "namex", "strictx"):
            assert wanted in text, wanted
        assert "CANARY" not in text and "12345678" not in text
