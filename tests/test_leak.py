"""R8: raw content cannot reach a public report.

The fixture fills a ledger with a canary string in every free-text place the
tool can record, using the real code paths (hooks, git hooks, CLI functions).
The tests then render every public output and check three things:

1. no canary, path, e-mail address, session id or secret appears;
2. every string in every entry is private unless its key is on the short list
   below, so a field added later is private by default and fails here if it
   ever shows up in a public report;
3. every entry type is covered, so a new type forces this file to be updated.
"""

from __future__ import annotations

import io
import json
import re
import sys
from pathlib import Path

import pytest

from prov import backup, cli, decisions, hook, hours, install, public, runs, transcripts
from prov.store import ENTRY_TYPES

from .conftest import git

CANARY = "CANARY"
SECRET = "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789"
EMAIL = "someone.private@example.org"
CHAT = "https://claude.ai/chat/1b2c3d4e-aaaa-bbbb-cccc-1234567890ab"
SESSION = "0f0f0f0f-1111-2222-3333-444444444444"

# Keys whose string values may appear in a public report, per entry type.
# Everything else is private. Paths are checked against the published tree.
PUBLIC_KEYS = {
    "commit": {"sha", "author_date"},
    "run": {"commit", "tags[]", "outputs[].path", "outputs[].sha256"},
    "session_start": {"model"},
}

# Exactly these fields may exist in public records. Publishing anything new means
# editing this table, which is the moment to decide whether it is safe.
PUBLIC_FIELDS = {
    "summary": {"sessions", "prompts", "tool_calls", "commits", "runs", "decisions", "first_day",
                "last_day", "models", "evidence_chats", "evidence_notes", "evidence_derivations"},
    "file": {"path", "verdict", "counts"},
    "function": {"path", "name", "kind", "verdict", "counts"},
    "commit": {"sha", "date", "counts"},
    "run": {"id", "date", "commit", "dirty", "exit_code", "seconds", "tags", "seeds",
            "output_paths", "output_hashes"},
    "decision": {"date", "type", "proposed_by", "decided_by", "title", "rationale",
                 "alternatives", "tags"},
}  # fmt: skip
VIEW_FIELDS = {"summary", "files", "functions", "commits", "runs", "decisions", "dropped",
               "withheld"}  # fmt: skip

# Fields that hold one word of a fixed vocabulary; a copy keeps them so it stays valid.
ENUM_KEYS = {"type", "proposed_by", "decided_by", "kind", "actor", "source", "cause", "hook",
             "reason", "status", "how"}  # fmt: skip
# Fields a copy keeps so that it is not filtered out before it reaches the projection.
KEEP = {("run", "commit"), ("commit", "sha")}


def with_canaries(entry_type, value, planted, prefix=""):
    """A copy of an entry body in which every string is a unique, shape-preserving canary."""
    if isinstance(value, dict):
        return {k: with_canaries(entry_type, v, planted, f"{prefix}.{k}" if prefix else k)
                for k, v in value.items()}  # fmt: skip
    if isinstance(value, list):
        return [with_canaries(entry_type, v, planted, prefix + "[]") for v in value]
    if not isinstance(value, str):
        return value
    last = prefix.rsplit(".", 1)[-1].rstrip("[]")
    if (entry_type, prefix) in KEEP or (
        last in ENUM_KEYS and re.fullmatch(r"[a-z_-]{1,20}", value)
    ):
        return value
    if re.match(r"\d{4}-\d{2}-\d{2}", value):
        return value  # dates and timestamps cannot carry a canary
    n = len(planted)
    if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
        canary = f"{n:08x}" + "c" * (len(value) - 8)  # still looks like a hash
    else:
        canary = f"cnry{n:05d}x"  # passes the tag, model, name and path validators
    planted.append((entry_type, prefix, canary))
    return canary


def plant_copies(store):
    """Append, for every entry, a copy whose strings are all canaries. Returns what was
    planted as (entry type, key path, canary, is public decision)."""
    planted = []
    for e in list(store.entries()):
        if e["type"] in ("project", "transition"):
            continue  # read only by the attribution replay, whose output is a label per line
        start = len(planted)
        body = with_canaries(e["type"], e["body"], planted)
        store.append(e["type"], body, project="proj", session=e.get("session"),
                     context=e["context"])  # fmt: skip
        public = e["type"] == "decision" and e["body"].get("public") is True
        planted[start:] = [(*item, public) for item in planted[start:]]
    return planted


def may_appear(entry_type, key, public_decision):
    if key in PUBLIC_KEYS.get(entry_type, set()):
        return True
    if entry_type == "run" and key.startswith("seeds.") and not key.startswith("seeds.env:"):
        return True
    return public_decision and key in {"title", "rationale", "alternatives[]", "tags[]"}


