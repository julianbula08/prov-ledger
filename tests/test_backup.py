"""R8 backup and R9 integrity beyond the hash chain."""

from __future__ import annotations

import subprocess
import time

import pytest

from prov import backup, cli, decisions, hook
from prov.verify import verify

from .conftest import git


@pytest.fixture
def remote(tmp_path):
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    return bare


def test_backup_round_trip(store, remote, tmp_path):
    store.append("evidence", {"summary": "first"})
    msgs = backup.backup(store, remote=str(remote))
    assert any("pushed to" in m for m in msgs)
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True)
    assert (clone / "log").is_dir() and not (clone / "state").exists()
    from prov.store import Store

    restored = Store(clone)
    assert verify(restored).ok
    assert [e["type"] for e in restored.entries()] == ["evidence", "backup"]
    assert store.read_state("meta")["last_backup"] > time.time() - 60

    store.append("evidence", {"summary": "second"})
    backup.backup(store)
    assert git(store.root, "rev-list", "--count", "HEAD", "--") == "2"


def test_backup_without_remote_is_not_counted(store):
    store.append("evidence", {"summary": "x"})
    msgs = backup.backup(store)
    assert any("NOT pushed" in m for m in msgs)
    assert "last_backup" not in store.read_state("meta")
    assert "never been backed up" in hook.reminders(store)


def test_reminder_after_seven_days(store):
    store.write_state("meta", {"last_backup": time.time() - 8 * 86400})
    assert "8 days ago" in hook.reminders(store)
    store.write_state("meta", {"last_backup": time.time() - 2 * 86400})
    assert hook.reminders(store) is None
    store.write_state("meta", {"last_backup": time.time(), "pending_drafts": 2})
    assert "2 decision draft(s)" in hook.reminders(store)


def test_rewriting_backed_up_history_is_detected(store, capsys):
    """A complete, self-consistent rewrite passes the chain check but not the backup check."""
    store.append("evidence", {"summary": "honest"})
    backup.backup(store, push=False)
    assert cli.main(["verify"]) == 0
    log = store._log_files()[0]
    log.unlink()
    (store.root / "HEAD").unlink()
    store.append("evidence", {"summary": "rewritten"})
    assert verify(store).ok  # the forged chain is internally consistent
    assert cli.main(["verify"]) == 1
    assert "already backed up have changed" in capsys.readouterr().out


def test_changed_object_after_backup_is_detected(store):
    digest = store.put_object(b"data")
    store.append("prompt", {"payload": digest})
    backup.backup(store, push=False)
    (store.objects_dir / digest[:2] / digest[2:]).unlink()
    assert any("objects/" in p for p in backup.check_against_last_commit(store))


def test_amend_supersedes_and_keeps_original(store):
    e = decisions.add_evidence(store, kind="note", summary="tpyo")
    new = backup.amend(store, e["id"][-8:], {"summary": "typo fixed"}, "tty")
    assert new["supersedes"] == e["id"]
    assert [x["body"]["summary"] for x in store.effective({"evidence"})] == ["typo fixed"]
    assert len(list(store.entries())) == 2 and verify(store).ok
    with pytest.raises(ValueError, match="already superseded"):
        backup.amend(store, e["id"], {"summary": "again"}, "tty")
    with pytest.raises(ValueError, match="unknown field"):
        backup.amend(store, new["id"], {"nope": 1}, "tty")


def test_recorded_facts_cannot_be_amended(store):
    p = store.append("prompt", {"text": "what I really asked"}, context="hook")
    with pytest.raises(ValueError, match="recorded facts"):
        backup.amend(store, p["id"], {"text": "something nicer"}, "tty")


def test_claude_cannot_amend_a_decision(store):
    decisions.add_draft(store, {"title": "t", "proposed_by": "claude"}, None, None)
    keys = iter("y")
    decisions.confirm_loop(store, key=lambda: next(keys), out=lambda s: None)
    d = decisions.confirmed(store)[0]
    with pytest.raises(ValueError, match="only be amended by you"):
        backup.amend(store, d["id"], {"proposed_by": "me"}, "claude-session")
    fixed = backup.amend(store, d["id"], {"proposed_by": "both"}, "tty")
    assert fixed["body"]["proposed_by"] == "both"
    with pytest.raises(ValueError):
        backup.amend(store, fixed["id"], {"proposed_by": "nobody"}, "tty")


def test_no_command_deletes_entries():
    """The CLI has no delete/remove/edit-in-place command."""
    names = set(cli.build_parser()._subparsers._group_actions[0].choices)
    assert not names & {"delete", "remove", "rm", "edit", "reset", "prune", "gc"}


# ---- cases found by the independent review ----


def test_backup_refuses_to_launder_a_rewrite(store, capsys):
    store.append("evidence", {"summary": "honest"})
    backup.backup(store, push=False)
    store._log_files()[0].unlink()
    (store.root / "HEAD").unlink()
    store.append("evidence", {"summary": "rewritten"})
    with pytest.raises(SystemExit, match="refused"):
        backup.backup(store, push=False)
    assert cli.main(["verify"]) == 1
    # even if someone forces it (or commits by hand), the history keeps the evidence
    backup.backup(store, push=False, accept_changed_history=True)
    assert cli.main(["verify"]) == 1
    assert "lines of an earlier backup were changed" in capsys.readouterr().out


