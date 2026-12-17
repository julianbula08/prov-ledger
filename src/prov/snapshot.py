"""Working-tree snapshots and the transitions between them.

Every observation point (a hook firing) records the working tree as a git
tree object, built with a private index so the user's index and working tree
are never touched. The difference from the previous snapshot becomes a
`transition` entry with an actor:

    claude        the change happened while a Claude tool call was open
    human         the change happened while no Claude turn was running and
                  git was not in the middle of moving code around
    unattributed  the change happened inside a Claude turn but outside any
                  tool call, or was seen by a tool result whose start was
                  not seen (could be either; never claimed as human)
    vcs           git moved the tree (checkout, merge, rebase, cherry-pick,
                  reset, pull, stash)
    baseline      first snapshot after tracking state was lost

A change is only `human` when the record is complete: the previous snapshot
succeeded (otherwise the state carries a `gap` mark and the change is
`unattributed`) and the tracking state was intact (otherwise `baseline`). Each
changed file also notes whether it was hidden from the previous snapshot
(ignored or too large) and which of its lines an unrecorded commit or stash
already contains; attribution gives such lines `unrecorded` instead of `human`.

`human` is the only label that makes a claim for the user, so every doubtful
case goes elsewhere. File contents of both sides are stored in the ledger's
object store, so attribution can be recomputed without the project repository.
"""

from __future__ import annotations

import os
import time

from . import gitutil
from .store import Store

MAX_BLOB = 512 * 1024  # larger files are tracked but their lines are not labelled
MAX_UNTRACKED = 2 * 1024 * 1024  # larger untracked files are left out of snapshots
OPEN_CALL_TTL = 6 * 3600  # a tool call with no result after this long is forgotten
TURN_TTL = 30 * 60  # a turn with no hook activity at all after this long counts as ended
HOOK_ADD_TIMEOUT = 2.0  # seconds `git add` may take inside a Claude Code hook
STALE_LOCK = 3  # seconds after which a leftover prov-index.lock is removed (hooks stop at 2 s)
HIDDEN_MAX = 5000  # more ignored paths than this are not listed
MTIME_SLACK = 1.0  # seconds of tolerance when comparing a file's mtime with a snapshot
FOREIGN_PATHS = 200  # more changed files than this are not compared with unrecorded commits
FOREIGN_RECORDS = 400  # file versions read from unrecorded commits per observation

EDIT_TOOLS = {"Edit", "Write", "NotebookEdit", "MultiEdit"}
_GIT_BUSY = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply",
             "BISECT_LOG")  # fmt: skip
VCS_HOOKS = {"post-checkout", "post-merge", "post-rewrite"}


def _left(deadline: float) -> float:
    return max(0.2, deadline - time.monotonic())


