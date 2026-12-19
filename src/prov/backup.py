"""Backup of the raw log to its own private git remote (R8), `prov amend` and `prov void` (R9)."""

from __future__ import annotations

import subprocess
import time

from . import gitutil
from .store import HUMAN_SHELL, Store, short

# Entry types a person may correct or void. Captured facts (prompts, tool calls,
# transitions, commits, transcript chunks) cannot be amended or voided at all.
AMENDABLE = {"evidence", "hours", "decision", "review", "loop_iteration"}
HUMAN_ONLY = {"decision", "hours"}


def _git(store: Store, *args: str, check: bool = True, timeout: float = 300.0) -> str:
    return gitutil.text(str(store.root), *args, check=check, timeout=timeout)


def remote_url(store: Store) -> str | None:
    try:
        return _git(store, "remote", "get-url", "origin") or None
    except gitutil.GitError:
        return None


def backup(store: Store, *, remote: str | None = None, create: str | None = None,
           push: bool = True, accept_changed_history: bool = False) -> list[str]:  # fmt: skip
    """Commit the raw log and push it. Returns messages for the user."""
    msgs = []
    store.ensure()
    if not (store.root / ".git").exists():
        _git(store, "init", "-q", "-b", "main")
    from .verify import verify

    if remote and not remote_url(store):
        _git(store, "remote", "add", "origin", remote)
    if create and not remote_url(store):
        proc = subprocess.run(
            ["gh", "repo", "create", create, "--private", "--source", str(store.root),
             "--remote", "origin"],
            capture_output=True, text=True, env=gitutil.env(),
        )  # fmt: skip
        if proc.returncode != 0:
            raise SystemExit(f"could not create the private repository: {proc.stderr.strip()}")
        msgs.append(f"created private repository {create}")

    changed = check_against_last_commit(store) + check_history(store)
    if changed and not accept_changed_history:
        raise SystemExit(
            "prov backup refused: the raw log no longer matches what was backed up before:\n  "
            + "\n  ".join(changed[:10])
            + "\nBacking this up would make a rewritten log look legitimate. If you know why "
            "it changed, run `prov backup --accept-changed-history`; the change stays visible "
            "in the backup history."
        )
    rep = verify(store)
    if changed:
        msgs.append("WARNING: backing up a log whose backed-up history changed (as requested)")
    if not rep.ok:
        msgs.append(
            f"WARNING: prov verify reports {len(rep.problems)} problem(s). Backing up anyway so "
            "nothing is lost; run `prov verify` and keep the previous backup."
        )
    url = remote_url(store)
    entry = store.append(
        "backup",
        {"head_before": store.head(), "entries": rep.entries, "verified": rep.ok,
         "pushed_to_remote": bool(url and push)},
    )  # fmt: skip
    _git(store, "add", "-A")
    status = _git(store, "status", "--porcelain")
    if status:
        _git(
            store, "-c", "user.name=prov", "-c", "user.email=prov@localhost", "commit", "-q",
            "-m", f"prov backup {entry['ts']} head {entry['hash'][:12]}",
        )  # fmt: skip
        msgs.append(f"committed raw log ({rep.entries + 1} entries)")
    if not url:
        msgs.append(
            "NOT pushed: no remote configured. Run `prov backup --create <name>` to create a "
            "private GitHub repository, or `prov backup --remote <url>`."
        )
        return msgs
    if not push:
        msgs.append("not pushed (--no-push)")
        return msgs
    try:
        _git(store, "push", "-q", "-u", "origin", "HEAD")
    except gitutil.GitError as exc:
        msgs.append(f"PUSH FAILED: {exc}")
        return msgs
    meta = store.read_state("meta")
    meta["last_backup"] = time.time()
    store.write_state("meta", meta)
    msgs.append(f"pushed to {url}")
    return msgs


def check_against_last_commit(store: Store) -> list[str]:
    """Compare the working files of the raw log with its last commit.

    Log files may only have grown; objects and transcript chunks may only have
    been added. Anything else means committed evidence was changed afterwards.
    """
    problems = []
    root = str(store.root)
    if not (store.root / ".git").exists() or not gitutil.head(root):
        return problems
    out = gitutil.run(root, "diff", "--name-status", "-z", "HEAD", "--").split(b"\0")
    i = 0
    while i + 1 < len(out):
        status, path = out[i].decode(), out[i + 1].decode(errors="replace")
        i += 2
        if status.startswith("R"):
            i += 1
        top = path.split("/", 1)[0]
        if top in ("objects", "transcripts"):
            problems.append(f"{path} was changed or removed after it was backed up")
        elif top == "log":
            if status != "M":
                problems.append(f"{path} was removed or replaced after it was backed up")
                continue
            old = gitutil.run(root, "show", f"HEAD:{path}")
            try:
                new = (store.root / path).read_bytes()
            except OSError:
                new = b""
            if not new.startswith(old):
                problems.append(f"{path}: lines that were already backed up have changed")
    return problems


