"""Large charts: analysis stays fast and the tree stays lazy."""

from __future__ import annotations

import time

import pytest
from helpers import main_screen, make_options, press, run, screen_text, settle, unwrapped

from valuetrace_tui.core.analysis import run_analysis
from valuetrace_tui.core.config import AnalysisRequest
from valuetrace_tui.ui.widgets import CHUNK, ValueTree

BIG = 20000
ITEMS = 3000


@pytest.fixture(scope="module")
def big_chart(tmp_path_factory):
    d = tmp_path_factory.mktemp("big")
    (d / "Chart.yaml").write_text("apiVersion: v2\nname: big\nversion: 1.0.0\n")
    lines = ["big:"] + [f"  k{i:05d}: {i}" for i in range(BIG)]
    lines += ["items:"] + [f"  - id: {i}\n    name: item{i}" for i in range(ITEMS)]
    lines += ["deep:"] + ["  " * (i + 1) + f"l{i}:" for i in range(60)] + ["  " * 61 + "leaf: 1"]
    (d / "values.yaml").write_text("\n".join(lines) + "\n")
    (d / "override.yaml").write_text("big:\n  k00007: overridden\n  k19999: also\n")
    return d


def test_analysis_of_large_chart_is_fast(big_chart):
    start = time.monotonic()
    a = run_analysis(AnalysisRequest(big_chart, (big_chart / "override.yaml",)))
    stats = a.compute_stats()
    assert time.monotonic() - start < 30
    assert stats.overridden == 2 and a.raw_at(("big", "k00007")) == "overridden"
    assert len(a.child_segments(("big",))) == BIG


def test_tree_is_lazy_chunked_and_reveals_deep_targets(big_chart):
    async def scenario():
        opts = make_options(files=("override.yaml",), chart=big_chart)
        opts.files = (big_chart / "override.yaml",)
        async with main_screen(opts) as (app, pilot):
            await press(pilot, "t")  # nested tree view
            tree = app.screen.query_one(ValueTree)
            big = next(n for n in tree.root.children if n.data.path == ("big",))
            assert not big.children  # nothing built until expanded
            await press(pilot, "down")
            tree.move_cursor(big)
            await press(pilot, "right")
            assert len(big.children) == CHUNK + 1  # first chunk + "load more"
            more = big.children[-1]
            assert more.data.kind == "more" and f"{BIG - CHUNK} more" in str(more.label)
            tree.move_cursor(more)
            await press(pilot, "enter")
            assert len(big.children) == 2 * CHUNK + 1
            # reveal something far beyond the loaded chunks, and deep nesting
            assert tree.reveal(("big", "k19999"))
            await settle(pilot)
            assert tree.cursor_node.data.path == ("big", "k19999")
            assert tree.reveal(("items", 2999, "name"))
            deep = ("deep", *[f"l{i}" for i in range(60)], "leaf")
            assert tree.reveal(deep)
            await settle(pilot)
            assert tree.cursor_node.data.path == deep
            assert "l58.l59.leaf" in unwrapped(screen_text(app)).replace(" ", "")
            await press(pilot, "enter")
            assert app.screen.current == "sources", app.screen.current

    run(scenario)


def test_search_and_filters_on_large_chart(big_chart):
    async def scenario():
        opts = make_options(files=("override.yaml",), chart=big_chart)
        opts.files = (big_chart / "override.yaml",)
        async with main_screen(opts) as (app, pilot):
            await press(pilot, "t", "f")
            assert "Values 2, tree, overridden" in screen_text(app)
            await press(pilot, "f", "f")
            await press(pilot, "slash", "k", "1", "9", "9", "9", "9", wait=0.6)
            assert "big.k19999" in screen_text(app)

    run(scenario)


def test_flat_table_caps_rows_but_search_still_finds_everything(big_chart):
    async def scenario():
        opts = make_options(files=("override.yaml",), chart=big_chart)
        opts.files = (big_chart / "override.yaml",)
        async with main_screen(opts) as (app, pilot):
            text = screen_text(app)
            assert "Values 3000+ of" in text and "/ to narrow" in text
            await press(pilot, "slash", "k", "1", "9", "9", "9", "9", wait=0.8)
            rows = app.screen_stack[-2].query_one("#values").rows
            assert any(r.name == "big.k19999" for r in rows)

    run(scenario)
