"""Secrets found by name, by an env entry's name and by value (A1, A2, B10).

Every made-up secret contains ``CANARY``; no command may print one, on stdout or
stderr, in any format. The names that only look like secrets stay visible.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from helm_valuetrace.analysis.secrets import (
    DEFAULT_SENSITIVE_PATTERNS,
    REDACTED,
    context_patterns,
    is_sensitive,
    looks_like_secret,
    redact_value,
)
from helm_valuetrace.cli import main

# Built at run time so the repository itself never holds private-key text.
PEM = "-----BEGIN " + "RSA PRIVATE KEY-----\n  CANARY-PEM\n  -----END " + "RSA PRIVATE KEY-----"

# In pieces, so that secret scanners do not report these made-up values as real ones.
C = "CANARY"
AT = "@"

VALUES = f"""\
db:
  passphrase: {C}-PHRASE
  pwd: {C}-PWD
  dbPass: {C}-PASS
  db_pass: {C}-PASS2
  dsn: {C}-DSN
  connectionString: "Server=db;User Id=app;Password={C}-CS"
  url: postgres://admin:{C}-URL{AT}db/app
  anyName: "Host=db;Pwd={C}-PWD2"
  existingSecret: shown-existing-secret
  secretName: shown-secret-name
  existingSecretName: shown-existing-secret-name
tls:
  key: {C}-TLSKEY
  crt: shown-public-cert
pem: |
  {PEM}
mirrors:
  - redis://:{C}-LISTURL{AT}cache:6379
passive: shown-passive
bypass: shown-bypass
compass: shown-compass
keyName: shown-keyname
cache:
  key: shown-cache-key
auth:
  enabled: true
password: false
env:
  - name: DB_PASSWORD
    value: {C}-ENV
  - name: LOG_LEVEL
    value: shown-log-level
  - name: API_TOKEN
    valueFrom:
      secretKeyRef:
        name: shown-secretref-name
        key: token
"""

OVERRIDE = f"""\
env:
  - name: DB_PASSWORD
    value: {C}-ENV-OVERRIDE
  - name: LOG_LEVEL
    value: shown-log-level
db:
  url: mysql://root:{C}-URL2{AT}db/app
