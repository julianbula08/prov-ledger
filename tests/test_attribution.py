"""R2: attribution scenarios replayed in real git repositories."""

from __future__ import annotations

import itertools

import pytest

from prov import gitutil, install, snapshot
from prov.attribution import Attribution, changed_line_counts, combine, tree_report
from prov.verify import verify

from .conftest import git

_ids = itertools.count()


class Sim:
    """Drives the same observation points the hooks produce."""

    def __init__(self, store, repo, session="s1"):
        self.store, self.repo, self.session = store, repo, session
        self.t = 1_000_000.0

    def obs(self, kind, **kw):
        self.t += 1
        return snapshot.observe(
            self.store, "proj", str(self.repo), kind, session=self.session, now=self.t, **kw
        )

    def prompt(self):
        self.obs("prompt")

    def stop(self):
        self.obs("stop")

    def claude(self, path, content, tool="Write"):
        tid = f"t{next(_ids)}"
        self.obs("pre", tool_use_id=tid)
        (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / path).write_text(content)
        self.obs("post", tool_use_id=tid, tool_name=tool, file_path=str(self.repo / path))

    def claude_bash(self, fn):
        tid = f"t{next(_ids)}"
        self.obs("pre", tool_use_id=tid)
        fn()
        self.obs("post", tool_use_id=tid, tool_name="Bash")

    def human(self, path, content):
        (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / path).write_text(content)
        self.obs("manual")

    def labels(self, path, cache=True):
        tree = snapshot.snapshot_tree(str(self.repo))
        attr = Attribution.load(self.store, "proj", use_cache=cache)
        if cache:  # cache and full replay must always agree
            full = Attribution.load(self.store, "proj", use_cache=False)
            assert full.labels == attr.labels
        files = tree_report(attr, str(self.repo), tree, [path])
        return files[0]["labels"] if files else None

    def report(self, path):
        tree = snapshot.snapshot_tree(str(self.repo))
        return tree_report(Attribution.load(self.store, "proj"), str(self.repo), tree, [path])[0]


@pytest.fixture
def sim(store, repo):
    (repo / "legacy.py").write_text("old_a = 1\nold_b = 2\n")
    install.init_project(store, str(repo), "proj", claude_md=False)
    return Sim(store, repo)


def test_claude_then_human_then_mixed(sim):
    sim.prompt()
    sim.claude("m.py", "def f():\n    return 1\n\ndef g():\n    return 2\n")
    sim.stop()
    assert sim.labels("m.py") == ["claude"] * 5
    sim.human("m.py", "def f():\n    return 1\n\ndef g():\n    return 2\n\nmine = 3\n")
    assert sim.labels("m.py")[-1] == "human"
    # I change one of Claude's lines
    sim.human("m.py", "def f():\n    return 100\n\ndef g():\n    return 2\n\nmine = 3\n")
    assert sim.labels("m.py")[1] == "mixed"
    # Claude changes one of my lines
    sim.prompt()
    sim.claude("m.py", "def f():\n    return 100\n\ndef g():\n    return 2\n\nmine = 33\n", "Edit")
    sim.stop()
    lab = sim.labels("m.py")
    assert lab == ["claude", "mixed", "claude", "claude", "claude", "human", "mixed"]
    assert sim.labels("m.py", cache=False) == lab
    assert verify(sim.store).ok


def test_functions_and_file_level(sim):
    sim.prompt()
    sim.claude("m.py", "def f():\n    return 1\n")
    sim.stop()
    sim.human("m.py", "def f():\n    return 1\n\n\ndef g():\n    return 2\n\n\nclass C:\n"
              "    def m(self):\n        return 3\n")  # fmt: skip
    rep = sim.report("m.py")
    verdicts = {f["name"]: f["verdict"] for f in rep["functions"]}
    assert verdicts == {"f": "claude", "g": "human", "C": "human", "C.m": "human"}
    assert rep["verdict"] == "mixed"
    assert rep["counts"] == {"claude": 2, "human": 5}


def test_formatter_does_not_steal_lines(sim):
    sim.human("m.py", "x=1\ny=2\n")
    sim.prompt()
    sim.claude_bash(lambda: (sim.repo / "m.py").write_text("x=1  \n    y=2\n"))
    sim.stop()
    assert sim.labels("m.py") == ["human", "human"]


def test_edit_inside_turn_but_outside_tool_is_unattributed(sim):
    sim.prompt()
    (sim.repo / "m.py").write_text("who = 'unknown'\n")
    sim.claude("other.py", "a = 1\n")
    sim.stop()
    assert sim.labels("m.py") == ["unattributed"]
    assert sim.labels("other.py") == ["claude"]


def test_edit_tool_only_claims_its_own_file(sim):
    sim.prompt()
    tid = "tx"
    sim.obs("pre", tool_use_id=tid)
    (sim.repo / "target.py").write_text("a = 1\n")
    (sim.repo / "bystander.py").write_text("b = 2\n")  # someone else wrote this meanwhile
    sim.obs("post", tool_use_id=tid, tool_name="Edit", file_path=str(sim.repo / "target.py"))
    sim.stop()
    assert sim.labels("target.py") == ["claude"]
    assert sim.labels("bystander.py") == ["unattributed"]


def test_bash_claims_everything_it_changes(sim):
    sim.prompt()
    sim.claude_bash(lambda: (sim.repo / "gen.py").write_text("g = 1\n"))
    sim.stop()
    assert sim.labels("gen.py") == ["claude"]


def test_pre_ledger_lines_are_never_upgraded_to_human(sim):
    assert sim.labels("legacy.py") == ["pre-ledger", "pre-ledger"]
    sim.human("legacy.py", "old_a = 10\nold_b = 2\nnew_c = 3\n")
    assert sim.labels("legacy.py") == ["pre-ledger", "pre-ledger", "human"]


