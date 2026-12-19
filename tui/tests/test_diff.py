from __future__ import annotations

from valuetrace_tui.core.analysis import strict_equal
from valuetrace_tui.core.config import AnalysisRequest
from valuetrace_tui.core.diff import comparison_presets, diff_analyses, flatten_deep


def statuses(result):
    return {e.key: e.status for e in result.entries}


def test_flatten_deep_descends_into_lists_and_keeps_empties():
    flat = flatten_deep({"a": [{"b": 1}, 2], "e": {}, "l": [], "n": None})
    assert flat == {("a", 0, "b"): 1, ("a", 1): 2, ("e",): {}, ("l",): [], ("n",): None}


def test_identical_configurations_have_no_changes(analyze, request_factory):
    a = analyze(request_factory())
    result = diff_analyses(a, analyze(request_factory()))
    assert result.counts["modified"] == result.counts["added"] == result.counts["removed"] == 0
    assert result.counts["unchanged"] > 10


def test_values_files_against_chart_defaults(analyze, request_factory):
    a = analyze(request_factory(files=("production.yaml",)))
    b = analyze(request_factory(files=()))
    st = statuses(diff_analyses(a, b))
    assert st["replicaCount"] == "modified"
    assert st["service.type"] == "modified"
    assert st["legacyMode"] == "added"  # production nulls it; defaults still have it
    assert st["env[1].name"] == "added"  # production replaces the 2-item list with 1
    assert st["image.repository"] == "unchanged"


def test_removed_keys(analyze, request_factory):
    a = analyze(request_factory(files=()))
    b = analyze(request_factory(files=("production.yaml",)))
    st = statuses(diff_analyses(a, b))
    assert st["legacyMode"] == "removed"
    assert st["env[1].value"] == "removed"


def test_file_order_diff_shows_who_wins(analyze, request_factory):
    a = analyze(request_factory(files=("staging.yaml", "production.yaml")))
    b = analyze(request_factory(files=("production.yaml", "staging.yaml")))
    result = diff_analyses(a, b)
    entry = next(e for e in result.entries if e.key == "image.tag")
    assert (entry.status, entry.a_shown, entry.b_shown) == ("modified", '"2.4.1"', '"2.3.0"')
    assert entry.a_source.endswith("production.yaml:3")
    assert entry.b_source.endswith("staging.yaml:3")


def test_type_change_is_a_modification(analyze, request_factory, tmp_path):
    f = tmp_path / "str.yaml"
    f.write_text('replicaCount: "1"\n')
    a = analyze(request_factory(files=()))
    b = analyze(AnalysisRequest(request_factory().chart, (f,)))
    entry = next(e for e in diff_analyses(a, b).entries if e.key == "replicaCount")
    assert entry.status == "modified"
    assert (entry.a_kind, entry.b_kind) == ("integer", "string")


def test_presets_reflect_configuration(request_factory):
    full = request_factory(sets=[("set", "a=1")])
    names = [n for n, _ in comparison_presets(full)]
    assert names == [
        "Chart defaults only",
        "Without the last values file",
        "Values files in reverse order",
        "Without --set options",
    ]
    assert comparison_presets(request_factory(files=(), sets=())) == []
    single = [n for n, _ in comparison_presets(request_factory(files=("staging.yaml",)))]
    assert "Values files in reverse order" not in single


def test_strict_equal_used_for_unchanged(analyze, request_factory, tmp_path):
    f = tmp_path / "f.yaml"
    f.write_text("replicaCount: 1.0\n")  # float 1.0 vs int 1: must be reported modified
    a = analyze(request_factory(files=()))
    b = analyze(AnalysisRequest(request_factory().chart, (f,)))
    assert not strict_equal(a.raw_at(("replicaCount",)), b.raw_at(("replicaCount",)))
    entry = next(e for e in diff_analyses(a, b).entries if e.key == "replicaCount")
    assert entry.status == "modified"
