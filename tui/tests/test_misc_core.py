from __future__ import annotations

import json
import os
import stat
from pathlib import Path

from valuetrace_tui.core.config import AnalysisRequest, SetOption
from valuetrace_tui.core.files import check_values_file
from valuetrace_tui.core.search import search_paths
from valuetrace_tui.core.session import MAX_RECENT, SessionStore


class TestSearch:
    def test_tokens_must_all_match(self, analyze, request_factory):
        a = analyze(request_factory())
        hits = [".".join(map(str, p)) for p in search_paths(a, "image tag")]
        assert hits == ["image.tag"]

    def test_exact_leaf_ranks_first(self, analyze, request_factory):
        a = analyze(request_factory())
        assert search_paths(a, "host")[0] == ("ingress", "host")

    def test_empty_query_lists_everything_up_to_limit(self, analyze, request_factory):
        a = analyze(request_factory())
        assert len(search_paths(a, "", limit=5)) == 5

    def test_list_items_are_searchable(self, analyze, request_factory):
        a = analyze(request_factory(files=()))
        assert ("env", 1, "name") in search_paths(a, "env[1]".replace("[1]", ""))

    def test_value_search(self, analyze, request_factory):
        a = analyze(request_factory())
        assert search_paths(a, "=loadbalancer") == [("service", "type")]
        assert search_paths(a, "=") == []

    def test_no_match(self, analyze, request_factory):
        assert search_paths(analyze(request_factory()), "zzzz-none") == []


class TestFileChecks:
    def test_valid(self, demo):
        c = check_values_file(demo / "staging.yaml", demo / "chart")
        assert c.ok and c.warning is None and "top-level" in c.message

    def test_missing(self, tmp_path):
        assert not check_values_file(tmp_path / "x.yaml").ok

    def test_directory(self, tmp_path):
        assert "Not a file" in check_values_file(tmp_path).message

    def test_invalid_yaml(self, tmp_path):
        f = tmp_path / "b.yaml"
        f.write_text("a: [")
        assert not check_values_file(f).ok

    def test_chart_yaml_warns_but_is_allowed(self, demo):
        c = check_values_file(demo / "chart" / "Chart.yaml", demo / "chart")
        assert c.ok and "metadata" in c.warning

    def test_template_file_warns(self, demo):
        c = check_values_file(demo / "chart" / "templates" / "values-dump.yaml", demo / "chart")
        assert "templates" in (c.warning or "") or not c.ok


class TestSession:
    def test_roundtrip_and_permissions(self, tmp_path, demo):
        path = tmp_path / "cfg" / "session.json"
        store = SessionStore(path)
        store.remember(demo / "chart", (demo / "staging.yaml", demo / "production.yaml"))
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        again = SessionStore(path)
        assert again.recent[0].chart == str(demo / "chart")
        assert [os.path.basename(f) for f in again.recent[0].files] == [
            "staging.yaml",
            "production.yaml",
        ]

    def test_contains_paths_only_never_set_values(self, tmp_path, demo):
        path = tmp_path / "s.json"
        store = SessionStore(path)
        store.remember(demo / "chart", (demo / "staging.yaml",))
        data = json.loads(path.read_text())
        assert set(data) == {"version", "recent", "tour_seen"}
        assert all(set(item) == {"chart", "files", "last_used"} for item in data["recent"])

    def test_request_type_cannot_leak_into_session(self):
        # the store API accepts only a chart path and file paths by construction
        import inspect

        assert list(inspect.signature(SessionStore.remember).parameters) == [
            "self",
            "chart",
            "files",
        ]

    def test_most_recent_first_and_capped(self, tmp_path):
        store = SessionStore(tmp_path / "s.json")
        for i in range(MAX_RECENT + 5):
            store.remember(tmp_path / f"c{i}", ())
        assert len(store.recent) == MAX_RECENT
        assert store.recent[0].chart.endswith(f"c{MAX_RECENT + 4}")
        store.remember(tmp_path / f"c{MAX_RECENT + 2}", ())
        assert store.recent[0].chart.endswith(f"c{MAX_RECENT + 2}")

    def test_corrupt_file_is_ignored(self, tmp_path):
        path = tmp_path / "s.json"
        path.write_text("{not json")
        assert SessionStore(path).recent == []
        path.write_text(
            json.dumps({"recent": [{"chart": 5}, "x", {"chart": "/a", "files": ["/b"]}]})
        )
        assert [r.chart for r in SessionStore(path).recent] == ["/a"]

    def test_disabled_store_touches_nothing(self, tmp_path):
        path = tmp_path / "s.json"
        store = SessionStore(path, enabled=False)
        store.remember(tmp_path, ())
        assert not path.exists()

    def test_unwritable_location_degrades_silently(self, tmp_path):
        blocker = tmp_path / "file"
        blocker.write_text("x")
        store = SessionStore(blocker / "sub" / "s.json")
        store.remember(tmp_path, ())  # must not raise
        assert store.enabled is False

    def test_clear(self, tmp_path):
        path = tmp_path / "s.json"
        SessionStore(path).remember(tmp_path, ())
        assert SessionStore.clear(path) and not path.exists()
        assert SessionStore.clear(path) is False


def test_request_to_cli_args_roundtrip(demo):
    req = AnalysisRequest(
        demo / "chart", (demo / "a.yaml",), (SetOption("set-json", "a={}"),), deny_source=("*x*",)
    )
    args = req.to_cli_args()
    assert args[0] == str(demo / "chart")
    assert args[1:3] == ["-f", str(demo / "a.yaml")]
    assert "--set-json" in args and "--deny-source" in args


