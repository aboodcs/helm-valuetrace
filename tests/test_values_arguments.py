"""``-f a.yaml,b.yaml`` and ``-f -`` read the way Helm reads them (B3)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from helm_valuetrace.exceptions import ValueTraceError
from helm_valuetrace.values_args import split_values_argument

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("raw", "files"),
    [
        ("a.yaml", ["a.yaml"]),
        ("a.yaml,b.yaml", ["a.yaml", "b.yaml"]),
        ('"x,y.yaml"', ["x,y.yaml"]),
        ('"x,y.yaml",b.yaml', ["x,y.yaml", "b.yaml"]),
        ('"say ""hi"".yaml"', ['say "hi".yaml']),
        ("a.yaml, b.yaml", ["a.yaml", " b.yaml"]),  # Helm keeps the space too
        ("", []),
        ("a.yaml,", ["a.yaml", ""]),
    ],
)
def test_split_like_go_csv(raw, files):
    assert split_values_argument(raw) == files


@pytest.mark.parametrize("raw", ['"open.yaml', 'a"b.yaml', '"a.yaml"x'])
def test_bad_quotes_are_refused(raw):
    with pytest.raises(ValueTraceError):
        split_values_argument(raw)


@pytest.fixture
def chart(tmp_path):
    root = tmp_path / "c"
    (root / "templates").mkdir(parents=True)
    (root / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (root / "values.yaml").write_text("a: 0\nb: 0\n")
    (root / "templates" / "cm.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: c}\n"
        "data:\n  v: {{ toJson .Values | quote }}\n"
    )
    (tmp_path / "one.yaml").write_text("a: 1\n")
    (tmp_path / "two.yaml").write_text("b: 2\n")
    (tmp_path / "x,y.yaml").write_text("a: 9\n")
    (tmp_path / "x").write_text("a: 7\n")
    (tmp_path / "y.yaml").write_text("a: 8\n")
    return root


def run(module, *argv, stdin="", cwd=None):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "src"), str(ROOT / "tui" / "src")])
    code = f"import sys; from {module} import main; sys.exit(main(sys.argv[1:]))"
    return subprocess.run(
        [sys.executable, "-c", code, *argv],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=cwd,
        env=env,
        timeout=300,
    )


def engine_values(chart, *args, stdin=""):
    done = run(
        "helm_valuetrace.cli", str(chart), *args, "-o", "json", stdin=stdin, cwd=chart.parent
    )
    assert done.returncode == 0, done.stderr
    return {r["key"]: (r["value"], r["source"]) for r in json.loads(done.stdout)["values"]}


CASES = [
    (["-f", "one.yaml,two.yaml"], ""),
    (["-f", '"x,y.yaml"'], ""),
    (["-f", "x,y.yaml"], ""),
    (["-f", '"x,y.yaml",two.yaml'], ""),
    (["-f", "-"], "a: 5\n"),
    (["-f", "one.yaml,-"], "b: 6\n"),
    (["-f", ""], ""),
]


@pytest.mark.parametrize("variable", ["HELM3_BIN", "HELM4_BIN"])
@pytest.mark.parametrize(("args", "stdin"), CASES, ids=[" ".join(c[0]) for c in CASES])
def test_values_match_helm(chart, variable, args, stdin):
    helm = os.environ.get(variable)
    if not helm:
        pytest.skip(f"{variable} is not set")
    done = subprocess.run(
        [helm, "template", "c", *args],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=chart.parent,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    expected = json.loads(yaml.safe_load(done.stdout)["data"]["v"])
    mine = engine_values(chart, *args, stdin=stdin)
    assert {k: v for k, (v, _) in mine.items()} == expected


def test_stdin_is_labelled(chart):
    mine = engine_values(chart, "-f", "-", stdin="a: 5\n")
    assert mine["a"] == (5, "<stdin>:1")


@pytest.mark.parametrize(
    "args", [["-f", "-", "-f", "-"], ["--values=-,-"], ["-f", "one.yaml,-", "-f", "-"]]
)
def test_stdin_given_twice_is_refused(chart, args):
    done = run("helm_valuetrace.cli", str(chart), *args, stdin="a: 5\n", cwd=chart.parent)
    assert done.returncode == 1
    assert "can be given only once" in done.stderr


def test_stdin_first_in_a_list_needs_the_long_form(chart):
    # argparse takes "-,a.yaml" for an option; --values=-,a.yaml works (documented).
    done = run(
        "helm_valuetrace.cli", str(chart), "--values=-,two.yaml", stdin="a: 5\n", cwd=chart.parent
    )
    assert done.returncode == 0, done.stderr


def test_empty_name_is_refused(chart):
    done = run("helm_valuetrace.cli", str(chart), "-f", "one.yaml,", cwd=chart.parent)
    assert done.returncode == 1 and "empty file name" in done.stderr


def test_diff_reads_lists_and_stdin(chart):
    done = run(
        "helm_valuetrace.cli",
        "diff",
        "--before-chart",
        "c",
        "--after-chart",
        "c",
        "--after-values",
        "one.yaml,-",
        "-o",
        "json",
        stdin="b: 6\n",
        cwd=chart.parent,
    )
    assert done.returncode == 0, done.stderr
    changes = {c["key"]: c for c in json.loads(done.stdout)["changes"]}
    assert set(changes) == {"a", "b"}
    assert "<stdin>" in json.dumps(changes["b"])


def test_vt_report_reads_lists_and_stdin(chart):
    done = run(
        "valuetrace_tui.cli", "c", "-f", "one.yaml,-", "--report", stdin="b: 6\n", cwd=chart.parent
    )
    assert done.returncode == 0, done.stderr
    assert "-> one.yaml -> <stdin>" in done.stdout
    assert any(line.split()[:3] == ["b", "6", "<stdin>:1"] for line in done.stdout.splitlines())


def test_vt_interactive_refuses_stdin(chart):
    done = run("valuetrace_tui.cli", "c", "-f", "-", stdin="b: 6\n", cwd=chart.parent)
    assert done.returncode == 1
    assert "works with --report, --usage or --where" in done.stderr


def test_stdin_file_is_removed_at_exit(chart, tmp_path):
    env_tmp = tmp_path / "tmp"
    env_tmp.mkdir()
    env = dict(os.environ, TMPDIR=str(env_tmp))
    env["PYTHONPATH"] = str(ROOT / "src")
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from helm_valuetrace.cli import main; sys.exit(main(sys.argv[1:]))",
            "c",
            "-f",
            "-",
        ],
        input="a: 5\n",
        capture_output=True,
        text=True,
        cwd=chart.parent,
        env=env,
        timeout=300,
    )
    assert done.returncode == 0, done.stderr
    assert list(env_tmp.iterdir()) == []


def test_urls_are_refused_clearly(chart):
    done = run("helm_valuetrace.cli", str(chart), "-f", "https://example.invalid/v.yaml")
    assert done.returncode == 1
    assert "reads local files only" in done.stderr and "https:/example" not in done.stderr
