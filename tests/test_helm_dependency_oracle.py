"""Dependency handling compared with what real Helm computes, value by value.

Every chart here is rendered by the Helm binary under test with a template that
prints ``.Values``. Each string value names the file it was written in, so the
random trees also check that the reported source is the true one.
"""

from __future__ import annotations

import io
import json
import os
import random
import shutil
import subprocess
import tarfile
from contextlib import redirect_stderr, redirect_stdout

import pytest
import yaml

from helm_valuetrace.cli import main
from helm_valuetrace.helm_merge import version_matches

HELM = os.environ.get("HELM_BIN") or shutil.which("helm")
pytestmark = pytest.mark.skipif(not HELM, reason="needs a helm binary")
RANDOM_TREES = int(os.environ.get("VT_ORACLE_TREES", "40"))
DUMP = (
    "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: oracle\n"
    "data:\n  values: {{ .Values | toJson | quote }}\n"
)


@pytest.fixture(scope="module")
def major():
    shown = subprocess.run(
        [HELM, "version", "--template", "{{.Version}}"], capture_output=True, text=True, timeout=20
    ).stdout
    return shown.strip().lstrip("v")[0]


def write_chart(path, name, values=None, deps=None, version="1.0.0", api="v2"):
    path.mkdir(parents=True)
    meta = {"apiVersion": api, "name": name, "version": version}
    if deps and api == "v2":
        meta["dependencies"] = deps
    (path / "Chart.yaml").write_text(yaml.safe_dump(meta))
    if deps and api == "v1":
        (path / "requirements.yaml").write_text(yaml.safe_dump({"dependencies": deps}))
    (path / "values.yaml").write_text(yaml.safe_dump(values or {}))
    return path


def package(directory):
    """Replace an unpacked dependency with the .tgz that `helm dependency update` leaves."""
    archive = directory.parent / f"{directory.name}-1.0.0.tgz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(directory, arcname=directory.name)
    shutil.rmtree(directory)


def leaves(value, path=()):
    if isinstance(value, dict) and value:
        return {
            k: v for key, child in value.items() for k, v in leaves(child, (*path, key)).items()
        }
    return {path: value} if path else {}


