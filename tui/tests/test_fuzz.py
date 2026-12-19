"""Property tests for what the terminal app reads from outside: rendered manifests and text.

The engine's own parsers have theirs in tests/test_hypothesis_properties.py.
"""

from __future__ import annotations

import unicodedata

import pytest

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from valuetrace_tui.core import usage  # noqa: E402
from valuetrace_tui.ui.text import safe  # noqa: E402

UNSAFE = {"Cc", "Cf", "Cs", "Zl", "Zp"}
yaml_like = st.text(
    alphabet=st.sampled_from(list("ab:-[]{}&*!|>'\"#%@`,?\n\t =0123456789vtzVTZ")), max_size=400
)
markers = st.integers(min_value=0, max_value=99_999).map(lambda n: f"vtz{n:05d}z")


@settings(max_examples=300, deadline=None)
@given(st.one_of(yaml_like, st.text(max_size=400)))
def test_any_rendered_text_is_read_without_an_error(manifest):
    docs = usage._parse(manifest)
    hits = usage._scan(docs)
    assert all(isinstance(n, int) and n >= 0 for n in hits)


@settings(max_examples=200, deadline=None)
@given(markers, st.text(max_size=40), st.text(max_size=40))
def test_a_marker_is_found_wherever_it_sits_in_a_text(marker, before, after):
    manifest = "kind: ConfigMap\ndata:\n  k: " + repr(before + marker + after) + "\n"
    found = usage._scan(usage._parse(manifest))
    assert int(marker[3:8]) in found


@settings(max_examples=300, deadline=None)
@given(st.text(max_size=200))
def test_base64_reading_never_fails(text):
    decoded = usage._b64_text(text)
    assert decoded is None or isinstance(decoded, str)


@settings(max_examples=500, deadline=None)
@given(st.text(max_size=200))
def test_text_shown_on_screen_has_no_control_characters(text):
    shown = safe(text)
    assert not any(unicodedata.category(ch) in UNSAFE for ch in shown)
    if not any(unicodedata.category(ch) in UNSAFE for ch in text):
        assert shown == text
