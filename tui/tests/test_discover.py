from __future__ import annotations

import os

import pytest
from helpers import make_options, plain_app, run, screen_text, settle

from valuetrace_tui.core.discover import discover_charts


def _chart(path):
    path.mkdir(parents=True)
    (path / "Chart.yaml").write_text("apiVersion: v2\nname: x\nversion: 0.1.0\n")


def test_finds_charts_nearest_first_and_skips_noise(tmp_path):
    _chart(tmp_path / "a")
    _chart(tmp_path / "deep" / "er" / "b")
    _chart(tmp_path / "node_modules" / "c")
    _chart(tmp_path / "a" / "charts" / "sub")  # inside a chart: not listed separately
    (tmp_path / ".hidden").mkdir()
    found = discover_charts([tmp_path])
    assert [p.name for p in found] == ["a", "b"]


def test_depth_and_limit(tmp_path):
    for i in range(5):
        _chart(tmp_path / f"c{i}")
    assert len(discover_charts([tmp_path], limit=3)) == 3
    _chart(tmp_path / "1" / "2" / "3" / "4" / "5" / "far")
    assert all(p.name != "far" for p in discover_charts([tmp_path], max_depth=2))


def test_missing_root_is_ignored(tmp_path):
    assert discover_charts([tmp_path / "nope"]) == []


def test_non_chart_path_lands_on_picker_with_reason(tmp_path):
    async def scenario():
        opts = make_options(chart=tmp_path, files=(), autorun=False)
        async with plain_app(opts) as (app, pilot):
            await settle(pilot, 0.6)
            assert type(app.screen).__name__ == "ProjectScreen"
            assert "not a Helm chart" in screen_text(app)

    run(scenario)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read any folder")
def test_unreadable_folder_is_not_a_chart_and_the_picker_survives_it(tmp_path, monkeypatch):
    from valuetrace_tui.core.discover import has_chart

    private = tmp_path / "someone-elses-folder"
    private.mkdir()
    private.chmod(0o000)
    monkeypatch.chdir(tmp_path)  # the picker's folder tree starts here
    try:
        assert has_chart(private) is False  # Path.is_file raised PermissionError

        async def scenario():
            opts = make_options(chart=tmp_path, files=(), autorun=False)
            async with plain_app(opts) as (app, pilot):
                await settle(pilot, 1.0)
                assert type(app.screen).__name__ == "ProjectScreen"
                assert "someone-elses-folder" in screen_text(app)
                assert app.is_running

        run(scenario)
    finally:
        private.chmod(0o700)
