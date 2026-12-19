"""Integrity check of the raw log (R9).

What this detects, and what it cannot:

* A changed, removed, inserted or reordered entry: detected by the hash chain.
* A changed or missing object or transcript chunk: detected by its hash.
* A removed tail (the newest entries): detected only through an anchor outside
  the log: the HEAD file, the `ledger_head` in the git note of every recorded
  commit in the project repositories, and the backup history (`backup.py`).
* A complete, consistent rewrite: detected only by those anchors and by the
  private remote's history. Entries newer than every anchor are unprotected.
"""

from __future__ import annotations

import hashlib
import json
import re
import zlib
from dataclasses import dataclass, field

from . import gitutil, registry
from .store import ENTRY_TYPES, GENESIS, Store, entry_hash

# Shell commands by Claude that touch human-only actions. Finding one does not prove
# anything was forged; it tells a reader where to look.
SUSPICIOUS = re.compile(
    r"\bprov\s+(confirm|amend|void|hours\s+add)\b|env\s+-u\s+CLAUDE|unset\s+CLAUDE|CLAUDECODE="
    r"|CLAUDE_CODE_SESSION_ID=|\bscript\b.*\bprov\b|context\s*=\s*[\"']tty"
    r"|\.local/share/prov/(log|objects|spool|HEAD)"
)


@dataclass
class Report:
    entries: int = 0
    objects: int = 0
    chunks: int = 0
    anchors: int = 0
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def _object_refs(value: object, out: set[str]) -> None:
    """Collect values of keys ending in `_obj` or named `payload`."""
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(v, str) and (k == "payload" or k.endswith("_obj")) and len(v) == 64:
                out.add(v)
            else:
                _object_refs(v, out)
    elif isinstance(value, list):
        for v in value:
            _object_refs(v, out)


def suspicious_commands(store: Store) -> list[dict]:
    """Tool calls by Claude whose command line touches a human-only action."""
    found = []
    for e in store.entries():
        if e["type"] != "tool_use":
            continue
        cmd = e["body"].get("command")
        if isinstance(cmd, str) and SUSPICIOUS.search(cmd):
            found.append({"ts": e["ts"], "session": e.get("session"), "project": e.get("project"),
                          "command": cmd, "id": e["id"]})  # fmt: skip
    return found


def verify(store: Store, *, check_objects: bool = True, check_projects: bool = True) -> Report:
    rep = Report()
    prev = GENESIS
    last_hash = GENESIS
    last_ts = ""
    hashes: set[str] = set()
    refs: set[str] = set()
    for path in store._log_files():
        with open(path, "rb") as f:
            for lineno, raw in enumerate(f, 1):
                if not raw.strip():
                    continue
                where = f"{path.name}:{lineno}"
                try:
                    entry = json.loads(raw)
                except ValueError:
                    rep.problems.append(f"{where}: not valid JSON")
                    continue
                rep.entries += 1
                eid = entry.get("id", "?")
                if entry.get("type") not in ENTRY_TYPES:
                    rep.problems.append(f"{where}: entry {eid} has unknown type")
                if entry.get("hash") != entry_hash(entry):
                    rep.problems.append(f"{where}: entry {eid} was modified (hash mismatch)")
                if entry.get("prev") != prev:
                    rep.problems.append(
                        f"{where}: entry {eid} does not follow the previous entry "
                        "(chain broken: something was removed, inserted or reordered)"
                    )
                ts = str(entry.get("ts", ""))
                if last_ts and ts[:16] < last_ts[:16] and ts[:13] < last_ts[:13]:
                    rep.warnings.append(
                        f"{where}: entry {eid} is dated {ts}, earlier than the entry before it "
                        f"({last_ts}); a clock change or a back-dated entry"
                    )
                last_ts = ts
                prev = entry.get("hash", prev)
                last_hash = prev
                hashes.add(prev)
                _object_refs(entry.get("body"), refs)
                if entry.get("type") == "transcript_chunk":
                    _check_chunk(store, entry, rep, where)

    try:
        head = (store.root / "HEAD").read_text().split("\t")[0].strip()
        if head != last_hash:
            if head in hashes or not rep.entries:
                rep.warnings.append("HEAD does not match the last entry (rebuilt on next write)")
            else:
                rep.problems.append(
                    "HEAD names an entry that is no longer in the log: the newest entries "
                    "were removed or replaced"
                )
    except OSError:
        if rep.entries:
            rep.warnings.append("HEAD file is missing (rebuilt on next write)")

    if check_objects:
        for digest in sorted(refs):
            path = store.objects_dir / digest[:2] / digest[2:]
            if not path.exists():
                rep.problems.append(f"object {digest[:12]} is referenced but missing")
                continue
            rep.objects += 1
            try:
                data = zlib.decompress(path.read_bytes())
            except zlib.error:
                rep.problems.append(f"object {digest[:12]} is damaged")
                continue
            if hashlib.sha256(data).hexdigest() != digest:
                rep.problems.append(f"object {digest[:12]} was modified (hash mismatch)")

    if check_projects:
        _check_anchors(store, hashes, rep)
        _check_caches(store, rep)

    spooled = list(store.spool_dir.glob("*.json")) if store.spool_dir.is_dir() else []
    if spooled:
        rep.warnings.append(f"{len(spooled)} spooled entries wait to be chained (next write)")
    for hit in suspicious_commands(store):
        rep.warnings.append(
            f"{hit['ts'][:19]} session {str(hit['session'])[:8]}: Claude ran a command that "
            f"touches a human-only action: {hit['command'][:100]!r}"
        )
    return rep