def leaves(value, prefix=""):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from leaves(v, f"{prefix}.{k}" if prefix else k)
    elif isinstance(value, list):
        for v in value:
            yield from leaves(v, prefix + "[]")
    elif isinstance(value, str):
        yield prefix, value


@pytest.fixture
def world(store, repo, tmp_path, monkeypatch):
    monkeypatch.setattr(hook, "_spawn_sync", lambda *a, **k: None)
    (repo / "src").mkdir()
    (repo / "src" / "old.py").write_text("legacy = 1\n")
    install.init_project(store, str(repo), "proj", claude_md=False)

    tx = tmp_path / f"{SESSION}.jsonl"
    tx.write_text(json.dumps({"type": "user", "cwd": str(repo),
                              "message": {"content": f"{CANARY}-transcript {SECRET}"}}) + "\n")  # fmt: skip

    def fire(event, **extra):
        hook.run(json.dumps({
            "session_id": SESSION, "transcript_path": str(tx), "cwd": str(repo),
            "permission_mode": "default", "hook_event_name": event, **extra,
        }))  # fmt: skip

    fire("SessionStart", source="startup", model="claude-test-1")
    fire("UserPromptSubmit", prompt=f"{CANARY}-prompt please use {SECRET} and mail {EMAIL}",
         prompt_id="p-1")  # fmt: skip
    write = {"tool_name": "Write", "tool_use_id": "toolu_1",
             "tool_input": {"file_path": str(repo / "src" / "model.py"),
                            "content": "def double(x):\n    return x * 2\n"}}  # fmt: skip
    fire("PreToolUse", **write)
    (repo / "src" / "model.py").write_text("def double(x):\n    return x * 2\n")
    fire("PostToolUse", **write, tool_response={"note": f"{CANARY}-response"})
    bash = {"tool_name": "Bash", "tool_use_id": "toolu_2",
            "tool_input": {"command": f"echo {CANARY}-command > {CANARY}_deleted.txt",
                           "description": f"{CANARY}-description"}}  # fmt: skip
    fire("PreToolUse", **bash)
    (repo / f"{CANARY}_deleted.txt").write_text(f"{CANARY}-file-content\n")
    fire("PostToolUse", **bash, tool_response={"stdout": f"{CANARY}-stdout"})
    fire("PostToolUseFailure", tool_name="Bash", tool_use_id="toolu_3",
         tool_input={"command": f"false # {CANARY}-failed"}, error=f"{CANARY}-error")  # fmt: skip
    fire("Stop", last_assistant_message=f"{CANARY}-assistant-message")
    (repo / f"{CANARY}_deleted.txt").unlink()
    (repo / "src" / "model.py").write_text("def double(x):\n    return x * 2\n\nmine = 1\n")
    fire("SessionEnd", reason="other")
    transcripts.sync_session(store, "proj", SESSION, tx)

    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"{CANARY}-commit-subject")
    git(repo, "checkout", "-q", "-b", f"{CANARY}-branch")
    git(repo, "checkout", "-q", "main")

    private = {"type": "decision", "title": f"{CANARY}-private-title",
               "proposed_by": "me", "decided_by": "me", "rationale": f"{CANARY}-rationale",
               "alternatives": [f"{CANARY}-alternative"], "tags": [f"{CANARY}-tag"],
               "links": [{"kind": "chat", "ref": CHAT}]}  # fmt: skip
    home_note = Path.home() / "vault" / "note.md"
    shown = {"type": "decision", "public": True, "proposed_by": "me", "decided_by": "me",
             "title": f"Use a cache to speed up lookups (see {home_note}, {EMAIL})",
             "rationale": f"Derived on paper. token={SECRET} chat {CHAT} in session {SESSION}",
             "alternatives": ["full scan"], "tags": ["method"]}  # fmt: skip
    for raw in (private, shown, {**private, "title": f"{CANARY}-rejected"},
                {**private, "title": f"{CANARY}-pending"}):  # fmt: skip
        decisions.add_draft(store, raw, "proj", SESSION)
    keys = iter("yuynq")  # the second draft is marked public by the person confirming
    decisions.confirm_loop(store, key=lambda: next(keys), out=lambda s: None)

    proof = tmp_path / f"{CANARY}-proof.txt"
    proof.write_text(f"{CANARY}-proof-content")
    decisions.add_evidence(store, kind="derivation", summary=f"{CANARY}-evidence",
                           link=CHAT, path=str(proof), me=f"{CANARY}-me", claude=f"{CANARY}-claude",
                           tags=[f"{CANARY}-etag"], attach=True, project="proj")  # fmt: skip

    cfg = repo / "config.toml"
    cfg.write_text(f'note = "{CANARY}-config"\n')
    script = "import pathlib; pathlib.Path('out').mkdir(exist_ok=True); " \
             "pathlib.Path('out/result.txt').write_text('42'); " \
             "pathlib.Path('side_effect_file.txt').write_text('x')"  # fmt: skip
    monkeypatch.chdir(repo)
    monkeypatch.setenv("MY_SEED", "7")
    runs.run(store, "proj", str(repo), [sys.executable, "-c", script, f"{CANARY}-arg", "--seed", "3"],
             configs=[str(cfg)], outs=["out/*.txt"], tags=["paper", f"{CANARY} tag"],
             err=io.StringIO())  # fmt: skip

    hours.init_config(store)
    hours.add(store, "reading", 1.5, note=f"{CANARY}-hours-note", context="tty")
    store.append("review", {"verdict": f"{CANARY}-review"}, project="proj")
    store.append("loop_iteration", {"note": f"{CANARY}-loop"}, project="proj")
    store.log_error("hook", f"{CANARY}-hook-error")
    backup.backup(store, push=False)
    return store, repo