def test_rename_keeps_labels(sim):
    sim.prompt()
    sim.claude("a.py", "one = 1\ntwo = 2\nthree = 3\n")
    sim.stop()
    git(sim.repo, "add", "-A")
    git(sim.repo, "mv", "a.py", "b.py")
    sim.obs("manual")
    assert sim.labels("b.py") == ["claude"] * 3


def test_moved_block_keeps_labels(sim):
    block = "def helper(x):\n    y = x + 1\n    z = y * 2\n    return z\n"
    sim.prompt()
    sim.claude("a.py", "import os\n\n" + block)
    sim.stop()
    # I move Claude's function into another file; it stays Claude's
    (sim.repo / "a.py").write_text("import os\n")
    sim.human("b.py", "# my new module\n" + block)
    assert sim.labels("b.py") == ["human", "claude", "claude", "claude", "claude"]


def test_checkout_and_back_keeps_labels(sim):
    repo = sim.repo
    sim.prompt()
    sim.claude("m.py", "c = 1\n")
    sim.stop()
    sim.human("m.py", "c = 1\nh = 2\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "one")
    git(repo, "checkout", "-q", "-b", "side")
    sim.human("m.py", "c = 1\nh = 2\nside = 3\n")
    git(repo, "commit", "-q", "-am", "side")
    git(repo, "checkout", "-q", "main")
    assert sim.labels("m.py") == ["claude", "human"]
    git(repo, "merge", "-q", "side")
    assert sim.labels("m.py") == ["claude", "human", "human"]
    actors = [e["body"]["actor"] for e in sim.store.entries() if e["type"] == "transition"]
    assert "vcs" in actors


def test_unknown_blob_from_git_is_unrecorded_not_human(sim, tmp_path):
    repo = sim.repo
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    git(repo, "checkout", "-q", "-b", "elsewhere")
    # a commit made with the hooks disabled, e.g. on another machine
    (repo / "x.py").write_text("foreign = 1\n")
    git(repo, "add", "-A")
    git(repo, "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "foreign")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "elsewhere")
    assert sim.labels("x.py") == ["unrecorded"]


def test_commit_gets_trailers_note_and_entry_and_survives_amend(sim):
    repo = sim.repo
    sim.prompt()
    sim.claude("m.py", "a = 1\nb = 2\nc = 3\n")
    sim.stop()
    sim.human("m.py", "a = 1\nb = 2\nc = 3\nmine = 4\n")
    git(repo, "add", "m.py")
    git(repo, "commit", "-q", "-m", "add m")
    msg = git(repo, "log", "-1", "--format=%B")
    assert "AI-Use: 4 lines: 75% Claude, 25% me" in msg
    prov_id = [ln for ln in msg.splitlines() if ln.startswith("Prov-Id:")][0].split()[1]
    commits = [e for e in sim.store.entries() if e["type"] == "commit"]
    assert commits[-1]["body"]["lines"] == {"claude": 3, "human": 1}
    assert commits[-1]["body"]["prov_id"] == prov_id
    assert '"claude": 3' in git(repo, "notes", "--ref=prov", "show", "HEAD")

    sim.human("m.py", "a = 1\nb = 2\nc = 3\nmine = 4\nmore = 5\n")
    git(repo, "commit", "-q", "--amend", "-a", "--no-edit")
    msg2 = git(repo, "log", "-1", "--format=%B")
    assert "AI-Use: 5 lines: 60% Claude, 40% me" in msg2
    assert msg2.count("AI-Use:") == 1 and f"Prov-Id: {prov_id}" in msg2
    assert sim.labels("m.py") == ["claude"] * 3 + ["human"] * 2
    commits = [e for e in sim.store.entries() if e["type"] == "commit"]
    assert len(commits) == 2 and commits[-1]["body"]["prov_id"] == prov_id
    rewrites = [e for e in sim.store.entries() if e["type"] == "vcs_event"]
    assert any(e["body"].get("how") == "amend" for e in rewrites)


def test_rebase_keeps_labels(sim):
    repo = sim.repo
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    git(repo, "checkout", "-q", "-b", "feature")
    sim.prompt()
    sim.claude("feat.py", "f = 1\n")
    sim.stop()
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "feat")
    git(repo, "checkout", "-q", "main")
    sim.human("main.py", "m = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "main work")
    git(repo, "checkout", "-q", "feature")
    git(repo, "rebase", "-q", "main")
    assert sim.labels("feat.py") == ["claude"]
    assert sim.labels("main.py") == ["human"]
    head_tree = gitutil.text(str(repo), "rev-parse", "HEAD^{tree}")
    parent_tree = gitutil.text(str(repo), "rev-parse", "HEAD~1^{tree}")
    attr = Attribution.load(sim.store, "proj")
    assert changed_line_counts(attr, str(repo), parent_tree, head_tree) == {"claude": 1}


def test_partially_staged_file_falls_back_to_line_matching(sim):
    repo = sim.repo
    sim.prompt()
    sim.claude("m.py", "a = 1\n")
    sim.stop()
    git(repo, "add", "m.py")  # stage Claude's version
    (repo / "m.py").write_text("a = 1\nnever_observed_separately = 2\n")
    git(repo, "commit", "-q", "-m", "staged only")
    msg = git(repo, "log", "-1", "--format=%B")
    assert "AI-Use: 1 lines: 100% Claude" in msg


def test_state_loss_does_not_invent_human_lines(sim):
    sim.prompt()
    sim.claude("m.py", "c = 1\n")
    sim.stop()
    (sim.store.state_dir / "proj-proj.json").unlink()
    git(sim.repo, "update-ref", "-d", "refs/prov/last")
    sim.human("m.py", "c = 1\nlater = 2\n")  # first observation after the loss: new baseline
    sim.human("m.py", "c = 1\nlater = 2\nmine = 3\n")
    assert sim.labels("m.py") == ["claude", "unrecorded", "human"]


def test_combine_table():
    assert combine("claude", "human") == "mixed"
    assert combine("human", "claude") == "mixed"
    assert combine("mixed", "human") == "mixed"
    assert combine("pre-ledger", "human") == "pre-ledger"
    assert combine("unrecorded", "human") == "unrecorded"
    assert combine("pre-ledger", "claude") == "claude"
    assert combine("human", "unattributed") == "unattributed"


# ---- cases found by the independent review: never label Claude's lines human ----

CLAUDE_BLOCK = "def solve(a, b):\n    total = a + b\n    scaled = total * 2\n    return scaled\n"


def feature_branch(sim):
    """main has shared.py; Claude adds a function on `feat`; main changes another region."""
    repo = sim.repo
    sim.human("shared.py", "TOP = 1\n\n\nBOTTOM = 2\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    git(repo, "checkout", "-q", "-b", "feat")
    sim.prompt()
    sim.claude("shared.py", "TOP = 1\n\n\n" + CLAUDE_BLOCK + "\n\nBOTTOM = 2\n")
    sim.stop()
    git(repo, "commit", "-q", "-am", "claude adds solve")
    assert "100% Claude" in git(repo, "log", "-1", "--format=%B")
    git(repo, "checkout", "-q", "main")
    sim.human("shared.py", "TOP = 100\n\n\nBOTTOM = 2\n")
    git(repo, "commit", "-q", "-am", "main changes top")


def claude_lines(sim, path="shared.py"):
    rep = sim.report(path)
    return [lab for text, lab in zip(rep["lines"], rep["labels"], strict=True)
            if text.strip() and text in CLAUDE_BLOCK]  # fmt: skip


def last_trailer(sim):
    return [ln for ln in git(sim.repo, "log", "-1", "--format=%B").splitlines()
            if ln.startswith("AI-Use:")][-1]  # fmt: skip


def test_rebase_onto_changed_file_keeps_claude(sim):
    feature_branch(sim)
    git(sim.repo, "checkout", "-q", "feat")
    git(sim.repo, "rebase", "-q", "main")
    assert claude_lines(sim) == ["claude"] * 4
    assert "human" not in sim.report("shared.py")["labels"][3:8]


def test_cherry_pick_keeps_claude(sim):
    feature_branch(sim)
    git(sim.repo, "cherry-pick", "feat")
    assert claude_lines(sim) == ["claude"] * 4
    assert "100% Claude" in last_trailer(sim)


def test_non_ff_merge_keeps_claude(sim):
    feature_branch(sim)
    git(sim.repo, "merge", "-q", "--no-edit", "feat")
    assert claude_lines(sim) == ["claude"] * 4
    assert "me" not in last_trailer(sim)


def test_conflicted_merge_resolved_by_hand_keeps_claude(sim):
    repo = sim.repo
    feature_branch(sim)
    sim.human("shared.py", "TOP = 100\n\n\nBOTTOM = 222\n")
    git(repo, "commit", "-q", "-am", "main changes bottom too")
    git(repo, "checkout", "-q", "feat")
    sim.prompt()
    sim.claude("shared.py", "TOP = 1\n\n\n" + CLAUDE_BLOCK + "\n\nBOTTOM = 3\n")
    sim.stop()
    git(repo, "commit", "-q", "-am", "claude changes bottom")
    git(repo, "checkout", "-q", "main")
    import subprocess

    subprocess.run(["git", "-C", str(repo), "merge", "feat"], capture_output=True)
    (repo / "shared.py").write_text("TOP = 100\n\n\n" + CLAUDE_BLOCK + "\n\nBOTTOM = 222\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--no-edit")
    assert claude_lines(sim) == ["claude"] * 4
    assert "me" not in last_trailer(sim)


def test_stash_edit_pop_keeps_claude(sim):
    repo = sim.repo
    sim.human("shared.py", "TOP = 1\n\n\nBOTTOM = 2\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    sim.prompt()
    sim.claude("shared.py", "TOP = 1\n\n\n" + CLAUDE_BLOCK + "\n\nBOTTOM = 2\n")
    sim.stop()
    git(repo, "stash", "-q")
    sim.human("other.py", "x = 1\n")
    git(repo, "stash", "pop", "-q")
    sim.obs("manual")
    assert claude_lines(sim) == ["claude"] * 4


def test_reset_hard_to_foreign_commit_is_not_human(sim, tmp_path):
    repo = sim.repo
    sim.human("shared.py", "TOP = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    import subprocess

    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True)
    (clone / "shared.py").write_text("TOP = 1\nfrom_elsewhere = 1\n")
    git(clone, "-c", "core.hooksPath=/dev/null", "commit", "-q", "-am", "elsewhere")
    git(repo, "fetch", "-q", str(clone), "main")
    git(repo, "reset", "-q", "--hard", "FETCH_HEAD")
    sim.obs("manual")
    assert sim.labels("shared.py") == ["human", "unrecorded"]


def test_delete_then_restore_keeps_claude(sim):
    sim.prompt()
    sim.claude("m.py", "keep = 0\n" + CLAUDE_BLOCK)
    sim.stop()
    sim.human("m.py", "keep = 0\n")
    sim.human("m.py", "keep = 0\n" + CLAUDE_BLOCK + "mine = 1\n")
    assert sim.labels("m.py") == ["claude"] * 5 + ["human"]


def test_slow_tool_call_is_never_human(sim):
    sim.prompt()
    sim.obs("pre", tool_use_id="slow")
    (sim.repo / "m.py").write_text("slow = 1\n")
    sim.t += 40 * 60  # the result arrives 40 minutes later
    sim.obs("post", tool_use_id="slow", tool_name="Bash")
    assert sim.labels("m.py") == ["claude"]


def test_stop_while_agent_call_is_open(sim):
    sim.prompt()
    sim.obs("pre", tool_use_id="bg", agent=True)
    sim.stop()
    (sim.repo / "m.py").write_text("late = 1\n")
    sim.obs("post", tool_use_id="bg", tool_name="Write", file_path=str(sim.repo / "m.py"))
    assert sim.labels("m.py") == ["claude"]


def test_post_without_seen_pre_is_unattributed(sim):
    (sim.repo / "m.py").write_text("orphan = 1\n")
    sim.obs("post", tool_use_id="never-seen", tool_name="Bash")
    assert sim.labels("m.py") == ["unattributed"]


def test_session_start_mid_turn_does_not_end_the_turn(sim):
    sim.prompt()
    sim.obs("session_start")  # e.g. after compaction
    (sim.repo / "m.py").write_text("who = 1\n")
    sim.obs("manual")
    assert sim.labels("m.py") == ["unattributed"]


def test_quiet_turn_stays_alive_through_read_only_tools(sim):
    sim.prompt()
    for _ in range(5):
        sim.t += 20 * 60
        snapshot.touch(sim.store, "proj", sim.session, now=sim.t)  # Read, Grep, ...
    (sim.repo / "m.py").write_text("who = 1\n")
    sim.obs("manual")
    assert sim.labels("m.py") == ["unattributed"]


def test_two_sessions_one_stops_other_still_in_turn(sim):
    other = Sim(sim.store, sim.repo, session="s2")
    other.t = sim.t
    sim.prompt()
    other.prompt()
    other.t += 5
    other.stop()
    sim.t = other.t + 5
    (sim.repo / "m.py").write_text("who = 1\n")
    sim.obs("manual")
    assert sim.labels("m.py") == ["unattributed"]


def test_retyping_a_line_claude_once_wrote_stays_claude(sim):
    sim.prompt()
    sim.claude("m.py", "special_value = compute(41) + 1\n")
    sim.stop()
    sim.human("m.py", "other = 0\n")
    sim.human("m.py", "other = 0\nspecial_value = compute(41) + 1\nfresh_idea = 7\n")
    # the line that took the place of Claude's only line is not purely mine
    assert sim.labels("m.py") == ["mixed", "claude", "human"]


def test_large_untracked_file_is_left_out_and_does_not_block(sim):
    big = sim.repo / "weights.bin"
    with open(big, "wb") as f:
        f.truncate(3 * 1024 * 1024)
    sim.prompt()
    sim.claude("m.py", "a = 1\n")
    sim.stop()
    tree = snapshot.snapshot_tree(str(sim.repo))
    assert "weights.bin" not in gitutil.ls_tree(str(sim.repo), tree)
    assert sim.labels("m.py") == ["claude"]
    assert git(sim.repo, "status", "--porcelain").count("weights.bin") == 1  # user's view intact


def test_commit_note_anchors_the_ledger_head(sim):
    import json

    sim.human("m.py", "a = 1\n")
    git(sim.repo, "add", "-A")
    git(sim.repo, "commit", "-q", "-m", "c")
    note = json.loads(git(sim.repo, "notes", "--ref=prov", "show", "HEAD"))
    commit = [e for e in sim.store.entries() if e["type"] == "commit"][-1]
    assert note["ledger_head"] == commit["hash"]


# ---- second review: `human` needs positive evidence ----


def no_human(sim, path):
    labels = sim.labels(path)
    assert labels and "human" not in labels, labels
    return labels


def test_skipped_snapshots_never_turn_claude_into_human(sim, monkeypatch):
    real = snapshot.snapshot

    def too_slow(root, timeout=60.0):
        raise gitutil.GitError("git add: timed out")

    monkeypatch.setattr(snapshot, "snapshot", too_slow)
    for kind, kw in [("prompt", {}), ("pre", {"tool_use_id": "w1"})]:
        with pytest.raises(gitutil.GitError):
            sim.obs(kind, **kw)
    (sim.repo / "m.py").write_text("by_claude = 1\n")
    for kind, kw in [("post", {"tool_use_id": "w1", "tool_name": "Write"}), ("stop", {})]:
        with pytest.raises(gitutil.GitError):
            sim.obs(kind, **kw)
    monkeypatch.setattr(snapshot, "snapshot", real)
    sim.obs("manual")  # `prov attr`, or the next commit
    assert sim.labels("m.py") == ["unattributed"]
    git(sim.repo, "add", "-A")
    git(sim.repo, "commit", "-q", "-m", "c")
    assert "me" not in last_trailer(sim)
    # once a snapshot has succeeded, hand edits count again
    sim.human("m.py", "by_claude = 1\nmine = 2\n")
    assert sim.labels("m.py") == ["unattributed", "human"]


def test_leftover_index_lock_is_not_a_stale_snapshot(sim):
    import os

    sim.prompt()
    lock = sim.repo / ".git" / "prov-index.lock"
    lock.write_text("")
    sim.obs_fail = None
    tid = "w2"
    with pytest.raises(gitutil.GitError):
        sim.obs("pre", tool_use_id=tid)
    (sim.repo / "m.py").write_text("by_claude = 1\n")
    with pytest.raises(gitutil.GitError):
        sim.obs("post", tool_use_id=tid, tool_name="Write", file_path=str(sim.repo / "m.py"))
    os.utime(lock, (1, 1))  # the lock is old now: its owner is gone
    sim.stop()
    assert not lock.exists()
    assert sim.labels("m.py") == ["unattributed"]


def test_file_too_large_to_store_then_trimmed_is_not_human(sim):
    big = "".join(f"row_{i} = {i}\n" for i in range(60000))
    assert len(big) > snapshot.MAX_BLOB
    sim.prompt()
    sim.claude_bash(lambda: (sim.repo / "data.py").write_text(big))
    sim.stop()
    sim.human("data.py", "".join(f"row_{i} = {i}\n" for i in range(50)))
    assert set(no_human(sim, "data.py")) == {"unrecorded"}


def test_ignored_file_then_unignored_is_not_human(sim):
    sim.human(".gitignore", "gen.py\nbuild/\n")
    sim.prompt()
    sim.claude_bash(lambda: (sim.repo / "gen.py").write_text("g = 1\n"))
    sim.claude("build/out.py", "o = 1\n")
    sim.stop()
    sim.human(".gitignore", "")
    assert no_human(sim, "gen.py") == ["unrecorded"]
    assert no_human(sim, "build/out.py") == ["unrecorded"]
    sim.human("really_new.py", "n = 1\n")
    assert sim.labels("really_new.py") == ["human"]


def test_oversized_untracked_file_then_trimmed_is_not_human(sim):
    sim.prompt()
    sim.claude_bash(lambda: (sim.repo / "log.txt").write_text("line\n" * 500_000))
    sim.stop()
    sim.human("log.txt", "line\nkept\n")
    assert set(no_human(sim, "log.txt")) == {"unrecorded"}


def test_reformatting_by_hand_does_not_make_lines_human(sim):
    body = "".join(f"    value_{i}=compute(arg_{i},other_{i})\n" for i in range(60))
    sim.prompt()
    sim.claude("m.py", "def f():\n" + body + "    return wrap(first_argument, second_argument)\n")
    sim.stop()
    formatted = "".join(f"        value_{i} = compute(arg_{i}, other_{i})\n" for i in range(60))
    sim.human(
        "m.py",
        "class K:\n    def f():\n" + formatted
        + "        return wrap(\n            first_argument,\n            second_argument,\n"
        "        )\n",
    )  # fmt: skip
    labels = sim.labels("m.py")
    assert labels[0] in ("human", "mixed")  # really new, but inside a rewritten block
    assert set(labels[1:]) <= {"claude", "mixed"}, labels


def test_copy_of_claudes_block_into_another_file_stays_claude(sim):
    sim.prompt()
    sim.claude("a.py", CLAUDE_BLOCK)
    sim.stop()
    sim.human("b.py", "# my module\n" + CLAUDE_BLOCK + "mine = 1\n")
    assert sim.labels("b.py") == ["human"] + ["claude"] * 4 + ["human"]


def test_cut_and_paste_across_two_snapshots_stays_claude(sim):
    sim.prompt()
    sim.claude("a.py", "keep = 0\n" + CLAUDE_BLOCK)
    sim.stop()
    sim.human("a.py", "keep = 0\n")  # cut, snapshot in between
    sim.human("b.py", CLAUDE_BLOCK)  # paste
    assert sim.labels("b.py") == ["claude"] * 4


def test_lost_state_with_surviving_ref_is_a_baseline(sim):
    sim.prompt()
    for f in sim.store.state_dir.glob("*proj*.json"):
        f.unlink()
    (sim.repo / "m.py").write_text("who = 1\n")  # Claude's turn is still running
    sim.obs("manual")
    assert sim.labels("m.py") == ["unrecorded"]
    actors = [e["body"]["actor"] for e in sim.store.entries() if e["type"] == "transition"]
    assert actors[-1] == "baseline"
    sim.stop()
    sim.human("m.py", "who = 1\nmine = 2\n")
    assert sim.labels("m.py") == ["unrecorded", "human"]


def foreign_commit(sim, tmp_path, files):
    """A commit made elsewhere (no hooks, never observed), fetched into the repository."""
    import subprocess

    repo = sim.repo
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True)
    for name, content in files.items():
        (clone / name).write_text(content)
    git(clone, "add", "-A")
    git(clone, "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", "elsewhere")
    git(repo, "fetch", "-q", str(clone), "main")


FOREIGN = "".join(f"foreign_{i} = compute({i})\n" for i in range(8))


@pytest.mark.parametrize("how", ["show", "cherry-pick -n", "apply", "apply --index", "read-tree"])
@pytest.mark.parametrize("edit", [False, True])
def test_content_of_an_unrecorded_commit_is_not_human(sim, tmp_path, how, edit):
    import subprocess

    repo = sim.repo
    sim.human("mine.py", "top = 1\n")
    foreign_commit(sim, tmp_path, {"x.py": FOREIGN})
    (repo / "secret.key").write_text("k\n")
    (repo / "secret.key").chmod(0)  # an unreadable file must not switch the check off
    sim.obs("manual")
    if how == "show":
        out = subprocess.run(["git", "-C", str(repo), "show", "FETCH_HEAD:x.py"],
                             capture_output=True)  # fmt: skip
        (repo / "x.py").write_bytes(out.stdout)
    elif how.startswith("apply"):
        patch = subprocess.run(["git", "-C", str(repo), "diff", "HEAD", "FETCH_HEAD"],
                               capture_output=True).stdout  # fmt: skip
        subprocess.run(["git", "-C", str(repo), *how.split()], input=patch, check=True)
    elif how == "read-tree":
        git(repo, "read-tree", "-u", "-m", "HEAD", "FETCH_HEAD")
    else:
        git(repo, *how.split(), "FETCH_HEAD")
    if edit:  # one hand edit before the next snapshot
        (repo / "x.py").write_text(FOREIGN.replace("compute(3)", "compute(33)") + "mine = 1\n")
    sim.obs("manual")
    labels = sim.labels("x.py")
    assert labels[:3] == ["unrecorded"] * 3 and labels[4:8] == ["unrecorded"] * 4
    if edit:
        assert labels[8] == "human"


def test_hand_work_staged_before_the_snapshot_is_mine(sim):
    repo = sim.repo
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    (repo / "m.py").write_text("mine = 1\nalso_mine = 2\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "by hand")
    assert last_trailer(sim) == "AI-Use: 2 lines: 100% me"
    (repo / "m.py").write_text("mine = 1\nalso_mine = 2\nthird = 3\n")
    git(repo, "commit", "-q", "-am", "by hand again")
    assert last_trailer(sim) == "AI-Use: 1 lines: 100% me"
    (repo / "m.py").write_text("mine = 1\nalso_mine = 2\nthird = 3\nfourth = 4\n")
    git(repo, "add", "m.py")
    sim.prompt()  # staged, then a Claude event takes the snapshot
    sim.stop()
    assert sim.labels("m.py") == ["human"] * 4
    git(repo, "stash")
    git(repo, "stash", "pop")
    sim.human("m.py", "mine = 1\nalso_mine = 2\nthird = 3\nfourth = 4\nfifth = 5\n")
    assert sim.labels("m.py")[-1] == "human"


def test_foreign_check_that_cannot_run_gives_no_evidence(sim, monkeypatch):
    def broken(root, paths, timeout=5.0):
        raise gitutil.GitError("git log: timed out")

    monkeypatch.setattr(snapshot, "foreign_lines", broken)
    sim.human("m.py", "mine = 1\n")
    assert sim.labels("m.py") == ["unrecorded"]


def test_foreign_line_equal_to_one_of_mine_is_not_human(sim, tmp_path):
    repo = sim.repo
    sim.human("shared.py", "def mine():\n    return result\n")
    foreign_commit(sim, tmp_path, {
        "shared.py": "def mine():\n    return result\n\n\ndef theirs(q):\n    return result\n"
    })  # fmt: skip
    git(repo, "merge", "-q", "FETCH_HEAD")
    assert sim.labels("shared.py") == ["human", "human", "unrecorded", "unrecorded",
                                       "unrecorded", "unrecorded"]  # fmt: skip


def test_my_own_block_keeps_its_label_through_a_real_merge(sim):
    repo = sim.repo
    sim.human("shared.py", "TOP = 1\n\n\nBOTTOM = 2\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    git(repo, "checkout", "-q", "-b", "feat")
    sim.human("shared.py", "TOP = 1\n\n\n" + CLAUDE_BLOCK + "\n\nBOTTOM = 2\n")  # typed by me
    git(repo, "commit", "-q", "-am", "my block")
    git(repo, "checkout", "-q", "main")
    sim.human("shared.py", "TOP = 100\n\n\nBOTTOM = 2\n")
    git(repo, "commit", "-q", "-am", "top")
    git(repo, "merge", "-q", "--no-edit", "feat")
    assert claude_lines(sim) == ["human"] * 4


def test_squash_and_fixup_trailers_count_the_whole_commit(sim):
    repo = sim.repo
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    sim.human("m.py", "mine = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "mine")
    for n, how in enumerate(("fixup", "squash")):
        sim.prompt()
        sim.claude(f"c{n}.py", CLAUDE_BLOCK)
        sim.stop()
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", f"claude {n}")
        git(repo, "-c", f"sequence.editor=sed -i -e '2s/^pick/{how}/'", "-c", "core.editor=true",
            "rebase", "-q", "-i", "HEAD~2")  # fmt: skip
        want = 1 + 4 * (n + 1)
        assert last_trailer(sim).startswith(
            f"AI-Use: {want} lines: {round(400 * (n + 1) / want)}% Claude"
        )
        assert git(repo, "log", "-1", "--format=%B").count("AI-Use:") == 1


# ---- third review ----


@pytest.mark.parametrize("before, after", [
    ("    return compute_the_value(alpha_argument, beta_argument, gamma_argument, delta)\n",
     "    return compute_the_value(\n        alpha_argument, beta_argument, gamma_argument, delta\n"
     "    )\n"),
    ("function f(a) { return a + 1; }\n", "function f(a) {\n  return a + 1;\n}\n"),
])  # fmt: skip
def test_lines_a_formatter_wraps_are_not_human(sim, before, after):
    sim.prompt()
    sim.claude("m.txt", "head\n" + before + "tail\n")
    sim.stop()
    sim.human("m.txt", "head\n" + after + "tail\n")
    labels = sim.labels("m.txt")
    assert labels[0] == labels[-1] == "claude"
    assert set(labels[1:-1]) == {"mixed"}


def aged(path, seconds=30):
    """Make a file look as if it was last written before the previous snapshot."""
    import os
    import time

    t = time.time() - seconds
    os.utime(path, (t, t))


def test_claudes_file_moved_in_from_an_unstored_place_is_not_human(sim, tmp_path):
    import os

    repo = sim.repo
    sim.human(".gitignore", "scratch/\n")
    outside = tmp_path / "draft.py"
    sim.prompt()
    sim.claude("scratch/gen.py", "g = 1\ng2 = 2\n")
    sim.claude_bash(lambda: outside.write_text("d = 1\n"))

    def locked():
        (repo / "locked.py").write_text("l = 1\n")
        (repo / "locked.py").chmod(0)

    sim.claude_bash(locked)
    sim.stop()
    for p in (repo / "scratch" / "gen.py", outside, repo / "locked.py"):
        aged(p)
    os.rename(repo / "scratch" / "gen.py", repo / "gen.py")
    os.rename(outside, repo / "draft.py")
    (repo / "locked.py").chmod(0o644)
    sim.human("new.py", "n = 1\n")
    assert sim.labels("gen.py") == ["unrecorded"] * 2
    assert sim.labels("draft.py") == ["unrecorded"]
    assert sim.labels("locked.py") == ["unrecorded"]
    assert sim.labels("new.py") == ["human"]


def test_unreadable_last_snapshot_falls_back_to_a_baseline(sim):
    sim.human("m.py", "mine = 1\n")
    state = sim.store.read_state("proj-proj")
    state["last_tree"] = "0" * 39 + "1"  # the object was pruned
    sim.store.write_state("proj-proj", state)
    git(sim.repo, "update-ref", "-d", "refs/prov/last")
    (sim.repo / "m.py").write_text("mine = 1\nwho = 2\n")
    entry = sim.obs("manual")
    assert entry["body"]["actor"] == "baseline"
    assert sim.store.read_state("proj-proj")["gap"] is False
    sim.human("m.py", "mine = 1\nwho = 2\nmine_again = 3\n")
    assert sim.labels("m.py") == ["human", "unrecorded", "human"]


def test_commit_entry_and_note_ignore_a_wrong_cache(sim):
    import json

    sim.prompt()
    sim.claude("m.py", CLAUDE_BLOCK)
    sim.stop()
    Attribution.load(sim.store, "proj", use_cache=True)
    cache_file = sim.store.state_dir / "attr-proj.json"
    cache = json.loads(cache_file.read_text())
    human = Attribution.load(sim.store, "proj").labels
    cache["labels"] = {k: [[1, len(v)]] for k, v in human.items()}  # everything "human"
    cache["path_known"] = {}
    cache_file.write_text(json.dumps(cache))
    git(sim.repo, "add", "-A")
    git(sim.repo, "commit", "-q", "-m", "c")
    commit = [e for e in sim.store.entries() if e["type"] == "commit"][-1]
    want = {"claude": 4, "pre-ledger": 2}
    assert commit["body"]["lines"] == want
    assert json.loads(git(sim.repo, "notes", "--ref=prov", "show", "HEAD"))["lines"] == want


def test_message_body_is_left_alone(sim):
    import subprocess

    sim.human("m.py", "a = 1\n")
    git(sim.repo, "add", "-A")
    body = ("subject\n\nAI-Use: I wrote this by hand, see my notes\n\n"
            "More text.\n\nProv-Id: is explained in the docs\n")  # fmt: skip
    subprocess.run(["git", "-C", str(sim.repo), "commit", "-q", "-F", "-"], input=body.encode(),
                   check=True)  # fmt: skip
    msg = git(sim.repo, "log", "-1", "--format=%B")
    assert "AI-Use: I wrote this by hand, see my notes" in msg
    assert "Prov-Id: is explained in the docs" in msg
    assert "AI-Use: 3 lines: 33% me, 67% pre-ledger" in msg
    commit = [e for e in sim.store.entries() if e["type"] == "commit"][-1]
    assert len(commit["body"]["prov_id"]) == 19 and f"Prov-Id: {commit['body']['prov_id']}" in msg


def test_commit_reusing_a_message_is_not_an_amend(sim):
    import json

    repo = sim.repo
    sim.human("m.py", "a = 1\nb = 2\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "first")
    sim.human("m.py", "a = 1\nb = 2\nc = 3\n")
    git(repo, "commit", "-q", "-a", "-C", "HEAD")
    assert last_trailer(sim) == "AI-Use: 1 lines: 100% me"
    assert json.loads(git(repo, "notes", "--ref=prov", "show", "HEAD"))["lines"] == {"human": 1}
    assert git(repo, "log", "-1", "--format=%B").count("Prov-Id:") == 1
    ids = [e["body"]["prov_id"] for e in sim.store.entries() if e["type"] == "commit"]
    assert len(set(ids)) == len(ids)  # a new commit gets its own id


def test_claude_copying_my_file_does_not_take_it_from_me(sim):
    mine = "from .core import run\n__all__ = ['run']\nVERSION = 1\n"
    sim.human("a/mod.py", mine)
    git(sim.repo, "add", "-A")
    git(sim.repo, "commit", "-q", "-m", "mine")
    sim.prompt()
    sim.claude_bash(lambda: (sim.repo / "copy.py").write_text(mine))
    sim.claude("a/mod.py", "x\n")
    sim.claude("a/mod.py", mine)  # deleted and written back identical
    sim.stop()
    assert sim.labels("a/mod.py") == ["human"] * 3
    assert sim.labels("copy.py") == ["human"] * 3  # labels belong to the content (a limit)
    attr = Attribution.load(sim.store, "proj")
    head = gitutil.text(str(sim.repo), "rev-parse", "HEAD^{tree}")
    assert changed_line_counts(attr, str(sim.repo), gitutil.EMPTY_TREE, head)["human"] == 3


def test_amend_with_a_new_message_counts_the_whole_commit(sim):
    repo = sim.repo
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    sim.prompt()
    sim.claude("m.py", CLAUDE_BLOCK)
    sim.stop()
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "claude")
    first = git(repo, "log", "-1", "--format=%B")
    sim.human("m.py", CLAUDE_BLOCK + "mine = 1\n")
    for flag in ("--amend", "--amen"):
        git(repo, "commit", "-q", "-a", flag, "-m", "reworded")
        msg = git(repo, "log", "-1", "--format=%B")
        assert "AI-Use: 5 lines: 80% Claude, 20% me" in msg and msg.count("AI-Use:") == 1
        prov_id = [ln for ln in first.splitlines() if ln.startswith("Prov-Id:")][0]
        assert prov_id in msg and msg.count("Prov-Id:") == 1


def test_file_moved_over_an_existing_one_is_not_human(sim, tmp_path):
    import os

    outside = tmp_path / "theirs.py"
    outside.write_text("mine = 1\nforeign_a = 1\nforeign_b = 2\n")
    aged(outside)
    os.rename(outside, sim.repo / "first.py")  # the very first change after `prov init`
    sim.obs("manual")
    assert sim.labels("first.py") == ["unrecorded"] * 3
    sim.human("m.py", "mine = 1\n")
    outside.write_text("mine = 1\nforeign_c = 3\nforeign_d = 4\n")
    aged(outside)
    os.rename(outside, sim.repo / "m.py")
    sim.obs("manual")
    assert sim.labels("m.py") == ["human", "unrecorded", "unrecorded"]


# ---- properties the third reviewer's mutations showed to be untested ----


def actor_of(entry):
    return entry["body"]["actor"]


def test_line_memory_ignores_all_whitespace(sim):
    sim.prompt()
    sim.claude("m.py", "keep = 0\nx=compute(a,b)\n")
    sim.stop()
    sim.human("m.py", "keep = 0\n")
    sim.human("m.py", "keep = 0\nx = compute(a, b)\n")
    assert sim.labels("m.py") == ["claude", "claude"]


def test_block_rule_needs_exactly_three_lines(sim):
    three = "alpha = load(1)\nbeta = load(2)\ngamma = load(3)\n"
    sim.prompt()
    sim.claude("a.py", three + "delta = load(4)\n")
    sim.stop()
    sim.human("three.py", three)
    sim.human("two.py", "alpha = load(1)\nbeta = load(2)\n")
    assert sim.labels("three.py") == ["claude"] * 3
    assert sim.labels("two.py") == ["human"] * 2  # documented limit


def test_line_memory_keeps_the_label_least_favourable_to_me(sim):
    sim.prompt()
    sim.claude("m.py", "first = make(1)\nsecond = make(2)\n")
    sim.stop()
    sim.human("m.py", "first = make(1)\nfirst = make(1)\n")  # second line now mixed, same text
    assert sim.labels("m.py") == ["claude", "mixed"]
    sim.human("m.py", "other = 0\n")
    sim.human("m.py", "other = 0\nextra = 1\nfirst = make(1)\n")
    assert sim.labels("m.py")[-1] == "claude"


def test_rename_carries_the_line_memory(sim):
    sim.prompt()
    sim.claude("a.py", "one = 1\ntwo = 2\nthree = 3\nfour = 4\n")
    sim.stop()
    git(sim.repo, "add", "-A")
    git(sim.repo, "mv", "a.py", "b.py")
    sim.obs("manual")
    sim.human("b.py", "one = 1\nthree = 3\nfour = 4\n")
    sim.human("b.py", "one = 1\nthree = 3\nfour = 4\ntwo = 2\n")
    assert sim.labels("b.py") == ["claude"] * 4


def test_too_many_ignored_paths_means_no_evidence_for_new_files(sim, monkeypatch):
    sim.human(".gitignore", "*.log\n")
    (sim.repo / "a.log").write_text("x\n")
    monkeypatch.setattr(snapshot, "HIDDEN_MAX", 0)
    sim.obs("manual")
    sim.human("new.py", "n = 1\n")
    assert sim.labels("new.py") == ["unrecorded"]


def test_missing_list_of_hidden_paths_means_no_evidence(sim):
    (sim.store.state_dir / "hidden-proj.json").unlink()  # e.g. the first run after an upgrade
    sim.human("new.py", "n = 1\n")
    assert sim.labels("new.py") == ["unrecorded"]
    sim.human("next.py", "n = 2\n")
    assert sim.labels("next.py") == ["human"]


def test_git_add_timeout_never_yields_a_stale_tree(sim, monkeypatch):
    real = gitutil.run

    def slow_add(root, *args, **kw):
        if "add" in args:
            (sim.repo / ".git" / "prov-index.lock").write_text("")
            raise gitutil.GitError("git -c: Command 'git add' timed out after 2 seconds")
        return real(root, *args, **kw)

    (sim.repo / "m.py").write_text("x = 1\n")
    monkeypatch.setattr(gitutil, "run", slow_add)
    with pytest.raises(gitutil.GitError):
        snapshot.snapshot(str(sim.repo), timeout=2.0)
    assert not (sim.repo / ".git" / "prov-index.lock").exists()
    monkeypatch.setattr(gitutil, "run", real)
    assert "m.py" in gitutil.ls_tree(str(sim.repo), snapshot.snapshot_tree(str(sim.repo)))


def test_git_operation_after_a_missed_snapshot_is_still_vcs(sim):
    state = sim.store.read_state("proj-proj")
    state["gap"] = True
    sim.store.write_state("proj-proj", state)
    (sim.repo / "m.py").write_text("x = 1\n")
    assert actor_of(sim.obs("git:post-checkout")) == "vcs"


def test_lines_git_changes_never_inherit_by_similarity(sim):
    sim.human("m.py", "value = compute(1)\n")
    (sim.repo / "m.py").write_text("value = compute(2)\n")
    sim.obs("git:post-merge")
    assert sim.labels("m.py") == ["unrecorded"]


@pytest.mark.parametrize("signal", ["busy", "reflog", "head", "stash"])
def test_each_sign_of_a_git_operation_is_enough(sim, signal):
    repo = sim.repo
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    sim.obs("manual")
    kw = {}
    if signal == "busy":
        (repo / ".git" / "MERGE_HEAD").write_text(git(repo, "rev-parse", "HEAD") + "\n")
    elif signal == "reflog":
        kw["git_action"] = "pull --rebase"
    elif signal == "head":
        git(repo, "-c", "core.hooksPath=/dev/null", "commit", "-q", "--allow-empty", "-m", "x")
    else:
        (repo / "legacy.py").write_text("stashed = 1\n")
        git(repo, "stash")
    (repo / "m.py").write_text("x = 1\n")
    assert actor_of(sim.obs("manual", **kw)) == "vcs"
    (repo / ".git" / "MERGE_HEAD").unlink(missing_ok=True)
    sim.human("mine.py", "y = 1\n")
    assert sim.labels("mine.py") == ["human"]
