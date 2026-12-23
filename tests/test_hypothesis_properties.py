"""Property-based checks with Hypothesis (fixed seed, raised example counts).

Hypothesis is a test-only tool declared in the ``dev`` extra; without it this
module is skipped. Every test pins ``@seed`` and disables the example
database so a run is reproducible; Hypothesis's own caches (Unicode data,
source constants) go to a temporary home removed at exit, not the checkout.
"""

from __future__ import annotations

import atexit
import io
import json
import re
import shutil
import tarfile
import tempfile
from pathlib import Path

import pytest
import yaml

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import HealthCheck, given, seed, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402
from hypothesis.configuration import set_hypothesis_home_dir  # noqa: E402

_HYPOTHESIS_HOME = tempfile.mkdtemp(prefix="valuetrace-hypothesis-")
atexit.register(shutil.rmtree, _HYPOTHESIS_HOME, ignore_errors=True)
set_hypothesis_home_dir(_HYPOTHESIS_HOME)

from helm_valuetrace.core import ChartError, ValueTraceError, trace_values  # noqa: E402
from helm_valuetrace.diff import compare_traces  # noqa: E402
from helm_valuetrace.models import canonical_path_text  # noqa: E402
from helm_valuetrace.parsers.chart_loader import TgzChartLoader  # noqa: E402
from helm_valuetrace.parsers.set_parser import (  # noqa: E402
    _parse_key_path,
    parse_all_set_arguments,
    parse_set,
    parse_set_json,
    parse_set_literal,
    parse_set_string,
)
from helm_valuetrace.parsers.yaml_loader import load_values_file  # noqa: E402

SEED = 20261211


def _settings(examples: int) -> settings:
    return settings(
        max_examples=examples,
        deadline=None,
        database=None,
        suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
    )


# Strings PyYAML's dumper leaves unquoted although Helm's YAML 1.1 rules read
# them as non-strings: booleans such as ``N``/``y``/``off`` and exponent floats
# without a dot such as ``0E0`` (helm template 3.21.4 and 4.3.0: ``a: N`` is
# false, key ``0E0`` becomes "0"). ValueTrace reads them exactly like Helm as
# values, and as keys turns them into the same strings Helm does (covered in
# test_helm_dependency_oracle.py). The writer below quotes them, so the property
# covers them as the strings they are.
YAML11_NON_STRING_PLAIN = re.compile(
    r"^(y|Y|yes|Yes|YES|n|N|no|No|NO|on|On|ON|off|Off|OFF)$"
    r"|^[-+]?(\.[0-9]+|[0-9]+(\.[0-9]*)?)([eE][-+]?[0-9]+)?$"
)


class _Helm11Dumper(yaml.SafeDumper):
    pass


def _represent_str(dumper: yaml.SafeDumper, value: str) -> yaml.Node:
    style = "'" if YAML11_NON_STRING_PLAIN.match(value) else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_Helm11Dumper.add_representer(str, _represent_str)

keys = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00"),
    min_size=1,
    max_size=12,
)
scalars = st.one_of(
    st.none(),
    st.booleans(),
    # Beyond 2**53 Helm's JSON layer rounds integers to floats, and so does the
    # loader (with a warning); tests/test_large_integers.py compares that with Helm.
    st.integers(min_value=-(2**53), max_value=2**53),
    st.floats(allow_nan=False, allow_infinity=False),
    st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=20),
)
trees = st.recursive(
    scalars,
    lambda children: st.one_of(
        st.lists(children, max_size=4), st.dictionaries(keys, children, max_size=4)
    ),
    max_leaves=25,
)
documents = st.dictionaries(keys, trees, max_size=6)


def _write(text: str | bytes) -> Path:
    handle = tempfile.NamedTemporaryFile(suffix=".yaml", delete=False)  # noqa: SIM115
    with handle:
        handle.write(text.encode("utf-8", "surrogatepass") if isinstance(text, str) else text)
    return Path(handle.name)


@seed(SEED)
@_settings(1500)
@given(st.one_of(st.text(max_size=300), st.binary(max_size=300)))
def test_yaml_loader_raises_only_value_trace_error_on_arbitrary_input(raw):
    path = _write(raw)
    try:
        values, _lines, _cols = load_values_file(path)
    except ValueTraceError:
        return
    finally:
        path.unlink()
    assert isinstance(values, dict)
    assert all(isinstance(key, str) for key in values)
    json.dumps(values)  # JSON-compatible by contract


