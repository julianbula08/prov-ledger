"""R1: capture works and the hook fails open under every failure we can stage."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from prov import install, registry, transcripts
from prov.verify import verify

from .conftest import git


def run_hook(payload, env_extra=None, raw=None):
    env = {**os.environ, **(env_extra or {})}
    started = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-m", "prov.hook"],
        input=raw if raw is not None else json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    return proc, time.monotonic() - started


def base(repo, event, **extra):
    return {
        "session_id": "sess-1",
        "transcript_path": str(repo.parent / "transcript.jsonl"),
        "cwd": str(repo),
        "permission_mode": "default",
        "hook_event_name": event,
        **extra,
    }


@pytest.fixture
def project(store, repo):
    (repo / "old.py").write_text("x = 1\n")
    install.init_project(store, str(repo), "proj", claude_md=False)
    return repo


def types(store):
    return [e["type"] for e in store.entries()]


def test_full_session_is_recorded(store, project):
    repo = project
    tx = repo.parent / "transcript.jsonl"
    tx.write_text('{"type":"user","cwd":"x"}\n')
    p, _ = run_hook(base(repo, "SessionStart", source="startup", model="claude-test"))
    assert p.returncode == 0
    run_hook(base(repo, "UserPromptSubmit", prompt="write a file", prompt_id="p1"))
    write = {
        "tool_name": "Write",
        "tool_use_id": "t1",
        "tool_input": {"file_path": str(repo / "new.py"), "content": "a = 1\n"},
    }
    run_hook(base(repo, "PreToolUse", **write))
    (repo / "new.py").write_text("a = 1\n")
    run_hook(base(repo, "PostToolUse", **write, tool_response={"type": "create"}, duration_ms=3))
    run_hook(base(repo, "Stop"))
    p, _ = run_hook(base(repo, "SessionEnd", reason="other"))
    assert p.returncode == 0 and p.stdout == ""

    entries = list(store.entries())
    kinds = [e["type"] for e in entries]
    for expected in ("session_start", "prompt", "tool_use", "tool_result", "stop", "session_end"):
        assert expected in kinds
    start = next(e for e in entries if e["type"] == "session_start")
    assert start["body"]["model"] == "claude-test"
    assert start["project"] == "proj" and start["session"] == "sess-1"
    prompt = next(e for e in entries if e["type"] == "prompt")
    assert prompt["body"]["text"] == "write a file"
    tr = [e for e in entries if e["type"] == "transition"]
    assert len(tr) == 1 and tr[0]["body"]["actor"] == "claude"
    assert tr[0]["body"]["files"][0]["path"] == "new.py"
    assert store.get_object(tr[0]["body"]["files"][0]["new_obj"]) == b"a = 1\n"

    # the detached transcript copy lands shortly after
    deadline = time.time() + 10
    while time.time() < deadline and "transcript_chunk" not in types(store):
        time.sleep(0.2)
    assert "transcript_chunk" in types(store)
    assert verify(store).ok
    assert not store.errors_path.exists()


def test_session_start_reminds_about_backup(store, project):
    p, _ = run_hook(base(project, "SessionStart", source="startup"))
    msg = json.loads(p.stdout)["systemMessage"]
    assert "never been backed up" in msg


def test_unregistered_directory_records_nothing(store, tmp_path):
    other = tmp_path / "elsewhere"
    other.mkdir()
    p, _ = run_hook(base(other, "UserPromptSubmit", prompt="secret"))
    assert p.returncode == 0 and p.stdout == ""
    assert list(store.entries()) == []


@pytest.mark.parametrize("raw", ["", "not json", "[1, 2]", '{"hook_event_name": 5}', "\x00\xff"])
def test_bad_input_fails_open(store, raw):
    p, elapsed = run_hook(None, raw=raw)
    assert p.returncode == 0
    assert p.stdout == ""
    assert elapsed < 3


def test_unknown_event_and_missing_fields_fail_open(store, project):
    for payload in (base(project, "SomethingNew"), {"cwd": str(project)}, {}):
        p, _ = run_hook(payload)
        assert p.returncode == 0 and p.stdout == ""
    p, _ = run_hook({"cwd": str(project), "hook_event_name": "PostToolUse"})
    assert p.returncode == 0 and p.stdout == ""


def test_unwritable_data_dir_fails_open(store, project, tmp_path):
    for sub in ("log", "objects", "spool", "state"):
        os.chmod(store.root / sub, 0o500)
    os.chmod(store.root, 0o500)
    try:
        p, elapsed = run_hook(base(project, "UserPromptSubmit", prompt="hi"))
        assert p.returncode == 0 and p.stdout == ""
        assert elapsed < 3
    finally:
        os.chmod(store.root, 0o700)
        for sub in ("log", "objects", "spool", "state"):
            os.chmod(store.root / sub, 0o700)


def test_missing_data_dir_fails_open(tmp_path, repo):
    p, _ = run_hook(
        base(repo, "UserPromptSubmit", prompt="hi"),
        env_extra={"PROV_HOME": str(tmp_path / "does" / "not" / "exist")},
    )
    assert p.returncode == 0 and p.stdout == ""


def test_data_dir_is_a_file_fails_open(tmp_path, repo):
    bogus = tmp_path / "bogus"
    bogus.write_text("x")
    p, _ = run_hook(base(repo, "SessionStart"), env_extra={"PROV_HOME": str(bogus)})
    assert p.returncode == 0 and p.stdout == ""


def test_held_locks_do_not_block_or_lose_the_prompt(store, project):
    fds = []
    for name in ("store.lock", "proj-proj.lock"):
        fd = os.open(store.root / name, os.O_CREAT | os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX)
        fds.append(fd)
    try:
        p, elapsed = run_hook(base(project, "UserPromptSubmit", prompt="kept"))
        assert p.returncode == 0 and p.stdout == ""
        assert elapsed < 5  # inside the 5 s hook timeout configured by `prov install`
    finally:
        for fd in fds:
            os.close(fd)
    store.append("evidence", {"n": 1})  # the next writer chains the spooled prompt
    prompts = [e for e in store.entries() if e["type"] == "prompt"]
    assert prompts and prompts[0]["body"]["text"] == "kept"
    assert "snapshot:prompt" in store.errors_path.read_text()


def test_broken_git_repo_still_records_the_event(store, project):
    (project / ".git" / "HEAD").write_text("garbage")
    p, _ = run_hook(base(project, "UserPromptSubmit", prompt="still here"))
    assert p.returncode == 0
    assert "prompt" in types(store)


def test_hook_is_fast_enough(store, project):
    run_hook(base(project, "UserPromptSubmit", prompt="warm"))
    _, elapsed = run_hook(
        base(project, "PreToolUse", tool_name="Read", tool_use_id="r1", tool_input={})
    )
    assert elapsed < 1.0


def test_large_tool_response_is_not_stored_twice(store, project):
    big = "x" * 50_000
    run_hook(base(project, "PostToolUse", tool_name="Read", tool_use_id="r1", tool_response=big))
    e = next(e for e in store.entries() if e["type"] == "tool_result")
    assert store.get_json(e["body"]["payload"])["tool_response"]["prov_truncated"]


# ---- transcripts -----------------------------------------------------------


def test_transcript_sync_is_incremental(store, tmp_path):
    src = tmp_path / "s.jsonl"
    src.write_text('{"a":1}\n{"a":2}\n')
    assert len(transcripts.sync_file(store, "proj", "s", src, "main")) == 1
    assert transcripts.sync_file(store, "proj", "s", src, "main") == []
    with open(src, "a") as f:
        f.write('{"a":3}\n{"partial"')
    second = transcripts.sync_file(store, "proj", "s", src, "main")
    assert len(second) == 1 and second[0]["body"]["offset"] == 16
    assert [r["a"] for r in transcripts.read_transcript(store, "proj", "s")] == [1, 2, 3]
    assert verify(store).ok


def test_replaced_transcript_starts_new_generation(store, tmp_path):
    src = tmp_path / "s.jsonl"
    src.write_text('{"a":1}\n{"a":2}\n')
    transcripts.sync_file(store, "proj", "s", src, "main")
    src.write_text('{"b":9}\n{"b":8}\n{"b":7}\n')
    out = transcripts.sync_file(store, "proj", "s", src, "main")
    assert out[0]["body"]["generation"] == 2
    files = sorted(p.name for p in (store.transcripts_dir / "proj" / "s").iterdir())
    assert files == ["main.g1.0001.jsonl", "main.g2.0001.jsonl"]  # nothing overwritten


def test_tampered_chunk_is_detected(store, tmp_path):
    src = tmp_path / "s.jsonl"
    src.write_text('{"a":1}\n')
    transcripts.sync_file(store, "proj", "s", src, "main")
    chunk = store.transcripts_dir / "proj" / "s" / "main.g1.0001.jsonl"
    chunk.write_text('{"a":2}\n')
    assert any("transcript chunk" in p for p in verify(store).problems)


def test_sweep_backfills_unseen_sessions(store, project, tmp_path, monkeypatch):
    cdir = tmp_path / "claude"
    pdir = cdir / "projects" / "-x"
    pdir.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cdir))
    records = [
        {"type": "user", "cwd": str(project), "timestamp": "t0", "message": {"content": "do it"}},
        {
            "type": "assistant",
            "message": {
                "model": "m",
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "Edit", "input": {"file_path": "/f"}}
                ],
            },
        },
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]},
        },
    ]
    (pdir / "abc.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    (pdir / "other.jsonl").write_text(json.dumps({"type": "user", "cwd": "/nowhere"}) + "\n")
    stats = transcripts.sweep(store)
    assert stats["sessions"] == 1 and stats["chunks"] == 1
    back = [e for e in store.entries() if e["context"] == "backfill"]
    assert [e["type"] for e in back] == ["session_start", "prompt", "tool_use"]
    assert transcripts.sweep(store)["backfilled"] == 0


# ---- install ---------------------------------------------------------------


def test_merge_settings_is_idempotent_and_keeps_other_hooks():
    mine = {"hooks": [{"type": "command", "command": "/my/own-hook"}]}
    settings = {"theme": "dark", "cleanupPeriodDays": 30, "hooks": {"Stop": [mine]}}
    once = install.merge_settings(settings, "/bin/prov-hook")
    twice = install.merge_settings(once, "/bin/prov-hook")
    assert once == twice
    assert once["theme"] == "dark" and once["cleanupPeriodDays"] == 3650
    assert mine in once["hooks"]["Stop"] and len(once["hooks"]["Stop"]) == 2
    assert set(install.HOOK_EVENTS) <= set(once["hooks"])
    assert install.strip_settings(once)["hooks"] == {"Stop": [mine]}


def test_install_backs_up_settings(store, tmp_path, monkeypatch):
    cdir = tmp_path / "claude"
    cdir.mkdir()
    (cdir / "settings.json").write_text('{"theme": "dark"}')
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cdir))
    install.install(store)
    new = json.loads((cdir / "settings.json").read_text())
    assert new["theme"] == "dark" and "SessionStart" in new["hooks"]
    backups = list(cdir.glob("settings.json.prov-backup-*"))
    assert len(backups) == 1 and json.loads(backups[0].read_text()) == {"theme": "dark"}
    assert (cdir / "skills" / "prov-decisions" / "SKILL.md").exists()
    assert (store.root / ".git").exists()


def test_init_registers_and_chains_existing_git_hook(store, repo):
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    (hooks / "post-commit").write_text("#!/bin/sh\ntouch ran-original\n")
    (hooks / "post-commit").chmod(0o755)
    install.init_project(store, str(repo), None)
    assert registry.find(store, repo)[0] == "proj"
    assert (hooks / "post-commit.pre-prov").exists()
    assert "prov-managed" in (hooks / "post-commit").read_text()
    assert "prov:start" in (repo / "CLAUDE.md").read_text()
    install.init_project(store, str(repo), None)  # second run changes nothing
    assert (repo / "CLAUDE.md").read_text().count("prov:start") == 1
    assert [e["type"] for e in store.entries()].count("project") == 1
    (repo / "f.txt").write_text("x\n")
    git(repo, "add", "f.txt")
    git(repo, "commit", "-q", "-m", "c")
    assert (repo / "ran-original").exists()


def test_init_outside_git_is_refused(store, tmp_path):
    with pytest.raises(SystemExit):
        install.init_project(store, str(tmp_path), None)
    assert Path(store.root).exists()


# ---- cases found by the independent review ----


def test_corrupt_registry_is_reported_not_silent(store, project):
    (store.config_dir / "projects.toml").write_text("[projects.proj\npath = oops")
    p, _ = run_hook(base(project, "UserPromptSubmit", prompt="lost?"))
    assert p.returncode == 0 and p.stdout == ""
    assert "NOTHING IS BEING RECORDED" in store.errors_path.read_text()


def test_unwritable_data_dir_logs_to_fallback(store, project):
    from prov.store import fallback_errors_path

    os.chmod(store.root, 0o500)
    for sub in ("log", "objects", "spool", "state"):
        os.chmod(store.root / sub, 0o500)
    try:
        p, _ = run_hook(base(project, "UserPromptSubmit", prompt="hi"))
        assert p.returncode == 0 and p.stdout == ""
    finally:
        os.chmod(store.root, 0o700)
        for sub in ("log", "objects", "spool", "state"):
            os.chmod(store.root / sub, 0o700)
    assert fallback_errors_path().read_text().strip()


def test_event_is_recorded_even_if_snapshot_fails(store, project):
    (project / ".git" / "HEAD").write_text("garbage")
    write = {"tool_name": "Write", "tool_use_id": "t9", "tool_input": {"file_path": "/x"}}
    run_hook(base(project, "PreToolUse", **write))
    assert "tool_use" in types(store)
    assert "snapshot skipped" in store.errors_path.read_text()


def test_session_outside_project_editing_inside_is_recorded(store, project, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    write = {
        "tool_name": "Write",
        "tool_use_id": "t1",
        "tool_input": {"file_path": str(project / "new.py"), "content": "a = 1\n"},
    }
    run_hook(base(elsewhere, "PreToolUse", **write))
    (project / "new.py").write_text("a = 1\n")
    run_hook(base(elsewhere, "PostToolUse", **write, tool_response={}))
    tr = [e for e in store.entries() if e["type"] == "transition"]
    assert [t["body"]["actor"] for t in tr] == ["claude"]


def test_mutating_tool_hook_is_fast(store, project):
    write = {"tool_name": "Write", "tool_use_id": "t1", "tool_input": {"file_path": "/x"}}
    run_hook(base(project, "PreToolUse", **write))
    _, elapsed = run_hook(base(project, "PostToolUse", **write, tool_response={}))
    assert elapsed < 1.5


def test_install_keeps_foreign_hook_mentioning_prov_hook_and_symlink(store, tmp_path, monkeypatch):
    cdir = tmp_path / "claude"
    cdir.mkdir()
    real = tmp_path / "dotfiles-settings.json"
    foreign = {"hooks": [{"type": "command", "command": "my-wrapper --then prov-hook --log"}]}
    real.write_text(json.dumps({"hooks": {"Stop": [foreign]}}))
    (cdir / "settings.json").symlink_to(real)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cdir))
    install.install(store)
    install.install(store)
    assert (cdir / "settings.json").is_symlink()
    new = json.loads(real.read_text())
    assert foreign in new["hooks"]["Stop"] and len(new["hooks"]["Stop"]) == 2
    install.install(store, uninstall=True)
    assert json.loads(real.read_text())["hooks"] == {"Stop": [foreign]}