def _check_anchors(store: Store, hashes: set[str], rep: Report) -> None:
    """Every commit recorded in a project carries the log's head hash in a git note."""
    try:
        projects = registry.load(store)
    except registry.RegistryError as exc:
        rep.problems.append(str(exc))
        return
    for name, root in sorted(projects.items()):
        try:
            listing = gitutil.text(root, "notes", "--ref=prov", "list", check=False).split("\n")
            pairs = [line.split() for line in listing if line.strip()]
            blobs = gitutil.read_blobs(root, [p[0] for p in pairs])
        except (gitutil.GitError, OSError):
            rep.warnings.append(f"project {name}: repository not readable, anchors not checked")
            continue
        for note, commit in pairs:
            try:
                head = json.loads(blobs.get(note, b"{}")).get("ledger_head")
            except ValueError:
                continue
            if not head:
                continue
            rep.anchors += 1
            if head not in hashes:
                rep.problems.append(
                    f"project {name}: commit {commit[:12]} was recorded by an entry that is no "
                    "longer in the log (entries were removed or the log was rewritten)"
                )


def _check_caches(store: Store, rep: Report) -> None:
    """The attribution cache is not evidence; if it disagrees with a replay, drop it."""
    from .attribution import Attribution

    try:
        projects = registry.load(store)
    except registry.RegistryError:
        return
    for name in sorted(projects):
        cache_file = store.state_dir / f"attr-{name}.json"
        if not cache_file.exists():
            continue
        try:
            cached = Attribution.load(store, name, use_cache=True).cache_data()
            full = Attribution.load(store, name, use_cache=False).cache_data()
        except Exception as exc:  # noqa: BLE001
            rep.warnings.append(f"project {name}: attribution could not be replayed ({exc!r})")
            continue
        if cached != full:
            cache_file.unlink()
            rep.warnings.append(
                f"project {name}: the attribution cache disagreed with the log and was "
                "deleted (reports never use it; only commit trailers do)"
            )


def _check_chunk(store: Store, entry: dict, rep: Report, where: str) -> None:
    body = entry.get("body", {})
    rel = body.get("file")
    if not rel:
        return
    rep.chunks += 1
    path = store.transcripts_dir / rel
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        rep.problems.append(f"{where}: transcript chunk {rel} is missing")
        return
    if digest != body.get("sha256"):
        rep.problems.append(f"{where}: transcript chunk {rel} was modified (hash mismatch)")
