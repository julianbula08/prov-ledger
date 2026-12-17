"""R3 and R4: drafts count only once a person confirms them."""

from __future__ import annotations

import pytest

from prov import cli, decisions
from prov.verify import verify

DRAFT = {
    "type": "decision",
    "title": "Chain entry hashes",
    "proposed_by": "claude",
    "decided_by": "me",
    "rationale": "Makes later edits detectable.",
    "alternatives": ["plain JSON lines", "sqlite"],
    "tags": ["integrity"],
}


def keys(*seq):
    it = iter(seq)
    return lambda: next(it)


def test_draft_is_not_a_decision_until_confirmed(store):
    decisions.add_draft(store, DRAFT, "proj", "sess")
    assert decisions.confirmed(store) == []
    assert len(decisions.pending(store)) == 1
    assert store.read_state("meta")["pending_drafts"] == 1
    out = []
    stats = decisions.confirm_loop(store, key=keys("y"), out=out.append)
    assert stats == {"confirmed": 1, "rejected": 0, "skipped": 0}
    done = decisions.confirmed(store)
    assert len(done) == 1 and done[0]["context"] == "tty"
    assert done[0]["body"]["title"] == "Chain entry hashes"
    assert done[0]["body"]["edited"] is False
    assert {"kind": "session", "ref": "sess"} in done[0]["body"]["links"]
    assert decisions.pending(store) == []
    assert store.read_state("meta")["pending_drafts"] == 0
    assert len(list(store.entries())) == 2  # the draft is kept
    assert verify(store).ok


def test_one_key_per_draft_in_the_common_case(store):
    for i in range(3):
        decisions.add_draft(store, {**DRAFT, "title": f"d{i}"}, None, None)
    stats = decisions.confirm_loop(store, key=keys("y", "n", "s"), out=lambda s: None)
    assert stats == {"confirmed": 1, "rejected": 1, "skipped": 1}
    assert [d["body"]["title"] for d in decisions.pending(store)] == ["d2"]
    assert [d["body"]["title"] for d in decisions.confirmed(store)] == ["d0"]


def test_quick_fix_keys_and_edit(store):
    decisions.add_draft(store, DRAFT, None, None)

    def edit(body):
        return decisions.from_text(
            decisions.to_text(body).replace("Chain entry hashes", "Hash-chain the log"), body
        )

    decisions.confirm_loop(store, key=keys("p", "d", "u", "e", "y"), out=lambda s: None, edit=edit)
    b = decisions.confirmed(store)[0]["body"]
    assert b["proposed_by"] == "both" and b["decided_by"] == "claude"
    assert b["public"] is True and b["edited"] is True
    assert b["title"] == "Hash-chain the log"
    assert b["alternatives"] == ["plain JSON lines", "sqlite"]


def test_quit_leaves_the_rest(store):
    for i in range(3):
        decisions.add_draft(store, {**DRAFT, "title": f"d{i}"}, None, None)
    stats = decisions.confirm_loop(store, key=keys("y", "q"), out=lambda s: None)
    assert stats["confirmed"] == 1 and stats["skipped"] == 2


def test_text_form_round_trips_multiline_rationale():
    body = decisions.normalize({**DRAFT, "rationale": "line one\nline two"})
    assert decisions.from_text(decisions.to_text(body), body) == body


def test_invalid_drafts_are_refused(store):
    with pytest.raises(ValueError):
        decisions.add_draft(store, {**DRAFT, "title": " "}, None, None)
    with pytest.raises(ValueError):
        decisions.add_draft(store, {**DRAFT, "proposed_by": "nobody"}, None, None)


def test_confirm_refuses_without_terminal(store, capsys):
    decisions.add_draft(store, DRAFT, None, None)
    assert cli.main(["confirm"]) == 2  # pytest's stdin is not a terminal
    assert "refused" in capsys.readouterr().err
    assert decisions.confirmed(store) == []


def test_confirm_refuses_inside_claude_session(store, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setattr("os.isatty", lambda fd: True)
    assert "Claude Code session" in decisions.human_terminal()
    decisions.add_draft(store, DRAFT, None, None)
    assert cli.main(["confirm"]) == 2
    assert decisions.confirmed(store) == []


def test_cli_draft_add_marks_claude_context(store, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "abc-session")
    rc = cli.main(
        ["draft", "add", "--title", "Use uv", "--proposed-by", "me", "--alt", "pip", "--link",
         "commit:abc123"]
    )  # fmt: skip
    assert rc == 0
    d = decisions.pending(store)[0]
    assert d["context"] == "claude-session" and d["session"] == "abc-session"
    assert {"kind": "commit", "ref": "abc123"} in d["body"]["links"]
    assert "prov confirm" in capsys.readouterr().out


def test_cli_draft_add_json_list(store, capsys):
    import json

    rc = cli.main(["draft", "add", "--json", json.dumps([DRAFT, {**DRAFT, "title": "second"}])])
    assert rc == 0 and len(decisions.pending(store)) == 2


def test_note_records_hash_and_contributions(store, tmp_path, capsys):
    proof = tmp_path / "proof.excalidraw"
    proof.write_text("handwritten")
    rc = cli.main(
        ["note", "--kind", "derivation", "--path", str(proof), "--attach", "--date", "2026-11-01",
         "--me", "derived the bound", "--claude", "checked algebra", "--tag", "proofs",
         "Termination", "proof"]
    )  # fmt: skip
    assert rc == 0
    e = store.effective({"evidence"})[0]
    b = e["body"]
    assert b["summary"] == "Termination proof" and b["date"] == "2026-11-01"
    assert b["me"] == "derived the bound" and b["claude"] == "checked algebra"
    assert len(b["sha256"]) == 64 and store.get_object(b["attached_obj"]) == b"handwritten"
    assert b["source"] == "manual" and "import_ref" in b

    rc = cli.main(["note", "--kind", "chat", "--link", "https://claude.ai/chat/x", "Idea chat"])
    assert rc == 0
    assert store.effective({"evidence"})[1]["body"]["link"] == "https://claude.ai/chat/x"
    assert cli.main(["log", "-n", "5"]) == 0
    assert "Idea chat" in capsys.readouterr().out


def test_real_terminal_confirms_with_one_keypress(store):
    """Drive the real CLI through a pseudo-terminal."""
    import os
    import pty
    import subprocess
    import sys

    decisions.add_draft(store, DRAFT, None, None)
    master, slave = pty.openpty()
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE")}
    proc = subprocess.Popen(
        [sys.executable, "-m", "prov.cli", "confirm"],
        stdin=slave, stdout=slave, stderr=slave, env=env, close_fds=True,
    )  # fmt: skip
    os.close(slave)
    os.write(master, b"y")
    assert proc.wait(timeout=20) == 0
    os.close(master)
    assert len(decisions.confirmed(store)) == 1
