"""Decision log (R3) and manual evidence (R4).

A `decision_draft` can be written by anyone, including Claude. It counts for
nothing until a person confirms it at a terminal; confirmation writes a
`decision` entry that supersedes the draft. A rejected draft is superseded by
an `annotation`. The draft itself stays in the log either way.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
from datetime import date

from .store import HUMAN_SHELL, Store, invocation_context, short

TYPES = ("idea", "decision", "rejection", "change")
WHO = ("me", "claude", "both")
DECIDERS = (*WHO, "open")
EVIDENCE_KINDS = ("chat", "note", "derivation", "other")
FIELDS = ("type", "title", "proposed_by", "decided_by", "rationale", "alternatives", "links",
          "tags", "public")  # fmt: skip


def normalize(raw: dict) -> dict:
    """Validate a draft/decision body and fill defaults. Raises ValueError."""
    body = {
        "type": raw.get("type", "decision"),
        "title": str(raw.get("title", "")).strip(),
        "proposed_by": raw.get("proposed_by", "claude"),
        "decided_by": raw.get("decided_by", "me"),
        "rationale": str(raw.get("rationale", "")).strip(),
        "alternatives": [str(a).strip() for a in raw.get("alternatives", []) if str(a).strip()],
        "links": list(raw.get("links", [])),
        "tags": [str(t).strip() for t in raw.get("tags", []) if str(t).strip()],
        "public": bool(raw.get("public", False)),
    }
    if body["type"] not in TYPES:
        raise ValueError(f"type must be one of {', '.join(TYPES)}")
    if not body["title"]:
        raise ValueError("title is required")
    if body["proposed_by"] not in WHO:
        raise ValueError(f"proposed_by must be one of {', '.join(WHO)}")
    if body["decided_by"] not in DECIDERS:
        raise ValueError(f"decided_by must be one of {', '.join(DECIDERS)}")
    for link in body["links"]:
        if not (isinstance(link, dict) and link.get("kind") and link.get("ref")):
            raise ValueError("each link needs a kind and a ref")
    return body


def parse_link(text: str) -> dict:
    """`kind:ref`, e.g. `commit:abc123`, `chat:https://claude.ai/chat/...`, `note:path`."""
    kind, sep, ref = text.partition(":")
    if not sep or not ref:
        return {"kind": "url", "ref": text}
    if kind in ("http", "https"):
        return {"kind": "url", "ref": text}
    return {"kind": kind, "ref": ref}


def add_draft(store: Store, raw: dict, project: str | None, session: str | None) -> dict:
    body = normalize(raw)
    if invocation_context() != "tty":
        body["public"] = False  # only you, in `prov confirm`, can mark a text public
    if session and not any(link["kind"] == "session" for link in body["links"]):
        body["links"].append({"kind": "session", "ref": session})
    entry = store.append("decision_draft", body, project=project, session=session)
    _recount(store)
    return entry


def pending(store: Store) -> list[dict]:
    return store.effective({"decision_draft"})


def confirmed(store: Store) -> list[dict]:
    return store.effective({"decision"})


def _recount(store: Store) -> None:
    meta = store.read_state("meta")
    meta["pending_drafts"] = len(pending(store))
    store.write_state("meta", meta)


def human_terminal() -> str | None:
    """None if a person is at a terminal; otherwise the reason confirmation is refused."""
    if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_SESSION_ID"):
        return f"this is a Claude Code session; run it yourself in {HUMAN_SHELL}"
    try:
        if not (os.isatty(0) and os.isatty(1)):
            return f"it needs an interactive terminal; run it in {HUMAN_SHELL}"
    except OSError:
        return f"it needs an interactive terminal; run it in {HUMAN_SHELL}"
    return None


def confirm(store: Store, draft: dict, body: dict, edited: bool) -> dict:
    final = normalize(body)
    final.update({"draft_id": draft["id"], "edited": edited, "drafted_via": draft["context"]})
    entry = store.append(
        "decision",
        final,
        project=draft.get("project"),
        session=draft.get("session"),
        context="tty",
        supersedes=draft["id"],
    )
    _recount(store)
    return entry


def reject(store: Store, draft: dict) -> dict:
    entry = store.append(
        "annotation",
        {"kind": "draft_rejected", "draft_id": draft["id"]},
        project=draft.get("project"),
        session=draft.get("session"),
        context="tty",
        supersedes=draft["id"],
    )
    _recount(store)
    return entry


# ---- text form used for display and for editing ------------------------------


def to_text(body: dict) -> str:
    lines = [
        f"type: {body['type']}",
        f"title: {body['title']}",
        f"proposed_by: {body['proposed_by']}",
        f"decided_by: {body['decided_by']}",
        f"rationale: {body['rationale']}",
        "alternatives:",
        *[f"- {a}" for a in body["alternatives"]],
        f"tags: {', '.join(body['tags'])}",
        f"public: {'yes' if body['public'] else 'no'}",
    ]
    return "\n".join(lines) + "\n"


def from_text(text: str, base: dict) -> dict:
    """Parse the edit form. Unknown lines continue the previous field."""
    simple = ("type", "title", "proposed_by", "decided_by", "rationale", "tags", "public")
    values: dict[str, list[str]] = {}
    current = None
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        key, sep, rest = line.partition(":")
        if sep and key.strip() in (*simple, "alternatives") and not line.startswith((" ", "-")):
            current = key.strip()
            values[current] = [rest.strip()] if rest.strip() else []
        elif current:
            values[current].append(line.strip())
    out = dict(base)
    for key in ("type", "title", "proposed_by", "decided_by"):
        if key in values:
            out[key] = " ".join(values[key]).strip()
    if "rationale" in values:
        out["rationale"] = "\n".join(values["rationale"]).strip()
    if "alternatives" in values:
        out["alternatives"] = [v[1:].strip() if v.startswith("-") else v
                               for v in values["alternatives"] if v.strip("- ")]  # fmt: skip
    if "tags" in values:
        out["tags"] = [t.strip() for t in " ".join(values["tags"]).split(",") if t.strip()]
    if "public" in values:
        out["public"] = " ".join(values["public"]).strip().lower() in ("yes", "y", "true", "1")
    return out


def edit_in_editor(body: dict) -> dict:
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "nano"
    header = (
        "# Edit, save and close. Lines starting with # are ignored.\n"
        f"# type: {' | '.join(TYPES)}; proposed_by: {' | '.join(WHO)}; "
        f"decided_by: {' | '.join(DECIDERS)}\n"
    )
    with tempfile.NamedTemporaryFile("w+", suffix=".prov.txt", delete=False) as f:
        f.write(header + to_text(body))
        path = f.name
    try:
        subprocess.run([*editor.split(), path], check=False)
        with open(path, encoding="utf-8") as f:
            return from_text(f.read(), body)
    finally:
        os.unlink(path)


def read_key() -> str:
    import termios
    import tty

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        # TCSANOW keeps keys typed ahead (the default would discard them)
        tty.setcbreak(fd, termios.TCSANOW)
        return os.read(fd, 1).decode(errors="replace")
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, old)


def render(draft: dict, body: dict, index: int, total: int) -> str:
    where = f"session {draft['session'][:8]}" if draft.get("session") else "no session"
    lines = [
        "",
        f"[{index}/{total}] {body['type'].upper()}  ·  {draft['ts'][:10]}  ·  "
        f"{draft.get('project') or 'no project'}  ·  {where}  ·  drafted via {draft['context']}",
        f"  {body['title']}",
        f"  proposed by: {body['proposed_by']:<8} decided by: {body['decided_by']}",
    ]
    if body["rationale"]:
        lines.append(f"  why: {body['rationale']}")
    for alt in body["alternatives"]:
        lines.append(f"  rejected: {alt}")
    if body["tags"]:
        lines.append(f"  tags: {', '.join(body['tags'])}")
    lines.append(f"  may appear in public reports: {'yes' if body['public'] else 'no'}")
    lines.append(
        "  [y] confirm  [n] reject  [e] edit  [p] proposer  [d] decider  [u] public  "
        "[s] skip  [q] quit"
    )
    return "\n".join(lines)


def _cycle(options: tuple[str, ...], value: str) -> str:
    return options[(options.index(value) + 1) % len(options)]


def confirm_loop(store: Store, key=read_key, out=print, edit=edit_in_editor) -> dict:
    """Walk through pending drafts. Returns counts of what happened."""
    drafts = pending(store)
    stats = {"confirmed": 0, "rejected": 0, "skipped": 0}
    for i, draft in enumerate(drafts, 1):
        body = {k: draft["body"][k] for k in FIELDS}
        edited = False
        while True:
            out(render(draft, body, i, len(drafts)))
            k = key().lower()
            if k == "y":
                try:
                    confirm(store, draft, body, edited)
                except ValueError as exc:
                    out(f"  cannot confirm: {exc}")
                    continue
                stats["confirmed"] += 1
                out(f"  confirmed {short(draft['id'])}")
                break
            if k == "n":
                reject(store, draft)
                stats["rejected"] += 1
                out("  rejected")
                break
            if k == "s":
                stats["skipped"] += 1
                break
            if k in ("q", "\x03", "\x04", ""):
                stats["skipped"] += len(drafts) - i + 1
                return stats
            if k == "p":
                body["proposed_by"] = _cycle(WHO, body["proposed_by"])
                edited = True
            elif k == "d":
                body["decided_by"] = _cycle(DECIDERS, body["decided_by"])
                edited = True
            elif k == "u":
                body["public"] = not body["public"]
                edited = True
            elif k == "e":
                try:
                    body = normalize(edit(body))
                    edited = True
                except ValueError as exc:
                    out(f"  edit ignored: {exc}")
    return stats


# ---- manual evidence ---------------------------------------------------------


def add_evidence(
    store: Store,
    *,
    kind: str,
    summary: str,
    link: str | None = None,
    path: str | None = None,
    when: str | None = None,
    me: str = "",
    claude: str = "",
    tags: list[str] | None = None,
    attach: bool = False,
    project: str | None = None,
    session: str | None = None,
) -> dict:
    if kind not in EVIDENCE_KINDS:
        raise ValueError(f"kind must be one of {', '.join(EVIDENCE_KINDS)}")
    if not summary.strip():
        raise ValueError("a short summary is required")
    if when:
        date.fromisoformat(when)
    body: dict = {
        "kind": kind,
        "summary": summary.strip(),
        "date": when or date.today().isoformat(),
        "link": link,
        "path": None,
        "sha256": None,
        "attached_obj": None,
        "me": me.strip(),
        "claude": claude.strip(),
        "tags": tags or [],
        "source": "manual",  # a later claude.ai export importer would use "claude-ai-export"
        "import_ref": None,
    }
    if path:
        real = os.path.realpath(path)
        with open(real, "rb") as f:
            data = f.read()
        body["path"] = real
        body["sha256"] = hashlib.sha256(data).hexdigest()
        if attach:
            body["attached_obj"] = store.put_object(data)
    return store.append("evidence", body, project=project, session=session)