def _scan(root: str, git_dir: str, extra: dict[str, str], deadline: float) -> str:
    """Write an excludes file that adds oversized untracked files to the user's own
    excludes."""
    out = gitutil.run(root, "ls-files", "-z", "-o", "--exclude-standard", extra_env=extra,
                      timeout=_left(deadline), check=False)  # fmt: skip
    big = []
    for raw in out.split(b"\0"):
        if not raw:
            continue
        rel = raw.decode(errors="surrogateescape")
        full = os.path.join(root, rel)
        try:
            size = os.path.getsize(full)
        except OSError:
            continue
        if size > MAX_UNTRACKED:
            big.append(rel)
    lines = []
    try:
        user = gitutil.text(root, "config", "--get", "core.excludesFile", check=False)
        user = (
            os.path.expanduser(user)
            if user
            else os.path.join(
                os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                "git",
                "ignore",
            )
        )
        with open(user, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        pass
    for rel in big:
        escaped = "".join("\\" + c if c in "*?[]!# \\" else c for c in rel)
        lines.append("/" + escaped)
    path = os.path.join(git_dir, "prov-exclude")
    with open(path, "w", encoding="utf-8", errors="surrogateescape") as f:
        f.write("\n".join(lines) + "\n")
    return path


def _hidden(root: str, excludes: str, extra: dict[str, str], deadline: float) -> list[str] | None:
    """Paths the snapshot cannot see (ignored or oversized). None if there are too many."""
    out = gitutil.run(root, "-c", f"core.excludesFile={excludes}", "ls-files", "-z", "-o", "-i",
                      "--exclude-standard", "--directory", extra_env=extra,
                      timeout=_left(deadline), check=False)  # fmt: skip
    paths = sorted(p.decode(errors="surrogateescape") for p in out.split(b"\0") if p)
    return paths if len(paths) <= HIDDEN_MAX else None


class Snap:
    def __init__(self, tree: str, hidden: list[str] | None):
        self.tree, self.hidden = tree, hidden


def snapshot(root: str, timeout: float = 60.0) -> Snap:
    """Write the working tree as a git tree using a private index. Raises GitError if
    git does not finish within `timeout` or the private index cannot be updated; a
    stale tree is never returned."""
    deadline = time.monotonic() + timeout
    git_dir = gitutil.git_dir(root)
    index = os.path.join(git_dir, "prov-index")
    lock = index + ".lock"
    extra = {"GIT_INDEX_FILE": index}
    excludes = _scan(root, git_dir, extra, deadline)
    add = ("-c", f"core.excludesFile={excludes}", "add", "-A", "--ignore-errors")
    for attempt in (1, 2):
        try:
            gitutil.run(root, *add, extra_env=extra, timeout=_left(deadline))
            break
        except gitutil.GitError as exc:
            msg = str(exc)
            if "timed out" in msg.lower():
                _unlink(lock)  # our own git was stopped and left it behind
                raise
            if ".lock" not in msg:
                break  # unreadable files and the like; --ignore-errors added the rest
            try:
                stale = time.time() - os.path.getmtime(lock) > STALE_LOCK
            except OSError:
                stale = True
            if attempt == 2 or not stale:
                raise
            _unlink(lock)
    tree = gitutil.text(root, "write-tree", extra_env=extra, timeout=_left(deadline))
    return Snap(tree, _hidden(root, excludes, extra, deadline))


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def snapshot_tree(root: str, timeout: float = 60.0) -> str:
    return snapshot(root, timeout).tree


def diff_trees(root: str, old: str, new: str) -> list[dict]:
    out = gitutil.run(root, "diff-tree", "-r", "-M", "-z", "--raw", "--no-commit-id", old, new)
    parts = out.split(b"\0")
    changes = []
    i = 0
    while i < len(parts):
        meta = parts[i]
        if not meta.startswith(b":"):
            i += 1
            continue
        old_mode, new_mode, old_sha, new_sha, status = meta[1:].decode().split()
        path = parts[i + 1].decode(errors="surrogateescape")
        i += 2
        change = {"status": status[0], "path": path}
        if status[0] in "RC":
            change["old_path"] = path
            change["path"] = parts[i].decode(errors="surrogateescape")
            i += 1
        if old_mode == "160000" or new_mode == "160000":
            continue  # submodule pointers carry no lines
        change["old"] = None if set(old_sha) == {"0"} else old_sha
        change["new"] = None if set(new_sha) == {"0"} else new_sha
        changes.append(change)
    return changes


def is_text(data: bytes) -> bool:
    return len(data) <= MAX_BLOB and b"\0" not in data[:8192]


def _store_contents(store: Store, root: str, changes: list[dict]) -> None:
    shas = sorted({c[k] for c in changes for k in ("old", "new") if c.get(k)})
    blobs = gitutil.read_blobs(root, shas)
    saved: dict[str, str | None] = {}
    for sha, data in blobs.items():
        saved[sha] = store.put_object(data) if is_text(data) else None
    for c in changes:
        c["old_obj"] = saved.get(c["old"]) if c.get("old") else None
        c["new_obj"] = saved.get(c["new"]) if c.get("new") else None


def _state_name(project: str) -> str:
    return f"proj-{project}"


def read_state(store: Store, project: str) -> dict:
    state = store.read_state(_state_name(project))
    state.setdefault("open", {})
    state.setdefault("turns", {})
    # older state files stored a bare timestamp per open call
    state["open"] = {
        k: v if isinstance(v, dict) else {"t": v, "s": None, "agent": False}
        for k, v in state["open"].items()
    }
    return state


def _expire(state: dict, now: float) -> None:
    state["open"] = {k: v for k, v in state["open"].items() if now - v["t"] < OPEN_CALL_TTL}
    state["turns"] = {k: t for k, t in state["turns"].items() if now - t < TURN_TTL}


def _git_marks(root: str) -> dict:
    """Where HEAD and the stash point, and whether git is in the middle of an operation."""
    out = gitutil.text(root, "rev-parse", "HEAD", "refs/stash", check=False).split()
    shas = [x if len(x) == 40 and x.isalnum() else None for x in out] + [None, None]
    try:
        git_dir = gitutil.git_dir(root)
        busy = any(os.path.exists(os.path.join(git_dir, name)) for name in _GIT_BUSY)
    except gitutil.GitError:
        busy = False
    return {"head": shas[0], "stash": shas[1], "busy": busy}


def _git_moved_code(state: dict, marks: dict, kind: str, git_action: str | None) -> bool:
    """True if git itself (not a person typing) may be responsible for a change."""
    if kind.startswith("git:") and kind[4:] in VCS_HOOKS:
        return True
    if marks["busy"]:
        return True
    if git_action and not git_action.startswith("commit"):
        return True  # git sets GIT_REFLOG_ACTION for rebase, cherry-pick, pull, merge, revert
    if "head" in state and state["head"] != marks["head"]:
        return True  # HEAD moved since the last snapshot (reset, pull, checkout without hook)
    return "stash" in state and state["stash"] != marks["stash"]


def touch(store: Store, project: str, session: str | None, now: float | None = None) -> None:
    """Note that a session's turn is still alive (called for events that take no snapshot)."""
    if not session:
        return
    now = time.time() if now is None else now
    with store.lock(f"proj-{project}", timeout=store.lock_timeout):
        state = read_state(store, project)
        if session in state["turns"]:
            state["turns"][session] = now
            store.write_state(_state_name(project), state)


def _norm_lines(data: bytes) -> set[str]:
    return {"".join(ln.split()) for ln in data.decode("utf-8", "replace").splitlines()} - {""}


def foreign_lines(root: str, paths: list[str], timeout: float = 5.0) -> dict[str, set[str]]:
    """For each path: the lines (without whitespace) that commits without a prov note,
    or stashes, added to that path. Such content reached the repository through git
    and was never observed being written. Commits made in this project carry a note
    (`githooks.record_commit`), so the user's own staged or committed work is not here.
    Raises GitError if git cannot answer."""
    noted = {
        ln.split()[1]
        for ln in gitutil.text(root, "notes", "--ref=prov", "list", check=False).splitlines()
        if len(ln.split()) == 2
    }
    stashes = set(
        gitutil.text(root, "reflog", "show", "--format=%H", "refs/stash", check=False).split()
    )
    revs = ["--all", "--reflog"]
    if gitutil.text(root, "rev-parse", "-q", "--verify", "FETCH_HEAD", check=False):
        revs.append("FETCH_HEAD")
    out = gitutil.run(root, "log", "-z", "--raw", "--no-abbrev", "--no-renames",
                      "--diff-merges=first-parent", "--format=%x01%H %P", *revs, "--", *paths,
                      timeout=timeout)  # fmt: skip
    wanted: list[tuple[str, str | None, str]] = []  # path, old blob, new blob
    for block in out.split(b"\x01"):
        parts = block.split(b"\0")
        head = parts[0].decode().split()
        if not head:
            continue
        commit, parents = head[0], head[1:]
        if commit in noted or (len(parents) > 1 and commit not in stashes):
            continue  # recorded here, or a merge (its content comes from other commits)
        i = 1
        while i + 1 < len(parts):
            meta = parts[i].lstrip(b"\n")
            if not meta.startswith(b":"):
                i += 1
                continue
            _m1, _m2, old, new, _status = meta[1:].decode().split()
            path = parts[i + 1].decode(errors="surrogateescape")
            i += 2
            if set(new) != {"0"}:
                wanted.append((path, None if set(old) == {"0"} else old, new))
    wanted = wanted[:FOREIGN_RECORDS]
    blobs = gitutil.read_blobs(root, sorted({b for _, o, n in wanted for b in (o, n) if b}))
    found: dict[str, set[str]] = {}
    for path, old, new in wanted:
        added = _norm_lines(blobs.get(new, b"")) - _norm_lines(blobs.get(old, b"") if old else b"")
        if added:
            found.setdefault(path, set()).update(added)
    return found


def _mark_foreign(store: Store, root: str, changes: list[dict]) -> None:
    """Note for each changed file which of its lines an unrecorded commit already has.
    If that cannot be checked, the file is marked `unchecked` (no evidence either way)."""
    targets = [c for c in changes if c.get("new_obj")]
    if not targets:
        return
    try:
        if len(targets) > FOREIGN_PATHS:
            raise gitutil.GitError("too many changed files")
        found = foreign_lines(root, [c["path"] for c in targets])
    except gitutil.GitError:
        for c in targets:
            c["unchecked"] = True
        return
    for c in targets:
        lines = found.get(c["path"])
        if not lines:
            continue
        present = sorted(lines & _norm_lines(store.get_object(c["new_obj"])))
        if present:
            c["foreign"] = store.put_json(present)


def _was_hidden(path: str, hidden: list[str] | None) -> bool:
    """True if `path` could not be seen by the previous snapshot (or that is unknown)."""
    if hidden is None:
        return True
    known = set(hidden)
    if path in known:
        return True
    parts = path.split("/")
    return any("/".join(parts[:i]) + "/" in known for i in range(1, len(parts)))


def _older_than(path: str, moment: float | None) -> bool:
    """True if the file was last written clearly before `moment`."""
    if moment is None:
        return False
    try:
        return os.lstat(path).st_mtime < moment - MTIME_SLACK
    except OSError:
        return False


def save_hidden(store: Store, project: str, hidden: list[str] | None) -> None:
    store.write_state(f"hidden-{project}", {"paths": hidden})


def _load_hidden(store: Store, project: str) -> list[str] | None:
    return store.read_state(f"hidden-{project}").get("paths")


def _register(state: dict, kind: str, session, tool_use_id, agent: bool, now: float) -> None:
    """Update open calls and running turns for this event."""
    if kind == "pre" and tool_use_id:
        state["open"][tool_use_id] = {"t": now, "s": session, "agent": agent}
    elif kind == "post" and tool_use_id:
        state["open"].pop(tool_use_id, None)
    if not session:
        return
    if kind in ("prompt", "pre", "post"):
        state["turns"][session] = now
    elif kind == "stop":
        state["turns"].pop(session, None)
        # calls of background subagents may still be running after the main agent stops
        state["open"] = {k: v for k, v in state["open"].items() if v["s"] != session or v["agent"]}
    elif kind == "session_end":
        state["turns"].pop(session, None)
        state["open"] = {k: v for k, v in state["open"].items() if v["s"] != session}


def observe(
    store: Store,
    project: str,
    root: str,
    kind: str,
    *,
    session: str | None = None,
    tool_use_id: str | None = None,
    tool_name: str | None = None,
    file_path: str | None = None,
    agent: bool = False,
    git_action: str | None = None,
    context: str = "hook",
    now: float | None = None,
    timeout: float = 60.0,
) -> dict | None:
    """Take a snapshot; record a transition if the tree changed. Returns the entry or None.

    `kind` is one of: session_start, prompt, pre, post, stop, session_end, manual,
    or `git:<hook name>`.

    The event itself (open call, running turn) is registered before the snapshot and
    the state is marked as having a gap. Only a successful snapshot clears the mark,
    so if this process is stopped or git is too slow, the next transition knows that
    something was missed and never calls the change `human`.
    """
    now = time.time() if now is None else now
    with store.lock(f"proj-{project}", timeout=max(store.lock_timeout, 1.0)):
        state = read_state(store, project)
        _expire(state, now)
        lost = "last_tree" not in state  # tracking state is gone: nothing is known
        gap = bool(state.get("gap"))
        was_open, had_turns = dict(state["open"]), bool(state["turns"])
        _register(state, kind, session, tool_use_id, agent, now)
        state["gap"] = True
        store.write_state(_state_name(project), state)

        started = time.time()
        snap = snapshot(root, timeout=timeout)
        tree = snap.tree
        marks = _git_marks(root)
        last = state.get("last_tree")
        if not last:
            try:
                last = gitutil.text(root, "rev-parse", "--verify", "-q", "refs/prov/last")
            except gitutil.GitError:
                last = None

        entry = None
        changes: list[dict] = []
        if last is not None and tree != last:
            try:
                changes = diff_trees(root, last, tree)
            except gitutil.GitError:
                last = None  # the previous snapshot is gone (pruned, re-cloned): start over
        if last is None:
            entry = store.append(
                "transition",
                {"from": None, "to": tree, "actor": "baseline", "cause": kind, "files": []},
                project=project,
                session=session,
                context=context,
            )
        elif tree != last:
            overrides: dict[str, str] = {}
            # The decision uses the state as it was BEFORE this observation.
            if lost:
                actor = "baseline"
            elif _git_moved_code(state, marks, kind, git_action):
                actor = "vcs"
            elif gap:
                actor = "unattributed"  # an earlier snapshot was missed
            elif was_open:
                actor = "claude"
                only_this = set(was_open) == {tool_use_id}
                if kind == "post" and only_this and tool_name in EDIT_TOOLS and file_path:
                    target = os.path.realpath(file_path)
                    for c in changes:
                        if os.path.realpath(os.path.join(root, c["path"])) != target:
                            overrides[c["path"]] = "unattributed"
            elif kind == "post" or had_turns:
                # A tool result is never evidence of human work, even if its start was missed.
                actor = "unattributed"
            else:
                actor = "human"
            _store_contents(store, root, changes)
            hidden_before = None if lost else _load_hidden(store, project)
            for c in changes:
                if (c["status"] == "A" and _was_hidden(c["path"], hidden_before)) or (
                    c["status"] in "AM"
                    and _older_than(os.path.join(root, c["path"]), state.get("last_ok"))
                ):
                    # ignored or too large before, or last written before the previous
                    # snapshot (moved in from a place snapshots do not see): not new
                    c["hidden"] = True
            if actor == "human":
                _mark_foreign(store, root, changes)
            body = {"from": last, "to": tree, "actor": actor, "cause": kind, "files": changes}
            if overrides:
                body["overrides"] = overrides
            if gap:
                body["gap"] = True
            if tool_use_id:
                body["tool_use_id"] = tool_use_id
            entry = store.append(
                "transition", body, project=project, session=session, context=context
            )

        if snap.hidden != _load_hidden(store, project) or lost:
            save_hidden(store, project, snap.hidden)
        state["head"], state["stash"] = marks["head"], marks["stash"]
        if tree != state.get("last_tree"):
            state["last_tree"] = tree
            gitutil.run(root, "update-ref", "refs/prov/last", tree, check=False)
        state["gap"] = False
        state["last_ok"] = started
        store.write_state(_state_name(project), state)
        return entry


def latest_session(store: Store, project: str) -> str | None:
    """The session with the most recent turn activity in this project, if any."""
    turns = read_state(store, project)["turns"]
    return max(turns, key=turns.get) if turns else None
