"""Typos in short names and inside lists are reported; names that can be meant are not."""

from __future__ import annotations

import json

import pytest
import yaml

from helm_valuetrace import cli

DEFAULTS = """
image: {repository: r, tag: "1", pullPolicy: Always}
service: {type: ClusterIP, port: 80}
env: {HTTP_PROXY: p, from: a}
labels: {app: x}
extraEnv: []
tolerations: []
hosts:
- host: a.example
  paths: [{path: /, pathType: Prefix}]
ports: []
mail: {}
"""
TEMPLATE = """
image: {{ .Values.image | toYaml }}
service: {{ .Values.service | toYaml }}
env: {{ toYaml .Values.env }}
labels: {{ toYaml .Values.labels }}
extraEnv: {{ toYaml .Values.extraEnv }}
tolerations: {{ toYaml .Values.tolerations }}
ports: {{ range .Values.ports }}{{ .prot }}{{ end }}
mail: {{ toYaml .Values.mail }}
{{- range .Values.hosts }}
- {{ .host }}{{ range .paths }}{{ .path }}{{ .pathType }}{{ end }}
{{- end }}
"""


@pytest.fixture
def chart(tmp_path):
    (tmp_path / "templates").mkdir()
    (tmp_path / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (tmp_path / "values.yaml").write_text(DEFAULTS)
    (tmp_path / "templates" / "a.yaml").write_text(TEMPLATE)
    return tmp_path


def _unknown(chart, capsys, values, *extra):
    (chart / "o.yaml").write_text(yaml.safe_dump(values))
    status = cli.main([str(chart), "-f", str(chart / "o.yaml"), "--strict-unknown", *extra])
    done = capsys.readouterr()
    assert status == (2 if "Unknown key" in done.err or "unknown key" in done.err else 0), done.err
    return done.err


@pytest.mark.parametrize(
    ("values", "typed", "meant"),
    [
        ({"image": {"tga": "2"}}, "image.tga", "image.tag"),
        ({"image": {"Tag": "2"}}, "image.Tag", "image.tag"),
        ({"image": {"atg": "2"}}, "image.atg", "image.tag"),
        ({"service": {"prto": 1}}, "service.prto", "service.port"),
        ({"service": {"Port": 1}}, "service.Port", "service.port"),
        ({"service": {"tpye": 1}}, "service.tpye", "service.type"),
        ({"extraEnv": [{"nmae": "A", "value": "b"}]}, "extraEnv[0].nmae", "extraEnv[0].name"),
        ({"extraEnv": [{"name": "A", "vlaue": "b"}]}, "extraEnv[0].vlaue", "extraEnv[0].value"),
        (
            {"extraEnv": [{"name": "A", "valueFrom": {"secretKeyRef": {"nmae": "s", "key": "k"}}}]},
            "extraEnv[0].valueFrom.secretKeyRef.nmae",
            "extraEnv[0].valueFrom.secretKeyRef.name",
        ),
        ({"tolerations": [{"kye": "a"}]}, "tolerations[0].kye", "tolerations[0].key"),
        ({"hosts": [{"hsot": "b"}]}, "hosts[0].hsot", "hosts[0].host"),
        ({"hosts": [{"host": "b", "pahts": [1]}]}, "hosts[0].pahts", "hosts[0].paths"),
        (
            {"hosts": [{"host": "b", "paths": [{"path": "/", "pathTyp": "x"}]}]},
            "hosts[0].paths[0].pathTyp",
            "hosts[0].paths[0].pathType",
        ),
        ({"hosts": [{"host": "a"}, {"hostt": "b"}]}, "hosts[1].hostt", "hosts[1].host"),
    ],
)
def test_a_typo_is_reported(chart, capsys, values, typed, meant):
    shown = _unknown(chart, capsys, values)
    assert f"'{typed}'" in shown and f"did you mean '{meant}'" in shown, shown


@pytest.mark.parametrize(
    "values",
    [
        {"env": {"http_proxy": "x", "OTHER": "y"}},
        {"labels": {"tier": "x", "version": "y"}},
        {"mail": {"nmae": "free"}},
        {"extraEnv": [{"name": "A", "value": "b", "names": 1, "values": [1], "other": 2}]},
        {"tolerations": [{"key": "a", "operator": "Exists", "effect": "NoSchedule"}]},
        {"ports": [{"prot": 1}]},  # the template reads it
        {"hosts": [{"host": "a", "hosts": ["b"], "tls": True}]},
        {"extraEnv": ["nmae", "kye"]},
        {"extraEnv": [{"name": "nmae", "value": "kye"}]},
    ],
)
def test_a_name_that_can_be_meant_is_not_reported(chart, capsys, values):
    shown = _unknown(chart, capsys, values)
    assert "nknown key" not in shown, shown


def test_a_typo_in_set_and_the_json_output(chart, capsys):
    args = [str(chart), "--set", "extraEnv[0].nmae=A", "--set", "image.tga=1", "-o", "json"]
    assert cli.main([*args, "--strict-unknown"]) == 2
    found = json.loads(capsys.readouterr().out)["unknown"]
    assert {(u["key"], u["source"], u["suggestion"]) for u in found} == {
        ("extraEnv[0].nmae", "--set[1]", "extraEnv[0].name"),
        ("image.tga", "--set[2]", "image.tag"),
    }


def test_the_defaults_of_the_chart_are_never_reported(chart, capsys):
    (chart / "values.yaml").write_text(DEFAULTS + "extra: [{nmae: a}]\n")
    assert "nknown key" not in _unknown(chart, capsys, {})
    # the chart itself uses the name
    assert "nknown key" not in _unknown(chart, capsys, {"extra": [{"nmae": "b"}]})


def test_a_name_the_schema_allows_is_not_reported(chart, capsys):
    """``ports.webx`` next to ``ports.web``: a schema that allows any name makes it a valid name."""
    (chart / "values.yaml").write_text(DEFAULTS.replace("mail: {}", "mail: {web: {port: 1}}"))
    values = {"mail": {"webx": {"port": 2}}}
    assert "did you mean 'mail.web'" in _unknown(chart, capsys, values)
    schema = {"properties": {"mail": {"additionalProperties": {"properties": {"port": {}}}}}}
    (chart / "values.schema.json").write_text(json.dumps(schema))
    assert "nknown key" not in _unknown(chart, capsys, values)


def test_one_typo_is_one_report(chart, capsys):
    (chart / "o.yaml").write_text("extraEnv: [{nmae: a}, {nmae: b}]\nimage: {tga: x}\n")
    args = [str(chart), "-f", str(chart / "o.yaml"), "--set", "extraEnv[0].nmae=c", "-o", "json"]
    cli.main(args)
    found = [(u["key"], u["source"]) for u in json.loads(capsys.readouterr().out)["unknown"]]
    assert len(found) == len(set(found)) == 4, found
    in_lists = [key for key, source in found if source.endswith("o.yaml") and "[" in key]
    assert in_lists == ["extraEnv[0].nmae", "extraEnv[1].nmae"]  # in the order of the file


def test_the_defaults_of_a_subchart_are_never_reported(chart, capsys):
    child = chart / "charts" / "sub"
    child.mkdir(parents=True)
    (child / "Chart.yaml").write_text("apiVersion: v2\nname: sub\nversion: 1.0.0\n")
    (child / "values.yaml").write_text("env: [{nmae: a}]\nother: []\n")
    assert "nknown key" not in _unknown(chart, capsys, {})
    shown = _unknown(chart, capsys, {"sub": {"other": [{"nmae": "b"}]}})
    assert "'sub.other[0].nmae'" in shown, shown


def test_a_schema_is_read_with_a_limit_and_never_through_a_link(chart, tmp_path):
    from helm_valuetrace.analysis.templates import MAX_SCHEMA_BYTES, words_in_chart

    schema = chart / "values.schema.json"
    schema.write_text('{"properties": {"inSchema": {}}}')
    assert {"Values", "inSchema"} <= words_in_chart([chart])()
    other = tmp_path / "other.json"
    schema.rename(other)
    schema.symlink_to(other)
    assert "inSchema" not in words_in_chart([chart])()
    schema.unlink()
    schema.write_text('{"properties": {"inSchema": {}}}' + " " * MAX_SCHEMA_BYTES)
    words = words_in_chart([chart])()
    assert "Values" in words and "inSchema" not in words