def check_history(store: Store) -> list[str]:
    """Walk the backup commits: between any two, log files may only have grown and
    objects and transcript chunks may only have been added. A rewrite that was itself
    committed (by `prov backup` or by hand) shows up here."""
    problems = []
    root = str(store.root)
    if not (store.root / ".git").exists() or not gitutil.head(root):
        return problems
    commits = gitutil.text(root, "rev-list", "--reverse", "HEAD", "--").split()
    for older, newer in zip(commits, commits[1:], strict=False):
        out = gitutil.run(root, "diff-tree", "-r", "-z", "--raw", "--no-commit-id", older, newer,
                          "--", "log", "objects", "transcripts").split(b"\0")  # fmt: skip
        i = 0
        while i + 1 < len(out):
            meta, path = out[i].decode().split(), out[i + 1].decode(errors="replace")
            i += 2
            status, old_blob, new_blob = meta[4], meta[2], meta[3]
            if status == "A":
                continue
            where = f"backup {newer[:10]}"
            if not path.startswith("log/") or status != "M":
                problems.append(f"{where}: {path} was changed or removed after an earlier backup")
                continue
            blobs = gitutil.read_blobs(root, [old_blob, new_blob])
            if not blobs.get(new_blob, b"").startswith(blobs.get(old_blob, b"\0")):
                problems.append(f"{where}: {path}: lines of an earlier backup were changed")
    return problems


def _validate(entry_type: str, body: dict, store: Store) -> None:
    from datetime import date as _date

    if entry_type == "hours":
        from . import hours

        cfg = hours.load_config(store)
        if not isinstance(body["hours"], (int, float)) or isinstance(body["hours"], bool):
            raise ValueError("hours must be a number")
        if not 0 < body["hours"] <= 24:
            raise ValueError("hours must be between 0 and 24 for one entry")
        if cfg["items"] and body["id"] not in cfg["items"]:
            raise ValueError(f"unknown ID {body['id']!r}")
        _date.fromisoformat(str(body["date"]))
    elif entry_type == "evidence":
        from .decisions import EVIDENCE_KINDS

        if body["kind"] not in EVIDENCE_KINDS:
            raise ValueError(f"kind must be one of {', '.join(EVIDENCE_KINDS)}")
        _date.fromisoformat(str(body["date"]))
        if not str(body["summary"]).strip():
            raise ValueError("a summary is required")


def amend(store: Store, ref: str, changes: dict, context: str) -> dict:
    """Write a corrected copy of an entry that supersedes it. The original stays."""
    return store.append_checked(lambda: _amendment(store, ref, changes, context))


def _amendment(store: Store, ref: str, changes: dict, context: str) -> dict:
    old = store.find(ref)
    if old["type"] not in AMENDABLE:
        raise ValueError(f"{old['type']} entries are recorded facts and cannot be amended")
    if old["type"] in HUMAN_ONLY and context != "tty":
        raise ValueError(f"{old['type']} entries can only be amended by you in {HUMAN_SHELL}")
    if old["id"] in store.voided():
        raise ValueError("this entry was voided")
    superseded = {e["supersedes"] for e in store.entries() if e.get("supersedes")}
    if old["id"] in superseded:
        raise ValueError("this entry was already superseded; amend the newest version")
    unknown = [k for k in changes if k not in old["body"]]
    if unknown:
        raise ValueError(f"unknown field(s): {', '.join(unknown)}")
    for key, value in changes.items():
        before = old["body"][key]
        numeric = isinstance(before, (int, float)) and not isinstance(before, bool)
        same = isinstance(value, (int, float)) if numeric else isinstance(value, type(before))
        if before is not None and (not same or isinstance(value, bool) != isinstance(before, bool)):
            raise ValueError(f"{key} must stay a {type(before).__name__}")
    body = {**old["body"], **changes}
    _validate(old["type"], body, store)
    if old["type"] == "decision":
        from .decisions import normalize

        body = {**body, **normalize(body)}
    return {
        "type": old["type"], "body": body, "project": old.get("project"),
        "session": old.get("session"), "context": context, "supersedes": old["id"],
    }  # fmt: skip


def void(store: Store, ref: str, reason: str, context: str) -> dict:
    """Cancel an entry with a void event that supersedes its newest version, so it no
    longer counts. The original and its amends stay. `ref` may name any version."""
    return store.append_checked(lambda: _void_event(store, ref, reason, context))


def _void_event(store: Store, ref: str, reason: str, context: str) -> dict:
    old = store.find(ref)
    if old["type"] not in AMENDABLE:
        raise ValueError(f"{old['type']} entries cannot be voided")
    if old["type"] in HUMAN_ONLY and context != "tty":
        raise ValueError(f"{old['type']} entries can only be voided by you in {HUMAN_SHELL}")
    if not reason.strip():
        raise ValueError("a reason is required")
    done = store.voided().get(old["id"])
    if done:
        raise ValueError(f"already voided on {done['ts'][:10]}: {done['body']['reason']}")
    newer: dict[str, list[str]] = {}
    for e in store.entries():
        if e.get("supersedes"):
            newer.setdefault(e["supersedes"], []).append(e["id"])
    newest, todo = [], [old["id"]]
    while todo:
        eid = todo.pop()
        todo += newer.get(eid, [])
        if eid not in newer:
            newest.append(eid)
    if len(newest) > 1:  # two amends of one version, possible in logs written by 1.0.0
        ids = ", ".join(sorted(short(i) for i in newest))
        raise ValueError(f"this entry has several current versions; void each by its id: {ids}")
    return {
        "type": "annotation",
        "body": {"kind": "voided", "entry_id": old["id"], "reason": reason.strip()},
        "project": old.get("project"), "session": old.get("session"),
        "context": context, "supersedes": newest[0],
    }  # fmt: skip
