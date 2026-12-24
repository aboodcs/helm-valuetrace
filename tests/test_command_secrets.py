"""Secrets in command lines, headers and login files: every form is hidden, and texts that
only look similar stay visible. All secrets are made up and built from pieces."""

from __future__ import annotations

import base64
import json
import time

import pytest
import yaml

from helm_valuetrace import cli
from helm_valuetrace.analysis.secrets import looks_like_secret, redact_value

X = "zq7" + "madeup"


def b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


LOGIN = json.dumps({"auths": {"registry.example": {"auth": b64("me:" + X)}}})
LOGIN_USER = json.dumps({"auths": {"r.example": {"username": "me", "password": X}}}, indent=2)

HIDDEN_TEXTS = [
    f"mysql -p{X}",
    f"mysql -uroot -p{X} -h db",
    f"/usr/bin/mysqldump --all-databases -p'{X}' > /backup.sql",
    f'mysqladmin ping -uroot -p"{X}"',
    f"mariadb -h db -p{X}",
    f'sh -c "exec mysql -uroot -p{X}"',
    f"sleep 1 && mysql \\\n  -uroot \\\n  -p{X}",
    f'["mysqladmin", "ping", "-p{X}"]',
    f"MYSQL=$(mysql -p{X} -e 'select 1')",
    f"sshpass -p {X} ssh -p 22 host",
    f"sshpass -p{X} ssh host",
    f"mongosh -u root -p {X}",
    f"redis-cli -h db -a {X} ping",
    f"docker login -u me -p {X} registry.example",
    f"helm registry login -u me -p {X} registry.example",
    f"ldapsearch -x -w {X} -b dc=example",
    f"curl -u me:{X} https://host",
    f"curl -ume:{X} https://host",
    f"curl -sSfLu 'me:{X}' https://host",
    f"curl --user me:{X} https://host",
    f"curl --user=me:{X} https://host",
    f"curl -U me:{X} -x proxy https://host",
    f"curl --proxy-user me:{X} https://host",
    f"curl -u $USER:{X} https://host",
    f"curl -u {X}0123456789: https://host",  # a token as the user name
    f"ENV PASSWORD {X}",
    f"FROM alpine\nENV DB_PASSWORD {X}\nRUN true",
    f"FROM alpine\n  env API_TOKEN   {X}",
    f"# ENV PASSWORD {X}",
    f"setenv PASSWORD {X}",
    f"Bearer {X}",
    f"bearer {X}",
    f'"Bearer {X}"',
    "Bearer hunter",
    f"headers: {{'x', 'Bearer {X}'}}",
    f"send Bearer {X}4242 to the server",
    "Basic " + b64("me:" + X),
    b64(LOGIN),
    b64(LOGIN_USER),
    b64(LOGIN)[:60] + "\n" + b64(LOGIN)[60:],
    b64(LOGIN).rstrip("="),
    f"data:\n  .dockerconfigjson: {b64(LOGIN)}\n",
    LOGIN,
    LOGIN_USER,
    json.dumps(LOGIN),
    b64(f"user=me\npassword={X}\n"),
]

VISIBLE_TEXTS = [
    "mkdir -p dir",
    "mkdir -p /var/lib/mysql",
    "mysql --version && mkdir -pv /data",
    "docker run -p 8080:80 nginx",
    "docker run --name mysql -p3306:3306 mysql",
    "-p 8080:80",
    "-p8080:80",
    "mysql -p",
    "mysql -u root -p mydb",
    "mysql -P 3306 -h db",
    "mysql -p$MYSQL_ROOT_PASSWORD",
    'mysql -p"${MYSQL_ROOT_PASSWORD}"',
    "mysql -p$(ROOT_PW)",
    "mysql -p$(cat /run/pw)",
    "mysqldump db | tar -pxf -",
    "sshpass -e ssh -p 22 host",
    "ssh -p 22 host",
    "kubectl exec mongo-0 -- mkdir -p /data",
    "docker login --username me",
    "redis-cli -h db -p 6379 ping",
    "curl -u me https://host",
    "curl -u $USER:$PASS https://host",
    "curl -u ${USER}:${PASS} https://host",
    "curl -u '{{ .Values.user }}:{{ .Values.pw }}' https://host",
    "curl -fsS -o out.txt http://host:8080/health",
    "curl -X PUT -H 'Accept: text/html' host",
    "sort -u a:b",
    "ENV PATH /usr/bin",
    "ENV PASSWORD $SECRET",
    "ENV PASSWORD ${SECRET}",
    "you can use ENV PASSWORD to set it",
    "Bearer",
    "Bearer token",
    "Bearer authentication",
    "Bearer $TOKEN",
    "Bearer ${TOKEN}",
    "Bearer <token>",
    "Bearer {{ .Values.token }}",
    "The Bearer scheme is used here",
    "Use a Bearer token in the header",
    "Basic auth",
    "Basic authentication",
    b64('{"auths": {}}'),
    b64('{"level": "info", "format": "json", "auth": "none"}'),
    b64("only a harmless long text without anything"),
    '{"auth": "kerberos"}',
    "deadbeefdeadbeefdeadbeefdeadbeef",
]


