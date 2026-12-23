"""Each status code has its own reason, and no text sends you to the command you ran (B14)."""

from __future__ import annotations

import pytest

from helm_valuetrace.rendering.contracts import RenderFailure
from helm_valuetrace.status_help import STATUS_HELP, explain_status
from helm_valuetrace.subcharts import LOCAL_DEPENDENCY_HINTS

COMMANDS = ("render-check", "impact", "diagnose", "whynot", "autopsy")


@pytest.mark.parametrize("command", COMMANDS)
def test_no_text_advises_the_command_that_prints_it(command):
    for code in STATUS_HELP:
        assert f"'helm-valuetrace {command}" not in explain_status(code, command), code


def test_every_render_failure_code_has_its_own_reason():
    missing = [
        code
        for code in sorted(RenderFailure._CODES)
        if code not in STATUS_HELP and code not in LOCAL_DEPENDENCY_HINTS
    ]
    assert missing == []


def test_resource_scope_says_what_it_means():
    text = explain_status("UNSUPPORTED_RESOURCE_SCOPE")
    assert "100,000" not in text
    assert "kind" in text and "CRD" in text


def test_unknown_codes_get_a_neutral_text():
    assert explain_status("SOMETHING_NEW") == (
        "SOMETHING_NEW\n  See the command's docs page for this code."
    )


def test_render_check_points_at_its_own_sample_lines():
    text = explain_status("RENDER_COMPARISON_INCOMPLETE", "render-check")
    assert "render-check" not in text.split("\n", 1)[1]
    assert "'Sample' lines above" in text