def test_truncated_tail_is_detected_via_head_file(store):
    for i in range(4):
        store.append("evidence", {"n": i})
    log = store._log_files()[0]
    lines = log.read_text().splitlines(keepends=True)
    log.write_text("".join(lines[:2]))
    rep = verify(store)
    assert any("newest entries were removed" in p for p in rep.problems)


def test_truncated_tail_is_detected_via_commit_anchor(store, repo):
    from prov import install

    install.init_project(store, str(repo), "proj", claude_md=False)
    (repo / "a.py").write_text("a = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "c")
    assert verify(store).anchors == 1 and verify(store).ok
    # remove the tail and repair HEAD so the chain itself looks fine
    log = store._log_files()[0]
    lines = log.read_text().splitlines(keepends=True)
    log.write_text("".join(lines[:1]))
    (store.root / "HEAD").unlink()
    store.append("evidence", {"summary": "something else instead"})
    rep = verify(store)
    assert any("no longer in the log" in p for p in rep.problems)


def test_tampered_cache_is_dropped_and_reports_ignore_it(store, repo):
    import json

    from prov import install
    from prov.attribution import Attribution, tree_report

    from .test_attribution import Sim

    install.init_project(store, str(repo), "proj", claude_md=False)
    sim = Sim(store, repo)
    sim.prompt()
    sim.claude("m.py", "a = 1\n")
    sim.stop()
    assert sim.labels("m.py") == ["claude"]  # this also writes the cache
    cache = store.state_dir / "attr-proj.json"
    data = json.loads(cache.read_text())
    data["labels"] = {k: [[1, n] for _, n in v] for k, v in data["labels"].items()}  # all human
    cache.write_text(json.dumps(data))
    tree = git(repo, "rev-parse", "refs/prov/last")
    files = tree_report(Attribution.load(store, "proj"), str(repo), tree, ["m.py"])
    assert files[0]["labels"] == ["claude"]  # reports replay the log
    rep = verify(store)
    assert any("attribution cache disagreed" in w for w in rep.warnings)
    assert not cache.exists()


def test_claude_commands_touching_human_only_actions_are_flagged(store):
    cmd = 'env -u CLAUDECODE script -qec "prov confirm" /dev/null'
    store.append("tool_use", {"tool_name": "Bash", "command": cmd}, session="s1", context="hook")
    store.append("tool_use", {"tool_name": "Bash", "command": "prov status"}, context="hook")
    rep = verify(store)
    hits = [w for w in rep.warnings if "human-only" in w]
    assert len(hits) == 1 and "prov confirm" in hits[0]


def test_amend_validates_and_runs_are_not_amendable(store):
    from prov import hours

    hours.config_path(store).write_text("[items.Q1]\nplanned = 10\n")
    h = hours.add(store, "Q1", 2, context="tty")
    for change in ({"hours": "lots"}, {"id": "NOPE"}, {"hours": 99}, {"date": "yesterday"}):
        with pytest.raises(ValueError):
            backup.amend(store, h["id"], change, "tty")
    assert backup.amend(store, h["id"], {"hours": 3}, "tty")["body"]["hours"] == 3
    r = store.append("run", {"exit_code": 1, "commit": "abc"}, context="claude-session")
    with pytest.raises(ValueError, match="recorded facts"):
        backup.amend(store, r["id"], {"exit_code": 0}, "tty")


def test_claude_cannot_preset_public(store, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    decisions.add_draft(store, {"title": "t", "public": True}, None, None)
    assert decisions.pending(store)[0]["body"]["public"] is False


def test_injected_transcript_file_is_ignored(store, tmp_path):
    from prov import transcripts

    src = tmp_path / "s.jsonl"
    src.write_text('{"a":1}\n')
    transcripts.sync_file(store, "proj", "s", src, "main")
    forged = store.transcripts_dir / "proj" / "s" / "main.g2.0001.jsonl"
    forged.write_text('{"a":"forged"}\n')
    assert transcripts.read_transcript(store, "proj", "s") == [{"a": 1}]


def test_interrupted_spool_drain_does_not_chain_twice(store):
    import json

    a = store.append("evidence", {"n": 1})
    # as if the process died after chaining the entry but before removing the marker
    partial = {k: v for k, v in a.items() if k not in ("prev", "hash")}
    (store.spool_dir / f"{a['id']}.chaining").write_text(json.dumps(partial))
    # and one that never reached the log
    lost = {**partial, "id": "0" * 19, "body": {"n": 2}}
    (store.spool_dir / f"{lost['id']}.chaining").write_text(json.dumps(lost))
    store.append("evidence", {"n": 3})
    assert [e["body"]["n"] for e in store.entries()] == [1, 2, 3]
    assert verify(store).ok and not list(store.spool_dir.iterdir())