@pytest.mark.parametrize("text", HIDDEN_TEXTS)
def test_a_text_with_a_secret_is_hidden(text):
    assert looks_like_secret(text)


@pytest.mark.parametrize("text", VISIBLE_TEXTS)
def test_a_harmless_text_stays_visible(text):
    assert not looks_like_secret(text)


@pytest.mark.parametrize(
    ("items", "hidden"),
    [
        (["mysql", "-uroot", f"-p{X}"], [2]),
        (["/usr/bin/mysqladmin", "ping", f"-p{X}"], [2]),
        (["mongo", "-u", "root", "-p", X], [4]),
        (["mongo", "-p", 1234567], [2]),
        (["docker", "login", "-u", "me", "-p", X], [5]),
        (["sshpass", "-p", X, "ssh", "-p", "22"], [2]),
        (["curl", "-u", f"me:{X}", "http://h"], [2]),
        (["curl", f"-ume:{X}", "http://h"], [1]),
        (["curl", "--user", f"me:{X}"], [2]),
        (["mkdir", "-p", "dir"], []),
        (["docker", "run", "-p", "8080:80"], []),
        (["mysql", "-p", "mydb"], []),
        (["curl", "-u", "$USER:$PASS"], []),
        (["run", "-p", "8080"], []),
    ],
)
def test_a_list_of_arguments(items, hidden):
    shown = redact_value(items, ("args",))
    assert [i for i, item in enumerate(shown) if item == "<redacted>"] == hidden
    assert [s for i, s in enumerate(shown) if i not in hidden] == [
        s for i, s in enumerate(items) if i not in hidden
    ]


@pytest.mark.parametrize("command", ["mysql", ["mysql"], ["/bin/mysql", "-uroot"]])
@pytest.mark.parametrize("args", [["-h", "db", f"-p{X}"], f"-h db -p{X}"])
def test_the_command_next_to_its_arguments(command, args):
    shown = redact_value({"command": command, "args": args}, ("job",))
    assert X not in str(shown)
    assert shown["command"] == command
    other = {"command": ["mkdir"], "args": ["-pdir"]}
    assert redact_value(other, ("job",)) == other


@pytest.mark.parametrize(
    "path",
    [
        ("jwt", "key"),
        ("auth0", "jwt", "key"),
        ("JWT", "KEY"),
        ("jwt", "keys", 0),
        ("jwt", "keys"),
        ("session", "key"),
        ("encryption", "key"),
        ("signing", "key"),
        ("api", "key"),
        ("license", "key"),
        ("hmac", "key"),
        ("registry", "dockerconfigjson"),
        ("registry", ".dockerconfigjson"),
        ("registry", "dockerConfigJson"),
        ("registry", ".dockercfg"),
    ],
)
def test_a_key_in_a_section_about_secrets(path):
    assert redact_value(X, path) == "<redacted>"


@pytest.mark.parametrize(
    "path",
    [
        ("ingress", "tlsSecretName"),
        ("jwt", "issuer"),
        ("jwt", "algorithm"),
        ("jwt", "keyName"),
        ("jwt", "enabled"),
        ("tolerations", 0, "key"),
        ("sessionAffinity", "key"),
        ("labels", "key"),
        ("configMapKeyRef", "key"),
        ("valueFrom", "secretKeyRef", "key"),
        ("apiServer", "key"),
        ("dockerConfigJsonSecretName",),
    ],
)
def test_other_keys_stay_visible(path):
    assert redact_value("plain", path) == "plain"


def test_the_old_value_of_a_changed_argument(tmp_path, capsys):
    # The history shows the value of the file alone, without the arguments around it.
    (tmp_path / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    values = {"args": ["mysql", f"-p{X}"], "job": {"command": ["mysql"], "args": [f"-p{X}"]}}
    (tmp_path / "values.yaml").write_text(yaml.safe_dump(values))
    sets = ["--set", "args[1]=--quick,job.args[0]=--quick"]
    for extra in (["-o", "json"], ["--explain", "args[1]"], ["--explain", "job.args[0]"], []):
        assert cli.main([str(tmp_path), *sets, *extra]) == 0
        out = capsys.readouterr()
        assert X not in out.out + out.err


@pytest.mark.parametrize(
    "seed",
    [
        "curl -u ",
        "mysql -p ",
        "mysql ",
        "docker login ",
        "bearer ",
        "Bearer a",
        "basic ",
        "\nENV ",
        "env a ",
        "eyJ",
        "eyJhdXRocyI6 ",
        "QUJD",
        '","',
        "a",
        '"auth": "',
        "$(",
        "\\\n",
    ],
)
def test_a_hostile_megabyte_is_read_in_linear_time(seed):
    text = seed * (1_000_000 // len(seed))
    start = time.process_time()
    looks_like_secret(text)
    assert time.process_time() - start < 1
