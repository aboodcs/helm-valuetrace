from __future__ import annotations

import os

from valuetrace_tui.core.analysis import run_analysis
from valuetrace_tui.core.config import AnalysisRequest
from valuetrace_tui.core.engine_api import DEFAULT_SENSITIVE_PATTERNS, REDACTED, redact_value
from valuetrace_tui.core.source import load_source

SAMPLE = """\
# header comment
name: ok
credentials:
  user: admin
  password: |
    line-one-secret
    line-two-secret
  nested:
    token: abc-nested
apiKey: "quoted-secret" # trailing-secret-comment
anchors:
  base: &b shared-secret-value
  password: *b
flow: {password: inline-secret, user: bob}
list:
  - name: a
    secret: s3cr3t-list
  - plain
"""
LEAKS = [
    "line-one",
    "line-two",
    "abc-nested",
    "quoted-secret",
    "trailing-secret",
    "shared-secret",
    "inline-secret",
    "s3cr3t-list",
    "admin",
]


def sensitive(path):
    return redact_value(0, path, list(DEFAULT_SENSITIVE_PATTERNS)) == REDACTED


def test_masking_covers_block_scalars_aliases_flow_comments_and_lists(tmp_path):
    f = tmp_path / "v.yaml"
    f.write_text(SAMPLE)
    view = load_source(f, sensitive)
    for leak in LEAKS:
        assert leak not in view.text, leak
    assert "name: ok" in view.text and "user: bob" in view.text  # non-sensitive stays readable


def test_line_numbers_are_stable(tmp_path):
    f = tmp_path / "v.yaml"
    f.write_text(SAMPLE)
    view = load_source(f, sensitive)
    assert len(view.lines) == len(SAMPLE.split("\n"))
    assert view.lines[1] == "name: ok"


def test_nested_sensitive_keys_are_masked_once(tmp_path):
    f = tmp_path / "v.yaml"
    f.write_text("credentials:\n  password: x\n  token: y\n")
    text = load_source(f, sensitive).text
    assert "<redacted><redacted>" not in text and "x" not in text.replace("<redacted>", "")


def test_no_redact_shows_everything(tmp_path):
    f = tmp_path / "v.yaml"
    f.write_text(SAMPLE)
    assert "line-one-secret" in load_source(f, None).text


def test_unparsable_file_is_not_displayed_while_redacting(tmp_path):
    f = tmp_path / "bad.yaml"
    f.write_text("password: hunter2\nbroken: [\n")
    view = load_source(f, sensitive)
    assert view.error and "hunter2" not in view.text
    assert "hunter2" in load_source(f, None).text  # redaction off: raw text is shown


def test_line_to_path_mapping(demo):
    a = run_analysis(AnalysisRequest(demo / "chart", (demo / "production.yaml",)))
    view = load_source(demo / "production.yaml", a.is_sensitive)
    assert view.line_paths[0] == ("replicaCount",)
    assert view.line_paths[2] == ("image", "tag")
    assert view.line_paths[11] == ("env", 0, "name")
    assert view.line_for_path(("service", "type")) == 4


def test_engine_locations_point_at_the_displayed_line(demo):
    """The engine's recorded file:line must land on the line that holds the key."""
    a = run_analysis(AnalysisRequest(demo / "chart", (demo / "production.yaml",)))
    view = load_source(demo / "production.yaml", a.is_sensitive)
    event = next(e for e in a.trace(("image", "tag")).events if e.file.endswith("production.yaml"))
    assert view.line_paths[event.line - 1] == ("image", "tag")
    assert "tag" in view.lines[event.line - 1]


def test_stale_file_is_detected(demo, tmp_path):
    f = tmp_path / "v.yaml"
    f.write_text("a: 1\n")
    a = run_analysis(AnalysisRequest(demo / "chart", (f,)))
    layer = a.layers[-1]
    assert not load_source(f, None, layer.stamp).stale
    f.write_text("a: 1\nb: 2\n")
    os.utime(f, None)
    assert load_source(f, None, layer.stamp).stale


def test_missing_and_binary_files(tmp_path):
    assert load_source(tmp_path / "nope.yaml", None).error
    f = tmp_path / "bin.yaml"
    f.write_bytes(b"\xff\xfe\x00bad")
    assert "UTF-8" in (load_source(f, None).error or "")


def test_control_characters_are_escaped(tmp_path):
    f = tmp_path / "v.yaml"
    f.write_text('a: "\\e[31mred\\u202e"\n')
    f2 = tmp_path / "raw.yaml"
    f2.write_bytes(b"k: v \x1b[31m\n")
    assert "\x1b" not in load_source(f2, None).text
    assert "\u202e" not in load_source(f, None).text


def test_crlf_files_keep_line_numbers(tmp_path):
    f = tmp_path / "crlf.yaml"
    f.write_bytes(b"a: 1\r\npassword: secretvalue\r\nb: 2\r\n")
    view = load_source(f, sensitive)
    assert view.lines[1].startswith("password:") and "secretvalue" not in view.text
    assert view.line_paths[2] == ("b",)