def helm_values(chart, options=()):
    templates = chart / "templates"
    templates.mkdir(exist_ok=True)
    (templates / "oracle.yaml").write_text(DUMP)
    done = subprocess.run(
        [HELM, "template", "oracle", str(chart), *options],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if done.returncode:
        return None, done.stderr
    documents = [d for d in yaml.safe_load_all(done.stdout) if d]
    return leaves(json.loads(documents[0]["data"]["values"])), ""


def our_rows(chart, major, options=()):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(
            [str(chart), *options, "--helm-major-version", major, "-o", "json", "--no-redact"]
        )
    if code:
        return None, err.getvalue()
    return {tuple(r["path"]): r for r in json.loads(out.getvalue())["values"]}, err.getvalue()


def assert_same(chart, major, options=()):
    expected, helm_error = helm_values(chart, options)
    rows, our_error = our_rows(chart, major, options)
    assert (rows is None) == (expected is None), f"helm: {helm_error!r} ours: {our_error!r}"
    if expected is None:
        return None
    ours = {path: row["value"] for path, row in rows.items()}
    if ours != expected:
        # Helm walks Go maps in random order, so a few charts whose imports overlap
        # themselves give a different result from run to run. Only then may we differ
        # from the first answer, and only by matching another answer of Helm's.
        answers = [helm_values(chart, options)[0] for _ in range(40)]
        if any(answer != expected for answer in answers):
            assert ours in answers
            return rows
    assert ours == expected
    return rows


CHILD = {"replicas": 1, "enabled": True, "exports": {"data": {"port": 80}}, "db": {"host": "h"}}


@pytest.mark.parametrize(
    "dep,values",
    [
        ({"condition": "child.enabled"}, {"child": {"enabled": False}}),
        (
            {"condition": "child.enabled,other.on"},
            {"child": {"enabled": "x"}, "other": {"on": False}},
        ),
        ({"condition": "missing.path,child.enabled"}, {"child": {"enabled": False}}),
        ({"condition": "child.enabled"}, {"child": {"enabled": "false"}}),
        ({"condition": "child.enabled"}, {"child": {"enabled": None}}),
        ({"condition": "child[0].enabled"}, {}),
        ({"condition": " child.enabled"}, {"child": {"enabled": False}}),
        ({"tags": ["web"]}, {"tags": {"web": False}}),
        ({"tags": ["web", "db"]}, {"tags": {"web": False, "db": True}}),
        ({"tags": ["web"]}, {"tags": {"web": "no"}}),
        ({"tags": ["web"], "condition": "child.enabled"}, {"tags": {"web": False}}),
        ({"import-values": ["data"]}, {}),
        ({"import-values": ["data", "absent"]}, {"port": 9}),
        ({"import-values": [{"child": "db", "parent": "database"}]}, {"database": {"user": "u"}}),
        ({"import-values": [{"child": "db", "parent": "."}]}, {}),
        ({"import-values": ["data"], "alias": "api"}, {"api": {"exports": {"data": {"port": 5}}}}),
        ({"import-values": ["data"], "condition": "child.enabled"}, {"child": {"enabled": False}}),
        (
            {"alias": "api", "version": "^1.0.0", "condition": "api.enabled"},
            {"api": {"enabled": False}},
        ),
        ({"alias": "api", "version": "2.x"}, {}),
        ({}, {"child": False}),
        ({}, {"child": None}),
    ],
)
@pytest.mark.parametrize("packaged", [False, True], ids=["folder", "tgz"])
def test_one_dependency(tmp_path, major, dep, values, packaged):
    chart = write_chart(
        tmp_path / "parent", "parent", values, [{"name": "child", "version": "1.0.0", **dep}]
    )
    child = write_chart(chart / "charts/child", "child", CHILD)
    if packaged:
        package(child)
    assert_same(chart, major)


def test_repeated_aliases_of_one_chart(tmp_path, major):
    deps = [
        {"name": "child", "version": "1.0.0"},
        {"name": "child", "version": "1.0.0", "alias": "second", "condition": "second.enabled"},
        {"name": "child", "version": "1.0.0", "alias": "third"},
    ]
    values = {"second": {"enabled": False}, "third": {"replicas": 3}}
    chart = write_chart(tmp_path / "parent", "parent", values, deps)
    write_chart(chart / "charts/child", "child", CHILD)
    rows = assert_same(chart, major)
    assert rows[("third", "replicas")]["source"].endswith("parent/values.yaml:4")


def test_nested_conditions_and_globals(tmp_path, major):
    chart = write_chart(
        tmp_path / "parent",
        "parent",
        {"global": {"zone": "root"}, "child": {"grand": {"enabled": False}}},
        [{"name": "child", "version": "1.0.0"}],
    )
    child = write_chart(
        chart / "charts/child",
        "child",
        {"global": {"zone": "child", "only": "child"}},
        [
            {"name": "grand", "version": "1.0.0", "condition": "grand.enabled"},
            {"name": "other", "version": "1.0.0"},
        ],
    )
    write_chart(child / "charts/grand", "grand", {"size": 1})
    write_chart(child / "charts/other", "other", {"size": 2, "global": {"zone": "other"}})
    rows = assert_same(chart, major)
    assert ("child", "grand", "size") not in rows
    assert "parent/values.yaml" in rows[("child", "other", "global", "zone")]["source"]
    assert "charts/child/values.yaml" in rows[("child", "other", "global", "only")]["source"]


def test_requirements_yaml_of_a_v1_chart(tmp_path, major):
    deps = [{"name": "child", "version": "1.0.0", "alias": "api"}]
    chart = write_chart(tmp_path / "parent", "parent", {"api": {"replicas": 2}}, deps, api="v1")
    write_chart(chart / "charts/child", "child", CHILD, api="v1")
    assert ("api", "replicas") in assert_same(chart, major)


@pytest.mark.parametrize("setter", ["child=null", "child.replicas=null", "child.db=null"])
def test_null_aimed_at_a_subchart(tmp_path, major, setter):
    chart = write_chart(
        tmp_path / "parent",
        "parent",
        {"child": {"x": None, "db": {"host": "p"}}},
        [{"name": "child", "version": "1.0.0"}],
    )
    write_chart(chart / "charts/child", "child", {**CHILD, "empty": None, "deep": {"n": None}})
    assert_same(chart, major, ["--set", setter])


def test_number_and_boolean_keys(tmp_path, major):
    chart = write_chart(tmp_path / "parent", "parent")
    keys = ["80", "0x10", "010", "1_000", "1.5", "1.0", "1e3", "1e6", "123456.0", "1234567.0"]
    keys += ["16777217.0", "3.14159265358979", "1e-5", "0.0001", "0.00012345", "1e40", "-2.5", ".5"]
    keys += ["on", "n", "2026-10-16", "9007199254740993", "-7"]
    text = "".join(f"k{i}:\n  {key}: v{i}\n" for i, key in enumerate(keys))
    (chart / "values.yaml").write_text(text)
    rows = assert_same(chart, major)
    for path, row in rows.items():
        assert row["source"].endswith(f"values.yaml:{2 * int(path[0][1:]) + 2}")


@pytest.mark.parametrize("text", ["? [a]\n: 1\n", "null: 1\n", "18446744073709551615: 1\n"])
def test_keys_helm_refuses_are_refused_with_a_line_number(tmp_path, major, text):
    chart = write_chart(tmp_path / "parent", "parent")
    (chart / "values.yaml").write_text(text)
    assert helm_values(chart)[0] is None
    rows, error = our_rows(chart, major)
    assert rows is None and "Line 1" in error


RANGES = [
    "1.2.3",
    "=1.2.3",
    "!=1.2.3",
    ">1.2.3",
    ">=1.2.3",
    "<1.2.3",
    "<=1.2.3",
    "~1.2.3",
    "^1.2.3",
    "~1.2",
    "~1",
    "^1.2",
    "^1",
    "^0.2.3",
    "^0.0.3",
    "^0.0",
    "^0",
    "~0.2",
    "1.x",
    "1.2.x",
    "*",
    "x",
    ">1",
    ">1.2",
    "<=1",
    "<=1.2",
    "<2",
    "!=1.2.x",
    "1.2",
    "v1.2.3",
    "~>1.2",
    "=>1.0",
    "^1.2.3-beta",
    ">=1.2.3-0",
    ">=1.0.0-0",
    "~1.2.3-alpha",
    "^0.0.0",
    "~0.0.0",
    "garbage",
]
RANGES += [
    "",
    ">=1.0, <1.2.9",
    ">=1.0 <1.2.9",
    "1.0 - 1.2.3",
    "^0.1 || ^1.2",
    "<1 || >=2",
    ">= 1.2",
]
VERSIONS = ["0.0.0", "0.0.3", "0.2.3", "0.2.9", "1.0.0", "1.2.3", "1.2.9", "1.3.0", "2.0.0"]
VERSIONS += ["1.2.3-beta", "1.2.3-beta.2", "1.2.3+build"]


@pytest.mark.parametrize("version", VERSIONS)
def test_version_ranges(tmp_path, version):
    """An alias is only applied when the range accepts the chart, so it reveals Helm's verdict."""
    deps = [{"name": f"c{i}", "version": r, "alias": f"hit{i}"} for i, r in enumerate(RANGES)]
    chart = write_chart(tmp_path / "parent", "parent", {}, deps)
    for i in range(len(RANGES)):
        write_chart(chart / f"charts/c{i}", f"c{i}", {"v": 1}, version=version)
    values, error = helm_values(chart)
    assert values is not None, error
    helm_says = {r: (f"hit{i}", "v") in values for i, r in enumerate(RANGES)}
    assert {r: version_matches(r, version) for r in RANGES} == helm_says


def random_values(rng, origin, depth=0):
    table = {}
    for key in rng.sample(["a", "b", "c", "enabled", "global", "exports"], rng.randrange(1, 5)):
        roll = rng.random()
        if key == "enabled":
            table[key] = rng.choice([True, False, None, "no"])
        elif key in ("global", "exports") or (roll < 0.4 and depth < 3):
            table[key] = random_values(rng, origin, depth + 1) if depth < 3 else {}
        else:
            table[key] = None if roll < 0.55 else [origin] if roll < 0.65 else origin
    return table


def random_chart(rng, path, name, depth=0):
    values, deps = random_values(rng, f"{name}/values.yaml"), []
    for index in range(rng.randrange(0, 3 if depth < 2 else 1)):
        child = f"{name}{index}"
        random_chart(rng, path / "charts" / child, child, depth + 1)
        if rng.random() < 0.15:
            continue  # vendored, but not declared
        for alias in rng.sample([None, f"{child}x", f"{child}y"], rng.choice([1, 1, 2])):
            dep = {"name": child, "version": rng.choice(["1.0.0", "^1", "*", "2.x"])}
            effective = alias or child
            if alias:
                dep["alias"] = alias
            if rng.random() < 0.5:
                dep["condition"] = rng.choice([f"{effective}.enabled", "a.enabled,enabled", "b"])
            if rng.random() < 0.3:
                dep["tags"] = rng.sample(["t1", "t2"], rng.randrange(1, 3))
            if rng.random() < 0.4 and dep["version"] != "2.x":
                dep["import-values"] = rng.sample(
                    [
                        "a",
                        "b",
                        {"child": "a", "parent": "c"},
                        {"child": "exports", "parent": "."},
                        {"child": "b", "parent": "a.b"},
                    ],
                    2,
                )
            deps.append(dep)
            if rng.random() < 0.6:
                values[effective] = random_values(rng, f"{name}/values.yaml", 1)
    if rng.random() < 0.4:
        values["tags"] = {t: rng.choice([True, False]) for t in ("t1", "t2")}
    write_chart_into(path, name, values, deps)


def write_chart_into(path, name, values, deps):
    path.mkdir(parents=True, exist_ok=True)
    meta = {"apiVersion": "v2", "name": name, "version": "1.0.0", "dependencies": deps}
    (path / "Chart.yaml").write_text(yaml.safe_dump(meta))
    (path / "values.yaml").write_text(yaml.safe_dump(values))


@pytest.mark.parametrize("seed", range(RANDOM_TREES))
def test_random_dependency_trees(tmp_path, major, seed):
    rng = random.Random(seed)
    chart = tmp_path / "r"
    random_chart(rng, chart, "r")
    options = []
    for index in range(rng.randrange(0, 3)):
        file = tmp_path / f"user{index}" / "values.yaml"
        file.parent.mkdir()
        file.write_text(yaml.safe_dump(random_values(rng, f"user{index}/values.yaml")))
        options += ["-f", str(file)]
    rows = assert_same(chart, major, options)
    for path, row in (rows or {}).items():
        written_in = row["value"][0] if isinstance(row["value"], list) else row["value"]
        if isinstance(written_in, str) and written_in != "no":
            assert f"{written_in}:" in row["source"], (path, row["source"], written_in)


@pytest.mark.parametrize(
    "text",
    [
        "a: =\n",
        "a: [=, '<']\n",
        "a: <<\n",
        "a: [<<]\n",
        "=: 1\n",
        "base: &base {x: 1, y: 2}\nuse: {<<: *base, y: 3}\n",
    ],
)
def test_equals_and_merge_signs_are_text_unless_they_merge(tmp_path, major, text):
    """kube-prometheus-stack uses a plain ``=``; YAML 1.1 readers trip over it."""
    chart = write_chart(tmp_path / "parent", "parent")
    (chart / "values.yaml").write_text(text)
    assert assert_same(chart, major)
