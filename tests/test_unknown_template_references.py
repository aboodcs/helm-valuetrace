"""A key the chart's templates name directly is not unknown (B6)."""

from __future__ import annotations

import pytest

from helm_valuetrace.analysis.templates import is_referenced
from helm_valuetrace.cli import main

TEMPLATE = (
    "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: c}\ndata:\n"
    "  a: {{ .Values.extra.foo | quote }}\n"
    "  b: {{ toYaml .Values.podLabels | quote }}\n"
    "  c: {{ index .Values.list 0 | quote }}\n"
    "  all: {{ toYaml .Values | quote }}\n"
    '  {{/* .Values.commented */}}\n  s: {{ ".Values.quoted" }}\n'
)


@pytest.fixture
def chart(tmp_path):
    root = tmp_path / "c"
    (root / "templates").mkdir(parents=True)
    (root / "Chart.yaml").write_text("apiVersion: v2\nname: c\nversion: 1.0.0\n")
    (root / "values.yaml").write_text("image: {tag: 1}\n")
    (root / "templates" / "cm.yaml").write_text(TEMPLATE)
    return root


@pytest.mark.parametrize(
    ("key", "unknown"),
    [
        ("extra.foo", False),  # named directly
        ("podLabels.team", False),  # inside a section a template names
        ("list[0]", False),
        ("wholeOnly", True),  # only toYaml .Values: not a direct reference
        ("commented", True),  # in a template comment
        ("quoted", True),  # in a quoted string
        ("extraX", True),  # a prefix of a name is not the name
    ],
)
def test_strict_unknown_counts_direct_template_references(chart, tmp_path, capsys, key, unknown):
    code = main([str(chart), "--set", f"{key}=1", "--strict-unknown"])
    err = capsys.readouterr().err
    assert code == (2 if unknown else 0), err
    assert (f"Unknown key '{key}'" in err) is unknown


def test_reference_values_mode_is_unchanged(chart, tmp_path, capsys):
    # With --reference-values the reference file defines what is known.
    (tmp_path / "ref.yaml").write_text("image: {tag: 1}\n")
    code = main(
        [
            str(chart),
            "--set",
            "extra.foo=1",
            "--reference-values",
            str(tmp_path / "ref.yaml"),
            "--strict-unknown",
        ]
    )
    assert code == 2


@pytest.mark.parametrize(
    ("key", "expected"),
    [("a", True), ("a.b", True), ("a[0]", True), ("ab", False), ("b", False)],
)
def test_is_referenced(key, expected):
    assert is_referenced(key, {"a"}) is expected