def test_plain_rows_and_their_states(analyze, request_factory):
    from valuetrace_tui.core import plain

    a = analyze(request_factory(files=("staging.yaml", "local-debug.yaml")))
    by_name = {r.name: r for r in plain.rows(a)}
    assert by_name["image.tag"].state == plain.CHANGED
    assert by_name["imaage.pullPolicy"].state == plain.ADDED  # typo: not in chart defaults
    assert by_name["service.type"].state == plain.DEFAULT
    assert by_name["credentials.password"].state == plain.SECRET
    assert by_name["credentials.password"].value == "<redacted>"
    assert [r.name for r in plain.rows(a, plain.ADDED)] == ["imaage.pullPolicy"]
    assert [r.name for r in plain.rows(a, text="pullpol")] == [
        "imaage.pullPolicy",
        "image.pullPolicy",
    ]
    text = "\n".join(t for _, t in plain.why(a, ("image", "tag")))
    assert "Later files beat earlier ones, and --set beats every file." in text
    password = ("credentials", "password")
    secret = "\n".join(t for _, t in [*plain.about(a, password), *plain.why(a, password)])
    assert "Hidden, because the name looks sensitive" in secret
    assert "staging-password-123" not in secret and "change-me" not in secret


TRAP = Path(__file__).parent / "fixtures" / "trap-chart"


def _trap_analysis(analyze):
    return analyze(AnalysisRequest(TRAP, (TRAP / "over.yaml",), ()))


def test_yaml_traps_found_and_match_real_helm(analyze):
    from conftest import helm_render_values

    from valuetrace_tui.core.traps import find_traps

    a = _trap_analysis(analyze)
    found = {t.path[0]: t for t in find_traps(a)}
    assert set(found) == {"enabled", "country", "mode", "version"}  # "3" was quoted: no trap
    assert found["country"].title == "NO is read as false"
    assert found["enabled"].title == "yes is read as true"
    assert found["mode"].title == "0755 is read as 493"
    assert found["version"].title == "1.10 is read as 1.1"
    assert 'quote it: country: "NO"' in found["country"].fix
    # the claims above are true in real Helm (this is what the warnings promise)
    real = helm_render_values(TRAP, ["-f", str(TRAP / "over.yaml")])
    assert real["country"] is False and real["enabled"] is True
    assert real["mode"] == 493 and real["version"] == 1.1


def test_traps_skip_quoted_secret_and_unrelated_lines(tmp_path, analyze):
    from valuetrace_tui.core.traps import find_traps

    f = tmp_path / "v.yaml"
    f.write_text(
        'enabled: "yes"\ncountry: \'NO\'\nmode: "0755"\nversion: "1.10"\n'
        "password: yes\nname: no-way\nratio: 1.5\n"
    )
    a = analyze(AnalysisRequest(TRAP, (f,), ()))
    assert find_traps(a) == []  # quoted, secret-named, plain text, honest float


def test_problems_flag_values_and_show_the_fix(analyze):
    from valuetrace_tui.core import plain

    a = _trap_analysis(analyze)
    rows = {r.name: r for r in plain.rows(a)}
    assert rows["country"].flag == "!" and rows["replicas"].flag == "!"  # type change
    assert [r.name for r in plain.rows(a, plain.PROBLEM)] == [
        "country",
        "enabled",
        "mode",
        "replicas",
        "version",
    ]
    text = "\n".join(t for _, t in plain.about(a, ("country",)))
    assert "NO is read as false" in text and 'quote it: country: "NO"' in text


def test_session_remembers_tour_seen(tmp_path):
    path = tmp_path / "s.json"
    s = SessionStore(path)
    assert not s.tour_seen
    s.mark_tour_seen()
    assert SessionStore(path).tour_seen


def test_search_never_matches_hidden_secret_values(analyze, request_factory):
    from valuetrace_tui.core import plain

    a = analyze(request_factory(files=("staging.yaml", "production.yaml")))
    for secret in ("staging-password-123", "production-password-XYZ", "prod-token-value-987"):
        assert plain.rows(a, text=secret) == []  # you cannot probe hidden values by searching
    assert plain.rows(a, text="redacted")  # the shown form is searchable


def test_analysis_and_report_never_modify_user_files(analyze, request_factory, capsys, demo):
    import hashlib

    from valuetrace_tui import cli

    def snapshot():
        return {
            str(p): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(demo.rglob("*"))
            if p.is_file()
        }

    before = snapshot()
    analyze(request_factory(files=("staging.yaml", "local-debug.yaml")))
    cli.main(["--report", str(demo / "chart"), "-f", str(demo / "staging.yaml")])
    capsys.readouterr()
    assert snapshot() == before


def test_a_relative_path_entry_never_picks_the_helm(tmp_path, monkeypatch):
    """A file named helm inside a downloaded chart must not be run."""
    from valuetrace_tui.core import helm as helm_module

    fake = tmp_path / "helm"
    fake.write_text("#!/bin/sh\necho v4.0.0\n")
    fake.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HELM_BIN", raising=False)
    monkeypatch.setenv("PATH", ".")
    assert helm_module.find_helm() is None
    monkeypatch.setenv("PATH", str(tmp_path))
    assert helm_module.find_helm() == str(fake)