def release(store) -> str:
    return cli.release_text(store, ["proj"], "HEAD")


def test_fixture_covers_every_entry_type(world):
    store, _ = world
    present = {e["type"] for e in store.entries()}
    assert present == set(ENTRY_TYPES), f"not covered: {set(ENTRY_TYPES) - present}"


def test_every_string_of_every_entry_is_private_unless_listed(world):
    """Automatic version of the canary test: no hand-placed strings, no exemptions."""
    store, _ = world
    planted = plant_copies(store)
    assert len(planted) > 100
    text = release(store)
    leaked = [
        f"{t}.{key}"
        for t, key, canary, public in planted
        if canary in text and not may_appear(t, key, public)
    ]
    assert leaked == []
    # the copies did reach the projection: listed public fields show their canaries
    shown = {f"{t}.{key}" for t, key, canary, _ in planted if canary in text}
    assert {"run.tags[]", "run.outputs[].path", "session_start.model", "decision.title"} <= shown
    assert any(k.startswith("run.seeds.") for k in shown)
    assert not any(k.startswith("run.seeds.env:") for k in shown)


def test_public_records_have_exactly_the_listed_fields(world):
    import dataclasses

    from prov import gitutil
    from prov.attribution import Attribution, tree_report

    store, repo = world
    tree = gitutil.text(str(repo), "rev-parse", "HEAD^{tree}")
    files = tree_report(Attribution.load(store, "proj"), str(repo), tree)
    view = public.build_view(store.effective(), files, None)
    assert {f.name for f in dataclasses.fields(view)} == VIEW_FIELDS
    records = [view.summary, *view.files, *view.functions, *view.commits, *view.runs,
               *view.decisions]  # fmt: skip
    assert {r.kind for r in records} == set(PUBLIC_FIELDS)
    for r in records:
        assert set(r.data) == PUBLIC_FIELDS[r.kind], r.kind


def test_env_seeds_and_undeclared_outputs_are_not_published(world):
    store, _ = world
    text = release(store)
    run = store.effective({"run"})[-1]
    assert "env:MY_SEED" in run["body"]["seeds"]
    assert "MY_SEED" not in text and "seed=3" in text
    undeclared = [o["path"] for o in run["body"]["outputs"] if not o["declared"]]
    assert undeclared and all(path not in text for path in undeclared)


def test_no_raw_content_in_release_report(world):
    store, repo = world
    text = release(store)
    assert CANARY not in text
    for needle in (SECRET, EMAIL, CHAT, SESSION, str(repo), str(Path.home()), str(store.root),
                   "transcript", "toolu_"):  # fmt: skip
        assert needle not in text.replace("transcripts and notes are not published", "")
    assert public.findings(text) == []
    # the report still says something
    assert "## How this was built" in text
    assert "`src/model.py`" in text and "claude-test-1" in text
    assert "out/result.txt" in text and "seed=3" in text