@seed(SEED)
@_settings(600)
@given(documents)
def test_yaml_loader_round_trips_json_compatible_trees(document):
    # Escaped output: with allow_unicode PyYAML writes U+0085 raw, which YAML
    # folds to a space, so PyYAML itself cannot read that dump back.
    path = _write(yaml.dump(document, Dumper=_Helm11Dumper))
    try:
        values, _lines, _cols = load_values_file(path)
    finally:
        path.unlink()
    assert values == document


hostile_set_text = st.text(
    alphabet=st.sampled_from([*"ab09.,=[]{}\\ \"'-+:\n\t", "١", "²", "雪"])  # noqa: RUF001
    | st.characters(),
    max_size=60,
)


@seed(SEED)
@_settings(2000)
@given(hostile_set_text)
def test_set_parsers_raise_only_value_trace_error_and_are_deterministic(raw):
    for parser in (parse_set, parse_set_json, parse_set_literal, parse_set_string):
        try:
            first = parser([raw])
        except ValueTraceError:
            continue
        second = parser([raw])
        assert [(x.path, x.value) for x in first] == [(x.path, x.value) for x in second]


path_segments = st.lists(
    st.one_of(
        st.text(alphabet=st.characters(blacklist_categories=("Cs",)), min_size=1, max_size=8),
        st.integers(min_value=0, max_value=999),
    ),
    min_size=1,
    max_size=6,
).filter(lambda path: isinstance(path[0], str))


@seed(SEED)
@_settings(2000)
@given(path_segments)
def test_canonical_path_text_parses_back_to_the_same_path(path):
    text = canonical_path_text(tuple(path))
    assert _parse_key_path(text) == tuple(path)


def _resolved(values):
    return trace_values(
        values, "values.yaml", {}, [], extra_set_entries=parse_all_set_arguments(set_args=[])
    )


@seed(SEED)
@_settings(400)
@given(documents, documents)
def test_diff_is_empty_for_itself_and_path_symmetric(left, right):
    try:
        before, after = _resolved(left), _resolved(right)
    except ValueTraceError:
        return
    assert compare_traces(before, before).entries == ()
    forward = {entry.path for entry in compare_traces(before, after).entries}
    backward = {entry.path for entry in compare_traces(after, before).entries}
    assert forward == backward


canaries = st.from_regex(r"\ACANARY[A-Za-z0-9]{12,24}\Z")


@seed(SEED)
@_settings(400)
@given(canaries, canaries, documents)
def test_secret_values_never_appear_in_diff_output(old, new, extra):
    before = _resolved({**extra, "password": old, "nested": {"apiToken": old}})
    after = _resolved({**extra, "password": new, "nested": {"apiToken": new}})
    result = compare_traces(before, after)
    exposed = repr(result) + json.dumps(result.to_dict(), default=str)
    assert old not in exposed and new not in exposed


member_names = st.one_of(
    st.text(alphabet=st.sampled_from(list("ab./\\")), min_size=1, max_size=20),
    st.sampled_from(["../evil", "/abs", "chart/../../x", "chart/./ok", "./../y", "chart//z"]),
)


@seed(SEED)
@_settings(500)
@given(st.lists(member_names, min_size=1, max_size=6))
def test_archive_member_names_never_escape_extraction(names):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, data in (
            ("chart/Chart.yaml", b"apiVersion: v2\nname: c\nversion: 0.1.0\n"),
            *((name, b"x: 1\n") for name in names),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    with tempfile.TemporaryDirectory() as scratch:
        archive = Path(scratch) / "in" / "chart.tgz"
        archive.parent.mkdir()
        archive.write_bytes(buffer.getvalue())
        before = sorted(p.relative_to(scratch) for p in Path(scratch).rglob("*"))
        try:
            with TgzChartLoader(archive) as chart_dir:
                root = Path(chart_dir).resolve().parents[0]
                for item in root.rglob("*"):
                    assert item.resolve().is_relative_to(root)
        except (ChartError, ValueTraceError):
            pass
        # Nothing was written next to (or above) the archive.
        assert sorted(p.relative_to(scratch) for p in Path(scratch).rglob("*")) == before
