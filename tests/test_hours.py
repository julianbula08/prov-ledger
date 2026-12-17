"""R6: hours."""

from __future__ import annotations

from datetime import date

import pytest

from prov import cli, hours
from prov.reports import private

PLAN = """
limit = 500
deadline = "2030-12-31"
warn_margin = 40

[items.Q1]
title = "Basics"
planned = 40

[items.U0]
planned = 10

[items.P1]
title = "Project"
planned = 400
"""


@pytest.fixture
def plan(store):
    hours.config_path(store).write_text(PLAN)
    return store


def test_add_and_report(plan):
    hours.add(plan, "Q1", 2.5, when="2026-11-10", note="reading", context="tty")
    hours.add(plan, "Q1", 1.5, context="tty")
    hours.add(plan, "U0", 12, context="tty")
    s = hours.summary(plan, today=date(2026, 11, 15))
    q1 = next(r for r in s["rows"] if r["id"] == "Q1")
    assert q1["logged"] == 4.0 and q1["remaining"] == 36.0
    assert s["total_logged"] == 16.0 and s["total_planned"] == 450.0
    assert s["projected"] == 16.0 + 36.0 + 0 + 400.0
    assert s["left_under_limit"] == 484.0 and s["days_left"] == 1507
    assert any("U0 is 2 h over" in w for w in s["warnings"])
    text = private.hours_report(plan, today=date(2026, 11, 15))
    assert "| Q1 | Basics | 40 | 4.0 | 36.0 | 10% |" in text
    assert "hard limit | 500" in text and "h/week" in text


def test_margin_and_limit_warnings(plan):
    hours.add(plan, "P1", 20, context="tty")
    assert hours.summary(plan)["warnings"] == []
    for _ in range(3):
        hours.add(plan, "Q1", 20, context="tty")  # 20 h over plan: projected 470 > 460
    assert any("margin is thin" in w for w in hours.summary(plan)["warnings"])
    for _ in range(3):
        hours.add(plan, "Q1", 20, context="tty")
    assert any("exceeds the limit" in w for w in hours.summary(plan)["warnings"])


def test_unknown_id_and_claude_are_refused(plan):
    with pytest.raises(ValueError, match="unknown ID"):
        hours.add(plan, "Q9", 1, context="tty")
    for context in ("claude-session", "cli", "hook"):
        with pytest.raises(ValueError, match="logged by you"):
            hours.add(plan, "Q1", 1, context=context)
    with pytest.raises(ValueError):
        hours.add(plan, "Q1", 30, context="tty")
    assert hours.logged(plan) == []


def test_suggestions_never_count_until_confirmed(plan):
    base = {"project": "proj", "session": "s1", "context": "hook"}
    plan.append("prompt", {"text": "a"}, **base)
    plan.append("tool_use", {"tool_name": "Read"}, **base)
    # rewrite timestamps is impossible (append-only), so compute from what is there
    sugg = hours.suggestions(plan)
    assert sugg == [] or sugg[0]["hours"] < 0.1  # two events a few ms apart
    assert hours.summary(plan)["total_logged"] == 0


def test_session_activity_ignores_long_gaps(plan, monkeypatch):
    stamps = iter(
        ["2026-11-15T10:00:00.000Z", "2026-11-15T10:05:00.000Z", "2026-11-15T10:09:00.000Z",
         "2026-11-15T12:00:00.000Z", "2026-11-15T12:30:00.000Z"]
    )  # fmt: skip
    with monkeypatch.context() as m:
        m.setattr("prov.store.now_iso", lambda: next(stamps))
        for _ in range(5):
            plan.append("prompt", {"text": "x"}, project="proj", session="s1", context="hook")
    sugg = hours.suggestions(plan)
    assert len(sugg) == 1 and sugg[0]["hours"] == 0.15  # 9 minutes; the long pauses are dropped
    assert hours.summary(plan)["total_logged"] == 0
    hours.add(plan, "Q1", 0.15, when=sugg[0]["date"], context="tty", source="suggestion",
              covers={"date": sugg[0]["date"], "project": "proj"})  # fmt: skip
    assert hours.suggestions(plan) == []
    assert hours.summary(plan)["total_logged"] == 0.15


def test_cli_hours(plan, capsys, monkeypatch):
    with pytest.raises(SystemExit, match="hours refused"):
        cli.main(["hours", "add", "Q1", "2"])  # no terminal: a script, not a person
    monkeypatch.setattr("prov.store.os.isatty", lambda fd: True)
    assert cli.main(["hours", "add", "Q1", "2", "--note", "n"]) == 0
    assert cli.main(["hours", "report"]) == 0
    assert "Burn vs. plan" in capsys.readouterr().out
    monkeypatch.setenv("CLAUDECODE", "1")
    with pytest.raises(SystemExit, match="hours refused"):
        cli.main(["hours", "add", "Q1", "2"])
    assert len(hours.logged(plan)) == 1


def test_init_creates_editable_plan(store):
    assert hours.init_config(store) and not hours.init_config(store)
    cfg = hours.load_config(store)
    assert cfg["limit"] == 500 and "reading" in cfg["items"] and "writing" in cfg["items"]