def test_every_private_field_stays_private(world):
    store, repo = world
    text = release(store)
    published_paths = set(git(repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines())
    published_paths.add("out/result.txt")
    checked = 0
    for e in store.entries():
        if e["type"] == "decision" and e["body"].get("public") is True:
            continue  # handled by test_public_decision_is_scrubbed
        allowed = PUBLIC_KEYS.get(e["type"], set())
        for key, value in leaves({"body": e["body"], "session": e.get("session")}):
            key = key.removeprefix("body.")
            if key in allowed or len(value) < 10 or value in published_paths:
                continue
            if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value) and key.endswith(
                ("tree", "from", "to", "old", "new", "blob")
            ):
                continue  # git object ids of published content are not raw material
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}|[a-z_-]{1,20}", value):
                continue  # a calendar day or one word of the tool's fixed vocabulary
            checked += 1
            assert value not in text, f"{e['type']}.{key} leaked: {value[:60]!r}"
    assert checked > 60


def test_stored_objects_and_transcripts_stay_private(world):
    store, _ = world
    text = release(store)
    seen = 0
    for path in store.objects_dir.glob("*/*"):
        data = store.get_object(path.parent.name + path.name).decode("utf-8", "replace")
        for line in data.splitlines():
            if CANARY in line:
                seen += 1
                assert line.strip() not in text
    assert seen >= 8
    for chunk in store.transcripts_dir.rglob("*.jsonl"):
        assert chunk.read_text().strip() not in text


def test_public_decision_is_scrubbed(world):
    store, _ = world
    text = release(store)
    assert "Use a cache to speed up lookups" in text
    assert "[path]" in text and "[email]" in text and "[secret]" in text
    assert "[private link]" in text and "[id]" in text
    assert "full scan" not in text or CANARY not in text
    assert "-private-title" not in text and "-rejected" not in text and "-pending" not in text


def test_cli_release_report_and_readme_update(world, tmp_path, capsys):
    store, repo = world
    out = tmp_path / "public.md"
    assert cli.main(["report", "release", "--project", "proj", "-o", str(out)]) == 0
    assert CANARY not in out.read_text()
    readme = repo / "README.md"
    readme.write_text("# My project\n\nIntro.\n")
    assert cli.main(["report", "release", "--project", "proj", "--update", str(readme)]) == 0
    assert cli.main(["report", "release", "--project", "proj", "--update", str(readme)]) == 0
    body = readme.read_text()
    assert body.startswith("# My project") and body.count("## How this was built") == 1
    assert CANARY not in body


def test_allowlist_refuses_wrong_shapes():
    for bad in ("/home/me/x.py", "~/x.py", "../x.py", "C:\\Users\\me\\x.py", "a\nb"):
        with pytest.raises(public.Leak):
            public.v_relpath(bad)
    with pytest.raises(public.Leak):
        public.v_tag("has space")
    with pytest.raises(public.Leak):
        public.v_sha("not-a-hash")
    with pytest.raises(public.Leak):
        public.v_model(f"model {CANARY} with spaces")
    private = {"type": "decision", "ts": "2026-01-01T00:00:00Z",
               "body": {"public": False, "title": "x"}}  # fmt: skip
    assert public.project_decision(private) is None


def test_finalize_fails_closed():
    class Sticky(str):
        pass

    assert public.finalize(f"see {EMAIL} and /home/someone/file") == "see [email] and [path]"
    # a pattern the scrubber cannot rewrite must stop the output, not pass through
    original = public._PATTERNS[:]
    public._PATTERNS.append(("test marker", re.compile("FORBIDDEN"), "FORBIDDEN"))
    try:
        with pytest.raises(public.Leak):
            public.finalize("this is FORBIDDEN")
    finally:
        public._PATTERNS[:] = original