"""

SHOWN = [
    "shown-existing-secret",
    "shown-secret-name",
    "shown-existing-secret-name",
    "shown-public-cert",
    "shown-passive",
    "shown-bypass",
    "shown-compass",
    "shown-keyname",
    "shown-cache-key",
    "shown-log-level",
    "shown-secretref-name",
]


@pytest.fixture
def chart(tmp_path: Path) -> Path:
    root = tmp_path / "chart"
    (root / "templates").mkdir(parents=True)
    (root / "Chart.yaml").write_text("apiVersion: v2\nname: secrets\nversion: 1.0.0\n")
    (root / "values.yaml").write_text(VALUES)
    (tmp_path / "override.yaml").write_text(OVERRIDE)
    return root


def run(capsys, *argv: str) -> tuple[int, str]:
    code = main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def assert_no_canary(text: str) -> None:
    assert "CANARY" not in text, text[text.find("CANARY") - 200 : text.find("CANARY") + 60]


@pytest.mark.parametrize("output", ["table", "json", "yaml"])
def test_no_secret_in_any_output_format(chart, capsys, output):
    code, text = run(capsys, str(chart), "-f", str(chart.parent / "override.yaml"), "-o", output)
    assert code == 0
    assert_no_canary(text)
    assert REDACTED in text


def test_names_that_only_look_secret_stay_visible(chart, capsys):
    _, text = run(capsys, str(chart), "-o", "json")
    for shown in SHOWN:
        assert shown in text, shown
    rows = {row["key"]: row["value"] for row in json.loads(text)["values"]}
    assert rows["auth.enabled"] is True  # B10: booleans are never hidden
    assert rows["password"] is False


@pytest.mark.parametrize(
    "key",
    [
        "env[0].value",
        "env[0]",
        "env",
        "db.url",
        "db.anyName",
        "db.connectionString",
        "tls.key",
        "pem",
        "mirrors",
        "mirrors[0]",
        "db",
    ],
)
def test_explain_hides_every_secret(chart, capsys, key):
    code, text = run(
        capsys, str(chart), "-f", str(chart.parent / "override.yaml"), "--explain", key
    )
    assert code == 0
    assert_no_canary(text)


def test_set_on_an_env_value_is_hidden_in_explain(chart, capsys):
    code, text = run(
        capsys, str(chart), "--set", "env[0].value=CANARY-SET", "--explain", "env[0].value"
    )
    assert code == 0
    assert_no_canary(text)
    code, text = run(capsys, str(chart), "--set", "env[0].value=CANARY-SET", "-o", "json")
    assert_no_canary(text)


def test_diff_hides_every_secret(chart, capsys):
    override = str(chart.parent / "override.yaml")
    for output in ("table", "json", "yaml"):
        code, text = run(
            capsys,
            "diff",
            "--before-chart",
            str(chart),
            "--after-chart",
            str(chart),
            "--after-values",
            override,
            "-o",
            output,
        )
        assert code == 0
        assert_no_canary(text)
        assert "env" in text


def test_errors_and_warnings_do_not_print_secrets(chart, capsys):
    _, text = run(capsys, str(chart), "--explain", "db.urll")
    assert_no_canary(text)
    _, text = run(capsys, str(chart), "--set", f"unknownKey=postgres://u:{C}-W{AT}h/x")
    assert_no_canary(text)


@pytest.mark.parametrize(
    "name",
    [
        "passphrase",
        "pwd",
        "dbPwd",
        "pass",
        "dbPass",
        "db_pass",
        "dsn",
        "DSN",
        "connectionString",
        "connection_string",
        "PASSPHRASE",
    ],
)
def test_new_secret_names(name):
    assert is_sensitive(name)
    assert redact_value("x", (name,)) == REDACTED


@pytest.mark.parametrize(
    "name",
    [
        "passive",
        "bypass",
        "compass",
        "keyName",
        "key",
        "passThrough",
        "dsnEnabled_count",
        "existingSecret",
        "secretName",
        "existingSecretName",
    ],
)
def test_names_that_are_not_secrets(name):
    assert redact_value("x", (name,)) == "x"


def test_key_is_secret_only_in_a_tls_or_certificate_section():
    assert redact_value("x", ("tls", "key")) == REDACTED
    assert redact_value("x", ("tls.key",)) == REDACTED
    assert redact_value("x", ("ingress", "tls", "key")) == REDACTED
    assert redact_value("x", ("certificate", "key")) == REDACTED
    assert redact_value("x", ("cache", "key")) == "x"
    assert redact_value("x", ("key",)) == "x"
    assert redact_value("x", ("tls", "crt")) == "x"


@pytest.mark.parametrize(
    "value",
    [
        f"postgres://admin:s3cr3t{AT}db/x",
        f"redis://:pw{AT}cache:6379",
        f"mongodb+srv://u:p{AT}cluster/db",
        "Server=db;Pass" + "word=pw",
        "Host=h;P" + "wd=pw",
        "-----BEGIN " + "PRIVATE KEY-----\nabc",
        "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
    ],
)
def test_secret_values_are_hidden_under_any_name(value):
    assert looks_like_secret(value)
    assert redact_value(value, ("anything",)) == REDACTED
    assert redact_value({"a": [value]}, ("x",)) == {"a": [REDACTED]}


@pytest.mark.parametrize(
    "value",
    [
        "https://example.com/path",
        "http://user@host/",
        "-----BEGIN " + "CERTIFICATE-----",
        "-----BEGIN " + "PUBLIC KEY-----",
        "password=",
        "a plain sentence",
    ],
)
def test_ordinary_values_stay_visible(value):
    assert not looks_like_secret(value)
    assert redact_value(value, ("anything",)) == value


def test_env_entry_value_follows_its_name():
    env = [
        {"name": "DB_PASSWORD", "value": "s"},
        {"name": "LOG_LEVEL", "value": "info"},
        {"name": "API_TOKEN", "valueFrom": {"secretKeyRef": {"name": "n", "key": "k"}}},
    ]
    assert redact_value(env, ("env",)) == [
        {"name": "DB_PASSWORD", "value": REDACTED},
        {"name": "LOG_LEVEL", "value": "info"},
        {"name": "API_TOKEN", "valueFrom": {"secretKeyRef": {"name": "n", "key": "k"}}},
    ]
    patterns = context_patterns(((), {"env": env}))
    assert patterns == ["ctx:env[0].value"]
    assert redact_value("s", ("env", 0, "value"), ["*password*", *patterns]) == REDACTED
    assert redact_value("info", ("env", 1, "value"), ["*password*", *patterns]) == "info"


def test_booleans_are_never_hidden_but_explicit_rules_still_win():
    assert redact_value(True, ("password",)) is True
    assert redact_value({"enabled": False}, ("auth",)) == REDACTED  # whole mapping, keys too
    assert redact_value(True, ("flag",), ["path:flag"]) == REDACTED
    assert redact_value(True, ("flag",), ["*fla*"]) == REDACTED
    assert redact_value("ref", ("existingSecret",), ["*existing*"]) == REDACTED


@pytest.mark.parametrize(
    "value",
    [
        "--set token.ttl=5",
        "password: ${DB_PASSWORD}",
        "password: $(DB_PASSWORD)",
        "password: {{ .Values.db.password }}",
        "password: ",
        'password: ""',
        "token: null",
        "--enable-auth=true",
        "the password must have eight letters",
        "maxTokens: 5",
        "tokenizer=basic",
        "secretName: tls",
        "passwordFile: /run/x",
        "ssh://git@github.com/a/b",
        "https://git@github.com/a/b",
        "https://host/path@v1",
        "https://host:8080/a",
        "registry.example.com/app@sha256:abcdef",
        "https://hooks.example.com/services/x",
        "bypass: 5",
        "compass=north",
    ],
)
def test_texts_without_a_secret_stay_visible(value):
    # N4: the rules for longer texts must not hide settings and references.
    assert not looks_like_secret(value)


@pytest.mark.parametrize(
    "value",
    [
        "password: ${X}real",
        'password: {{ "literal" }}',
        "password=>x",
        "<password>x</password>",
        "PASSWORD : x",
        '\\"token\\": \\"x\\"',
        "clientSecret=x",
        "--db-password x",
        "sh -c 'run --token x'",
        "https://u:" + "x" * 600 + "@host",
        "git+https://" + "x" * 40 + "@host/r",
        "HTTPS://Abc@host",
        "https://" + "Abc123:@host/",
        "http://host/?next=password%3Dx",
    ],
)
def test_close_shapes_are_hidden_too(value):
    assert looks_like_secret(value)


def test_a_pattern_of_the_user_also_covers_env_names_and_arguments():
    patterns = [*DEFAULT_SENSITIVE_PATTERNS, "*custom*"]
    tree = {"env": [{"name": "MY_CUSTOM", "value": "x1"}], "args": ["--custom-id", "x2", "ok"]}
    found = context_patterns(((), tree), patterns=patterns)
    assert found == ["ctx:args[1]", "ctx:env[0].value"]
    assert redact_value(tree, (), patterns) == {
        "env": [{"name": "MY_CUSTOM", "value": REDACTED}],
        "args": ["--custom-id", REDACTED, "ok"],
    }


def test_a_section_named_jwt_is_not_hidden():
    tree = {"jwt": {"issuer": "x", "enabled": True}}
    assert redact_value(tree, ()) == tree
    assert redact_value("x", ("jwt",)) == REDACTED


PLAIN_SETTINGS = {
    "authentication": {"type": "ldap", "issuer": "https://id.example.com"},
    "authMethod": "oidc",
    "oauth2": {"port": 4180},
    "maxTokens": 4096,
    "tokenExpiry": "24h",
    "tlsKeyName": "tls-key",
    "pwdPolicy": "strict",
}
NEXT_TO_THEM = {
    "authentication": {"password": "CANARY1", "user": "CANARY2", "nested": {"key2": "CANARY3"}},
    "oauth2": {"clientSecret": "CANARY4", "cookie": "CANARY5"},
    "token": "CANARY6",
    "password": 12345678,
    "authType": {"password": "CANARY7"},
    "tokenPolicy": "https://a:" + "CANARY8@host",
}


def _merged():
    both = {**PLAIN_SETTINGS, **NEXT_TO_THEM}
    for name in ("authentication", "oauth2"):
        both[name] = {**PLAIN_SETTINGS[name], **NEXT_TO_THEM[name]}
    return both


@pytest.mark.parametrize("output", ["table", "json", "yaml"])
def test_settings_about_secrets_are_shown_and_secrets_are_not(tmp_path, capsys, output):
    # N6: everything under a section with "auth" in its name was hidden.
    (tmp_path / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (tmp_path / "values.yaml").write_text(json.dumps(_merged()))
    assert main([str(tmp_path), "-o", output]) == 0
    out = capsys.readouterr().out
    for wanted in ("ldap", "id.example.com", "oidc", "4180", "4096", "24h", "tls-key", "strict"):
        assert wanted in out
    assert "CANARY" not in out and "12345678" not in out


def test_a_section_without_a_plain_setting_is_hidden_as_a_whole():
    assert redact_value({"user1": "x", "enabled": True}, ("auth",)) == REDACTED
    assert redact_value({"type": "x"}, ("credentials",)) == REDACTED
    assert redact_value({"type": "x"}, ("authSecret",)) == REDACTED
    assert redact_value("user:x", ("auth",)) == REDACTED


@pytest.mark.parametrize("name", ["authMethod", "maxTokens", "authentication.type", "pwdPolicy"])
def test_the_choice_of_the_user_wins_over_the_plain_settings(name):
    path = tuple(name.split("."))
    for extra in (f"path:{name}", path[-1].lower(), "*" + path[-1][-5:].lower()):
        assert redact_value("x", path, [*DEFAULT_SENSITIVE_PATTERNS, extra]) == REDACTED
        assert redact_value("x", path) == "x"


def test_what_is_below_a_plain_setting_is_still_hidden():
    # Found while attacking N6: the name authType opened everything under it.
    for name in ("authType", "tokenPolicy", "pwdPolicy"):
        assert redact_value({"x": "secret"}, (name,)) == {"x": REDACTED}
        assert redact_value("secret", (name, "x")) == REDACTED
        assert redact_value(["shown"], (name,)) == ["shown"]
