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


@pytest.fixture
def amended(store):
    """An hours entry that counts, and a wrong one that was amended once."""
    from prov import hours

    hours.config_path(store).write_text("[items.Q1]\nplanned = 10\n")
    hours.add(store, "Q1", 4, note="good", context="tty")
    old = hours.add(store, "Q1", 2.5, note="wrong", context="tty")
    return store, old, backup.amend(store, old["id"], {"hours": 0.5}, "tty")


def log_bytes(store):
    return b"".join(p.read_bytes() for p in store._log_files())


@pytest.mark.parametrize("version", ["original", "amend"])
def test_void_excludes_the_entry_and_keeps_its_history(amended, version):
    from prov import hours
    from prov.reports import private

    store, old, new = amended
    before = log_bytes(store)
    assert hours.summary(store)["total_logged"] == 4.5
    ref = old if version == "original" else new
    event = backup.void(store, ref["id"][-8:], " logged by mistake ", "tty")
    assert event["ts"] and event["supersedes"] == new["id"]
    assert event["body"] == {
        "kind": "voided", "entry_id": ref["id"], "reason": "logged by mistake"
    }  # fmt: skip
    assert hours.summary(store)["total_logged"] == 4
    report = private.hours_report(store)
    assert "good" in report and "wrong" not in report
    after = log_bytes(store)
    assert after.startswith(before) and after.count(b"\n") == before.count(b"\n") + 1
    assert set(store.voided()) == {old["id"], new["id"]}
    assert verify(store).ok


def test_refused_voids_change_nothing(amended):
    store, old, new = amended
    prompt = store.append("prompt", {"text": "x"}, context="hook")

    def refused(ref, reason, context, match, error=ValueError):
        before = log_bytes(store)
        with pytest.raises(error, match=match):
            backup.void(store, ref, reason, context)
        assert log_bytes(store) == before

    refused("ffffffff", "r", "tty", "no entry matches", KeyError)
    refused(old["id"], "  ", "tty", "reason is required")
    refused(prompt["id"], "r", "tty", "cannot be voided")
    for context in ("claude-session", "cli"):
        refused(old["id"], "r", context, "only be voided by you")
    event = backup.void(store, old["id"], "first", "tty")
    refused(old["id"], "again", "tty", "already voided.*first")
    refused(new["id"], "again", "tty", "already voided.*first")
    refused(event["id"], "undo", "tty", "cannot be voided")
    before = log_bytes(store)
    for entry in (old, new):
        with pytest.raises(ValueError, match="was voided"):
            backup.amend(store, entry["id"], {"hours": 1}, "tty")
    assert log_bytes(store) == before


def test_cli_void(amended, capsys, monkeypatch):
    from prov import cli

    store, old, new = amended
    ref = old["id"][-8:]
    before = log_bytes(store)
    with pytest.raises(SystemExit) as exc:
        cli.main(["void", ref])
    assert exc.value.code == 2 and "--reason" in capsys.readouterr().err
    with pytest.raises(SystemExit, match="void refused: .*terminal"):
        cli.main(["void", ref, "--reason", "r"])  # no terminal: a script, not a person
    monkeypatch.setattr("prov.store.os.isatty", lambda fd: True)
    with pytest.raises(SystemExit, match="void refused: no entry matches"):
        cli.main(["void", "ffffffff", "--reason", "r"])
    assert log_bytes(store) == before
    assert cli.main(["void", ref, "--reason", "logged\nby mistake"]) == 0
    with pytest.raises(SystemExit, match="void refused: already voided"):
        cli.main(["void", ref, "--reason", "r"])
    capsys.readouterr()
    assert cli.main(["log", "--type", "hours"]) == 0
    good, *wrong = capsys.readouterr().out.splitlines()
    assert "VOIDED" not in good
    assert len(wrong) == 2 and all(w.endswith("VOIDED: logged by mistake") for w in wrong)


def test_voided_suggestion_is_offered_again(store, monkeypatch):
    from prov import hours

    activity = {("2026-11-15", "proj"): {"seconds": 3600.0, "sessions": {"s1"}}}
    monkeypatch.setattr(hours, "session_activity", lambda store: activity)
    covers = {"date": "2026-11-15", "project": "proj"}
    entry = hours.add(store, "Q1", 1, context="tty", covers=covers)
    assert hours.suggestions(store) == []
    backup.void(store, entry["id"], "wrong ID", "tty")
    assert len(hours.suggestions(store)) == 1