SCRUB_CASES = [
    # (text, the part that must be gone)
    (SECRET, SECRET), ("ghp_abcdefghijklmnopqrstuvwxyz0123", "ghp_"), ("AKIAABCDEFGHIJKLMNOP", "AKIA"),
    (EMAIL, EMAIL), (CHAT, "claude.ai"), (SESSION, SESSION), (SESSION.upper(), SESSION.upper()),
    ("-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----", "abc"),
    ("password = hunter2secret", "hunter2secret"), ("my password is hunter2secret", "hunter2secret"),
    ("pw=hunter2", "hunter2"), ("ANTHROPIC_API_KEY=abc123def456ghi789", "abc123def456ghi789"),
    ("export OPENAI_KEY=zzz999yyy888", "zzz999yyy888"),
    ("hf_abcdefghijklmnopqrstuvwxyz012345", "hf_abc"),
    ("AIzaSyA1234567890abcdefghijklmnopqrstuvw", "AIzaSy"), ("glpat-abcdefghij0123456789", "glpat-"),
    ("npm_abcdefghijklmnopqrstuvwxyz0123456789", "npm_abc"),
    ("Authorization: Bearer abc.def-ghi_123456", "abc.def-ghi_123456"),
    ("Authorization: Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA"),
    ("wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEYab", "wJalrXUtnFEMI"),
    ("ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQC7 me", "AAAAB3Nza"),
    ("https://user:hunter2pass@github.com/x/y", "hunter2pass"),
    ("/home/alice/code/x", "alice"), ("/mnt/c/Users/alice/x", "alice"), ("~/notes/x.md", "notes"),
    ("C:\\Users\\alice\\x", "alice"), ("C:/Users/alice/x", "alice"),
    ("file:///mnt/c/Users/alice/notes.md", "alice"), ("-I/home/alice/include", "alice"),
    ("cd:/home/alice/x", "alice"), ("/data/cohort/raw.csv", "cohort"),
    ("/scratch/as/run1", "run1"), ("/Volumes/Backup/x", "Backup"), ("/workspace/proj/x", "proj"),
    ("/c/Users/alice", "alice"), ("$HOME/vault/x", "vault"), ("../../../alice/vault/x.md", "alice"),
    ("\\\\wsl$\\Ubuntu\\home\\alice", "alice"), ("/tmp", "/tmp"),
    ("someone@localhost", "someone"), ("toolu_01ABCdef234", "toolu_01"), ("192.168.1.20", "192.168"),
    ("https://chatgpt.com/c/abc-123", "chatgpt"), ("https://docs.google.com/document/d/xyz", "xyz"),
]  # fmt: skip


@pytest.mark.parametrize(("raw", "gone"), SCRUB_CASES)
def test_scrubber_patterns(raw, gone):
    clean = public.scrub(f"before {raw} after")
    assert gone not in clean, clean
    assert clean.startswith("before ") and clean.endswith(" after")
    assert public.finalize(f"before {raw} after") == clean  # nothing left for the final check


def test_scrubber_leaves_report_furniture_alone():
    keep = ("| author | lines | share |\n|---|---|---|\n| Claude | 3 | 75.0% |\n"
            "by author:\n\n| `src/prov/reports/__init__.py` | commit `1a2b3c4d5e6f` | 0 / 0 / 1 |\n"
            "seed=3, 12.5 h/week, and/or, 2026-11-15, </details> "
            "da39a3ee5e6b4b0d3255bfef95601890afd80709")  # fmt: skip
    assert public.scrub(keep) == keep


def test_scrubber_removes_local_identity(monkeypatch):
    monkeypatch.setattr(public, "_names_cache", None)
    monkeypatch.setattr("getpass.getuser", lambda: "asmith")
    monkeypatch.setattr("socket.gethostname", lambda: "alices-laptop")
    clean = public.scrub("written by asmith on alices-laptop, not by asmithX")
    assert clean == "written by [name] on [name], not by asmithX"
    monkeypatch.setattr(public, "_names_cache", None)


def test_file_with_private_looking_path_is_counted_without_its_path(monkeypatch):
    from prov.reports import release

    monkeypatch.setattr(public, "_names_cache", None)
    monkeypatch.setattr("getpass.getuser", lambda: "alice")
    files = [
        {"path": "alice_set.py", "verdict": "claude", "counts": {"claude": 90},
         "functions": [{"name": "alice", "kind": "function", "verdict": "claude",
                        "counts": {"claude": 90}}]},
        {"path": "mine.py", "verdict": "human", "counts": {"human": 10}},
    ]  # fmt: skip
    view = public.build_view([], files, None)
    assert view.withheld == 2 and len(view.files) == 2 and len(view.functions) == 1
    assert view.files[0]["path"] is None and view.functions[0]["name"] is None
    text = release.render(view)
    assert "alice" not in text
    assert "| Claude | 90 | 90.0% |" in text and "| me | 10 | 10.0% |" in text
    assert "(path withheld)" in text and "paths of 1 files are withheld" in text
    monkeypatch.setattr(public, "_names_cache", None)


def test_appendix_is_fail_closed(world, monkeypatch):
    from prov.reports import private

    store, _ = world
    text = private.appendix(store, None, "proj")
    assert SECRET not in text and EMAIL not in text and str(Path.home()) not in text
    assert CHAT in text  # chat links are evidence and stay in the paper appendix
    monkeypatch.setattr(public, "_PATTERNS",
                        [*public._PATTERNS, ("marker", re.compile("Appendix"), "Appendix")])  # fmt: skip
    with pytest.raises(public.Leak):
        private.appendix(store, None, "proj")


def test_public_renderer_cannot_reach_the_store():
    src = Path(public.__file__).with_name("reports") / "release.py"
    code = src.read_text()
    assert "store" not in code.lower().replace("stored", "").replace("the store.", "")
    assert "import private" not in code and "from .private" not in code
