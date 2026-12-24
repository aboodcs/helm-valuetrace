"""A key the chart's templates name directly is not unknown (B6)."""

from __future__ import annotations

import pytest

from helm_valuetrace.analysis.templates import still_unknown
from helm_valuetrace.cli import main
from helm_valuetrace.models import UnknownValue, path_text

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
    path = ("a", 0) if key == "a[0]" else tuple(key.split("."))
    assert (still_unknown([UnknownValue(key, "f", path=path)], {"a"}, []) == []) is expected


# N2: `hasKey .Values.controller "x"` mentions the whole section, and that hid every typo in it.
SECTIONS = (
    "apiVersion: v1\nkind: ConfigMap\nmetadata: {name: c}\ndata:\n"
    '  a: {{ hasKey .Values.controller "x" | quote }}\n'
    "  {{- with .Values.controller.image }}\n  b: {{ .tag | quote }}\n  {{- end }}\n"
    "  c: {{ .Values.controller.extra.deep.key | quote }}\n"
    "  d: {{ .Values.controller.replicaCounts | quote }}\n"
    "  e: {{ toYaml .Values.podLabels | quote }}\n"
)


@pytest.fixture
def sections(tmp_path):
    root = tmp_path / "s"
    (root / "templates").mkdir(parents=True)
    (root / "Chart.yaml").write_text("apiVersion: v2\nname: s\nversion: 1.0.0\n")
    (root / "values.yaml").write_text(
        "controller:\n  replicaCount: 1\n  image: {tag: v1, digest: x}\n  ports: {http: 80}\n"
        "podLabels: {}\n"
    )
    (root / "templates" / "cm.yaml").write_text(SECTIONS)
    return root


@pytest.mark.parametrize(
    ("key", "meant"),
    [
        ("controller.replicaCountt", "controller.replicaCount"),
        ("controller.image.tagg", "controller.image.tag"),
        ("controller.imagee.tag", "controller.image"),  # the first unknown part decides
        ("controller.replicaCounts", None),  # near a known name, but a template writes it
        ("controller.extra.deep", None),  # a template writes a key below it
        ("controller.nodeSelector", None),  # only the section is mentioned: may be read
        ("podLabels.team", None),  # the chart defines nothing here to be close to
    ],
)
def test_a_typo_in_a_mentioned_section_is_reported(sections, capsys, key, meant):
    code = main([str(sections), "--set", f"{key}=1", "--strict-unknown"])
    err = capsys.readouterr().err
    assert code == (0 if meant is None else 2), err
    if meant is not None:
        assert f"Unknown key '{key}' from --set[1]; did you mean '{meant}'?" in err


def test_a_near_miss_of_a_subchart_value_is_reported():
    unknown = [
        UnknownValue(path_text(path), "f", path=path)
        for path in (("db", "auth", "usernam"), ("db", "auth", "other"), ("dbb", "x"))
    ]
    defaults = [((), {}), (("db",), {"auth": {"username": "u"}})]
    left = still_unknown(unknown, {"db.auth"}, defaults)
    assert [(u.key, u.suggestion) for u in left] == [
        ("db.auth.usernam", "db.auth.username"),
        ("dbb.x", None),
    ]
