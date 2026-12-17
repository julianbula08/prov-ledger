"""R7 private reports and R10 multi-project slices."""

from __future__ import annotations

import subprocess

import pytest

from prov import cli, decisions, hours, install
from prov.reports import private

from .conftest import git
from .test_attribution import Sim


@pytest.fixture
def two(store, tmp_path, monkeypatch):
    sims = {}
    for name in ("alpha", "beta"):
        repo = tmp_path / name
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        install.init_project(store, str(repo), name, claude_md=False)
        sim = Sim(store, repo, session=f"session-{name}")
        # Sim uses the project name "proj"; bind the real one
        import prov.snapshot as snap

        def obs(kind, _sim=sim, _name=name, **kw):
            _sim.t += 1
            return snap.observe(store, _name, str(_sim.repo), kind, session=_sim.session,
                                now=_sim.t, **kw)  # fmt: skip

        sim.obs = obs
        sims[name] = sim
    a, b = sims["alpha"], sims["beta"]
    store.append("session_start", {"model": "claude-x", "source": "startup"}, project="alpha",
                 session=a.session, context="hook")  # fmt: skip
    a.prompt()
    store.append("prompt", {"text": "write the core", "chars": 14}, project="alpha",
                 session=a.session, context="hook")  # fmt: skip
    a.claude("core/graph.py", "def select(g):\n    return sorted(g)\n")
    a.claude("other.py", "x = 1\n")
    a.stop()
    a.human(
        "core/graph.py", "def select(g):\n    return sorted(g)\n\n\ndef mine(g):\n    return g\n"
    )
    git(a.repo, "add", "-A")
    git(a.repo, "commit", "-q", "-m", "core work")
    b.human("lib.py", "def helper():\n    return 1\n")
    git(b.repo, "add", "-A")
    git(b.repo, "commit", "-q", "-m", "lib")

    decisions.add_draft(store, {"title": "Sort candidates", "proposed_by": "me", "decided_by": "me",
                                "rationale": "deterministic", "tags": ["paper"]}, "alpha", a.session)  # fmt: skip
    decisions.add_draft(store, {"title": "Unrelated", "tags": ["other"]}, "alpha", a.session)
    decisions.add_draft(store, {"title": "Still a draft", "tags": ["paper"]}, "alpha", a.session)
    keys = iter("yys")
    decisions.confirm_loop(store, key=lambda: next(keys), out=lambda s: None)
    decisions.add_evidence(store, kind="derivation", summary="Bound on paper", me="all of it",
                           tags=["paper"], project="alpha")  # fmt: skip
    store.append("review", {"verdict": "ok"}, project="beta")
    (store.config_dir / "slices.toml").write_text(
        '[slices.paper]\ntitle = "Paper part"\nprojects = ["alpha", "beta"]\n'
        'paths = ["core/", "lib.py"]\ndecision_tags = ["paper"]\nevidence_tags = ["paper"]\n'
        '\n[slices.fn]\nprojects = ["alpha"]\nfunctions = ["core/graph.py:mine"]\n'
    )
    monkeypatch.chdir(a.repo)
    return store, a, b


def test_slice_report_spans_projects(two):
    store, a, b = two
    text = private.slice_report(store, "paper")
    assert "# Slice report: Paper part" in text
    assert "`core/graph.py`" in text and "`lib.py`" in text and "other.py" not in text
    # 2 Claude lines, 2 + 2 of mine
    assert "| Claude | 2 | 33.3% |" in text and "| me | 4 | 66.7% |" in text
    assert "| `core/graph.py` | select | function | Claude |" in text
    assert "| `core/graph.py` | mine | function | me |" in text
    assert "Sort candidates" in text and "Unrelated" not in text
    assert "Still a draft" not in text and "1 unconfirmed draft(s) are not counted" in text
    assert "| me | me | 1 |" in text
    assert "Bound on paper" in text and "all of it" in text
    assert "core work" in text and "session-" in text and "claude-x" in text
    assert "## Integrity" in text and "check currently passes" in text


def test_function_slice_counts_only_those_functions(two):
    store, *_ = two
    text = private.slice_report(store, "fn")
    assert "| me | 2 | 100.0% |" in text and "| Claude |" not in text.split("### Files")[0]


def test_appendix_is_scrubbed_but_keeps_decisions(two, tmp_path):
    store, a, _ = two
    decisions.add_evidence(store, kind="chat", summary="Idea chat", project="alpha",
                           link="https://claude.ai/chat/abc", path=None, tags=["paper"],
                           claude=f"explained it; file at {tmp_path}/notes.md")  # fmt: skip
    text = private.appendix(store, "paper")
    assert "# Appendix: Use of AI (Paper part)" in text
    assert "I wrote 1 prompts" in text and "claude-x" in text
    assert "Sort candidates" in text and "https://claude.ai/chat/abc" in text
    assert str(tmp_path) not in text and "[path]" in text


def test_session_report(two):
    store, a, _ = two
    text = private.session_report(store, a.session[:9])
    assert "write the core" in text and "`core/graph.py`" in text
    assert "DRAFT (unconfirmed)" in text
    assert "core work" not in text  # committed after the turn ended, so not part of the session


def test_cli_reports_and_default_project_slice(two, tmp_path, capsys):
    store, a, _ = two
    out = tmp_path / "slice.md"
    assert cli.main(["report", "slice", "paper", "-o", str(out)]) == 0
    assert "Paper part" in out.read_text()
    assert cli.main(["report", "appendix"]) == 0  # no slice name: the project of this directory
    assert "Project alpha" in capsys.readouterr().out
    assert cli.main(["report", "session"]) == 0
    hours.init_config(store)
    assert cli.main(["report", "hours"]) == 0
    with pytest.raises(SystemExit, match="no slice"):
        cli.main(["report", "slice", "nope"])
    assert cli.main(["attr", "--functions"]) == 0
    assert cli.main(["ai-line", "--rev", "HEAD"]) == 0
    assert "AI-Use: 5 lines: 60% Claude, 40% me" in capsys.readouterr().out


def test_record_growth_types_via_cli(two, capsys):
    store, *_ = two
    assert cli.main(["record", "loop_iteration", "--json", '{"iteration": 3, "kept": false}']) == 0
    e = store.effective({"loop_iteration"})[-1]
    assert e["body"] == {"iteration": 3, "kept": False} and e["project"] == "alpha"