def test_log_written_before_void_existed_still_loads(store):
    """Literal lines in the format of 1.0.0, not written by the code under test."""
    import json

    from prov import hours
    from prov.store import GENESIS, entry_hash

    prev, lines = GENESIS, []
    body = {"id": "Q1", "date": "2026-11-15", "note": "", "source": "manual", "covers": None}
    for eid, amount, old in (("a" * 19, 2.5, None), ("b" * 19, 1.5, "a" * 19), ("c" * 19, 3, None)):
        e = {"v": 1, "id": eid, "ts": "2026-11-15T10:00:00.000Z", "type": "hours", "project": None,
             "session": None, "context": "tty", "body": {**body, "hours": amount},
             "supersedes": old, "prev": prev}  # fmt: skip
        e["hash"] = prev = entry_hash(e)
        lines.append(json.dumps(e) + "\n")
    (store.log_dir / "2026-11.jsonl").write_text("".join(lines))
    assert hours.summary(store)["total_logged"] == 4.5 and store.voided() == {}
    backup.void(store, "a" * 19, "wrong", "tty")
    assert hours.summary(store)["total_logged"] == 3
    assert not [p for p in verify(store).problems if "HEAD" not in p]


def test_voided_decision_is_not_reported_as_confirmed(store):
    from prov.reports import private

    store.append("session_start", {}, project="proj", session="s1", context="hook")
    decisions.add_draft(store, {"title": "t", "proposed_by": "claude"}, "proj", "s1")
    keys = iter("y")
    decisions.confirm_loop(store, key=lambda: next(keys), out=lambda s: None)
    assert "confirmed |" in private.session_report(store, "s1")
    backup.void(store, decisions.confirmed(store)[0]["id"], "wrong", "tty")
    report = private.session_report(store, "s1")
    assert "VOIDED |" in report and "confirmed |" not in report
    assert decisions.confirmed(store) == [] and decisions.pending(store) == []


def test_void_and_amend_see_entries_parked_in_the_spool(amended):
    from prov import hours

    store, old, new = amended
    body = {**new["body"], "hours": 3}
    with store.lock():  # an amend by 1.0.0 that was parked while the log was busy
        parked = store.append("hours", body, context="tty", supersedes=new["id"], lock_timeout=0)
    assert parked["spooled"]
    with pytest.raises(ValueError, match="already superseded"):
        backup.amend(store, new["id"], {"hours": 1}, "tty")
    with store.lock():
        body = {**body, "hours": 2}
        last = store.append("hours", body, context="tty", supersedes=parked["id"], lock_timeout=0)
    assert backup.void(store, old["id"], "wrong", "tty")["supersedes"] == last["id"]
    assert hours.summary(store)["total_logged"] == 4
    assert {old["id"], new["id"], parked["id"], last["id"]} == set(store.voided())


def test_void_and_amend_fail_while_the_log_is_busy(amended):
    store, old, new = amended
    before = log_bytes(store)
    store.lock_timeout = 0
    with store.lock():
        with pytest.raises(ValueError, match="busy; nothing was changed"):
            backup.void(store, old["id"], "wrong", "tty")
        with pytest.raises(ValueError, match="busy; nothing was changed"):
            backup.amend(store, new["id"], {"hours": 1}, "tty")
    assert log_bytes(store) == before and not list(store.spool_dir.iterdir())


def test_void_refuses_a_forked_history_and_an_empty_id(amended):
    from prov import hours

    store, old, new = amended
    with pytest.raises(KeyError, match="id is required"):
        backup.void(store, "", "wrong", "tty")
    fork = store.append("hours", {**old["body"], "hours": 1}, context="tty", supersedes=old["id"])
    before = log_bytes(store)
    with pytest.raises(ValueError, match="several current versions") as exc:
        backup.void(store, old["id"], "wrong", "tty")
    assert new["id"][-8:] in str(exc.value) and fork["id"][-8:] in str(exc.value)
    assert log_bytes(store) == before
    for version in (new, fork):
        backup.void(store, version["id"], "wrong", "tty")
    assert hours.summary(store)["total_logged"] == 4
