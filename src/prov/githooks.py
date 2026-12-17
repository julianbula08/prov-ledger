"""Handlers for the git hooks that `prov init` installs in a project.

prepare-commit-msg  adds `AI-Use:` and `Prov-Id:` trailers to the message
post-commit         records the commit and attaches a git note (refs/notes/prov)
post-rewrite        records old -> new commit ids after amend and rebase
post-checkout,
post-merge          record that git, not a person, changed the working tree
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections import Counter

from . import gitutil, registry, snapshot
from .attribution import Attribution, changed_line_counts, share_text
from .store import Store, new_id, short

AI_KEY = "AI-Use"
ID_KEY = "Prov-Id"
NOTES_REF = "prov"


def dispatch(store: Store, name: str, args: list[str]) -> None:
    root = gitutil.toplevel(os.getcwd())
    found = registry.find(store, root) if root else None
    if not found:
        return
    project, root = found
    handler = HANDLERS.get(name)
    if handler:
        handler(store, project, root, args)


def _observe(store: Store, project: str, root: str, name: str) -> None:
    try:
        snapshot.observe(
            store,
            project,
            root,
            f"git:{name}",
            session=snapshot.latest_session(store, project),
            git_action=os.environ.get("GIT_REFLOG_ACTION"),
            context="git-hook",
        )
    except Exception as exc:  # noqa: BLE001
        store.log_error(f"githook-snapshot:{name}", repr(exc))


def _tree_of(root: str, rev: str | None) -> str:
    if not rev:
        return gitutil.EMPTY_TREE
    return gitutil.text(root, "rev-parse", f"{rev}^{{tree}}")


def ai_line(counts: Counter | dict, prov_id: str | None = None) -> str:
    text = share_text(counts)
    return f"{text} (prov {short(prov_id)})" if prov_id else text


def commit_counts(
    store: Store, project: str, root: str, rev: str = "HEAD", use_cache: bool = False
) -> Counter:
    parents = gitutil.text(root, "rev-list", "--parents", "-n", "1", rev).split()[1:]
    old = _tree_of(root, parents[0]) if parents else gitutil.EMPTY_TREE
    attr = Attribution.load(store, project, use_cache=use_cache)
    return changed_line_counts(attr, root, old, _tree_of(root, rev))


def staged_counts(store: Store, project: str, root: str, amend: bool = False) -> Counter:
    """Attribution of what is about to be committed (index vs. HEAD, or vs. HEAD^ on amend)."""
    extra = {}
    if os.environ.get("GIT_INDEX_FILE"):
        # `git commit -a` and `git commit <paths>` use a temporary index
        extra["GIT_INDEX_FILE"] = os.environ["GIT_INDEX_FILE"]
    tree = gitutil.text(root, "write-tree", extra_env=extra)
    head = gitutil.head(root)
    base = head
    if amend and head:
        parents = gitutil.text(root, "rev-list", "--parents", "-n", "1", head).split()[1:]
        base = parents[0] if parents else None
    attr = Attribution.load(store, project, use_cache=True)
    return changed_line_counts(attr, root, _tree_of(root, base), tree)


# Only lines in exactly the form prov writes are read or removed, so a sentence of the
# user's that happens to start with "AI-Use:" or "Prov-Id:" is left alone.
_OURS = {
    AI_KEY: r"(?:\d+ lines: \d+% [^\n]*|no line changes)",
    ID_KEY: r"[0-9a-f]{19}",
}


def _trailer(message: str, key: str) -> str | None:
    found = re.findall(rf"^{re.escape(key)}:[ \t]*({_OURS[key]})[ \t]*$", message, flags=re.M)
    return found[-1].strip() if found else None


def _commit_argv(pid: int | None = None) -> list[str] | None:
    """Command line of the `git commit` process this hook runs under, if it can be found.
    Git gives the hook the same arguments for `--amend` and `-C HEAD`, and none that
    reveal `--amend -m`, so the command line is the only place that tells them apart."""
    pid = os.getppid() if pid is None else pid
    for _ in range(5):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = f.read().decode(errors="replace").split("\0")
            with open(f"/proc/{pid}/stat") as f:
                parent = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return None
        if os.path.basename(argv[0]) == "git" and "commit" in argv:
            return argv
        pid = parent
    return None


def _is_amend(argv: list[str]) -> bool:
    # git accepts unique prefixes of long options; "--am" is the shortest for --amend
    return any(a.startswith("--am") and "--amend".startswith(a) for a in argv)


def _squashing(root: str) -> bool:
    """True while `git rebase -i` folds a commit into the previous one (squash, fixup).
    Git then replaces HEAD, like --amend, but does not tell the hook so."""
    try:
        with open(os.path.join(gitutil.git_dir(root), "rebase-merge", "done")) as f:
            done = [ln.split() for ln in f.read().splitlines() if ln.strip()]
    except (OSError, gitutil.GitError):
        return False
    return bool(done) and done[-1][0] in ("squash", "s", "fixup", "f")


def on_prepare_commit_msg(store: Store, project: str, root: str, args: list[str]) -> None:
    if not args:
        return
    msg_file = args[0]
    source = args[1] if len(args) > 1 else ""
    sha = args[2] if len(args) > 2 else ""
    _observe(store, project, root, "prepare-commit-msg")
    head = gitutil.head(root)
    # git passes "HEAD" (or the commit id) as third argument for --amend
    argv = _commit_argv()
    if argv is not None:
        amend = bool(head) and _is_amend(argv)  # also `--amend -m`, which git does not report
        reuse = source == "commit" and not amend  # -C/-c: a new commit with an old message
    else:  # an alias, or no /proc: fall back on what git tells the hook
        amend = source == "commit" and bool(head) and sha in ("HEAD", head)
        reuse = False
    amend = amend or (bool(head) and _squashing(root))
    with open(msg_file, encoding="utf-8", errors="surrogateescape") as f:
        message = f.read()
    prov_id = None if reuse else _trailer(message, ID_KEY)
    if not prov_id and amend:  # a new message for the same commit keeps its id
        prov_id = _trailer(
            gitutil.text(root, "log", "-1", "--format=%B", head, check=False), ID_KEY
        )
    prov_id = prov_id or new_id()
    # A squashed message carries the trailers of every folded commit; keep only ours.
    ours = "|".join(f"{k}:[ \\t]*{v}" for k, v in _OURS.items())
    cleaned = re.sub(rf"^(?:{ours})[ \t]*\n?", "", message, flags=re.M)
    if cleaned != message:
        with open(msg_file, "w", encoding="utf-8", errors="surrogateescape") as f:
            f.write(cleaned)
    counts = staged_counts(store, project, root, amend=amend)
    gitutil.run(
        root,
        "interpret-trailers",
        "--in-place",
        "--if-exists",
        "add",
        "--trailer",
        f"{AI_KEY}: {ai_line(counts)}",
        "--trailer",
        f"{ID_KEY}: {prov_id}",
        msg_file,
    )


def record_commit(store: Store, project: str, root: str, rev: str, rewrites: str | None = None):
    sha = gitutil.text(root, "rev-parse", rev)
    state = store.read_state(f"commits-{project}")
    seen = state.get("seen", [])
    if sha in seen:
        return None
    info = gitutil.text(root, "show", "-s", "--format=%T%n%P%n%aI%n%B", sha).split("\n", 3)
    tree, parents, date = info[0], info[1].split(), info[2]
    message = info[3] if len(info) > 3 else ""
    # A full replay: the cache is not evidence and must not reach the permanent record.
    counts = commit_counts(store, project, root, sha)
    body = {
        "sha": sha,
        "tree": tree,
        "parents": parents,
        "author_date": date,
        "branch": gitutil.branch(root),
        "prov_id": _trailer(message, ID_KEY),
        "subject": message.split("\n", 1)[0][:200],
        "lines": dict(counts),
    }
    if rewrites:
        body["rewrites"] = rewrites
    entry = store.append(
        "commit",
        body,
        project=project,
        session=snapshot.latest_session(store, project),
        context="git-hook",
    )
    # `ledger_head` anchors the raw log in the project's history: `prov verify` checks
    # that every anchored entry is still in the log (detects a truncated tail).
    note = json.dumps(
        {"prov_id": body["prov_id"], "lines": body["lines"], "ledger_head": entry.get("hash")},
        sort_keys=True,
    )
    gitutil.run(root, "notes", f"--ref={NOTES_REF}", "add", "-f", "-m", note, sha, check=False)
    state["seen"] = [*seen, sha][-500:]
    store.write_state(f"commits-{project}", state)
    return entry


def on_post_commit(store: Store, project: str, root: str, args: list[str]) -> None:
    _observe(store, project, root, "post-commit")
    record_commit(store, project, root, "HEAD")


def on_post_rewrite(store: Store, project: str, root: str, args: list[str]) -> None:
    _observe(store, project, root, "post-rewrite")
    pairs = []
    try:
        for line in sys.stdin.read().splitlines():
            parts = line.split()
            if len(parts) >= 2:
                pairs.append(parts[:2])
    except (OSError, ValueError):
        pass
    store.append(
        "vcs_event",
        {"hook": "post-rewrite", "how": args[0] if args else None, "rewritten": pairs},
        project=project,
        context="git-hook",
    )
    for old, new in pairs:
        try:
            record_commit(store, project, root, new, rewrites=old)
        except gitutil.GitError:
            continue


def on_vcs(name: str):
    def handler(store: Store, project: str, root: str, args: list[str]) -> None:
        _observe(store, project, root, name)
        store.append(
            "vcs_event",
            {"hook": name, "args": args[:3], "git_head": gitutil.head(root)},
            project=project,
            context="git-hook",
        )

    return handler


HANDLERS = {
    "prepare-commit-msg": on_prepare_commit_msg,
    "post-commit": on_post_commit,
    "post-rewrite": on_post_rewrite,
    "post-checkout": on_vcs("post-checkout"),
    "post-merge": on_vcs("post-merge"),
}
