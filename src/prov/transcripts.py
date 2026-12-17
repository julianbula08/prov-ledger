"""Incremental copies of Claude Code transcripts into the raw log.

Claude Code deletes its local transcripts after `cleanupPeriodDays`. Each sync
copies only the bytes added since the last sync into a new chunk file and logs
the chunk's hash. Chunks are never rewritten. If the source no longer starts
with what was already copied (the file was replaced), a new generation starts.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

from . import registry
from .store import Store

CHUNK_LIMIT = 40 * 1024 * 1024  # stay well under GitHub's 100 MB file limit
TAIL = 4096
_CHUNK_RE = re.compile(r"^(?P<key>.+)\.g(?P<gen>\d+)\.(?P<seq>\d+)\.jsonl$")


def claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"))


def _existing(dest: Path, key: str) -> tuple[int, list[Path]]:
    """Latest generation for `key` and its chunk files in order."""
    gens: dict[int, list[tuple[int, Path]]] = {}
    if dest.is_dir():
        for p in dest.iterdir():
            m = _CHUNK_RE.match(p.name)
            if m and m["key"] == key:
                gens.setdefault(int(m["gen"]), []).append((int(m["seq"]), p))
    if not gens:
        return 1, []
    gen = max(gens)
    return gen, [p for _, p in sorted(gens[gen])]


def _tail(path: Path, end: int) -> bytes:
    with open(path, "rb") as f:
        f.seek(max(0, end - TAIL))
        return f.read(min(TAIL, end))


def sync_file(store: Store, project: str, session: str, source: Path, key: str) -> list[dict]:
    """Copy new complete lines of `source`; return the chunk entries written."""
    safe_key = re.sub(r"[^A-Za-z0-9._-]", "_", key)
    dest = store.transcripts_dir / project / session
    written = []
    with store.lock(f"tx-{session}", timeout=5.0):
        size = source.stat().st_size
        gen, chunks = _existing(dest, safe_key)
        offset = sum(p.stat().st_size for p in chunks)
        if chunks:
            copied_tail = _tail(chunks[-1], chunks[-1].stat().st_size)
            if size < offset or _tail(source, offset)[-len(copied_tail) :] != copied_tail:
                gen, chunks, offset = gen + 1, [], 0
        if size <= offset:
            return []
        dest.mkdir(parents=True, exist_ok=True)
        seq = len(chunks) + 1
        with open(source, "rb") as f:
            f.seek(offset)
            while True:
                data = f.read(CHUNK_LIMIT)
                if not data:
                    break
                cut = data.rfind(b"\n") + 1  # only complete lines
                if cut == 0:
                    break
                data = data[:cut]
                name = f"{safe_key}.g{gen}.{seq:04d}.jsonl"
                tmp = dest / (name + ".tmp")
                tmp.write_bytes(data)
                os.replace(tmp, dest / name)
                written.append(
                    store.append(
                        "transcript_chunk",
                        {
                            "file": f"{project}/{session}/{name}",
                            "key": safe_key,
                            "generation": gen,
                            "seq": seq,
                            "offset": offset,
                            "length": len(data),
                            "sha256": hashlib.sha256(data).hexdigest(),
                            "source_path": str(source),
                        },
                        project=project,
                        session=session,
                        context="hook",
                    )
                )
                offset += len(data)
                seq += 1
                f.seek(offset)
    return written


def sync_session(store: Store, project: str, session: str, transcript: Path) -> int:
    """Sync a session transcript and its subagent transcripts. Returns chunks written."""
    n = 0
    if transcript.is_file():
        n += len(sync_file(store, project, session, transcript, "main"))
    sub = transcript.parent / session / "subagents"
    if sub.is_dir():
        for p in sorted(sub.glob("*.jsonl")):
            n += len(sync_file(store, project, session, p, f"agent-{p.stem}"))
    return n


def read_transcript(store: Store, project: str, session: str, key: str = "main") -> list[dict]:
    """Records of the latest generation of a stored transcript.

    Only chunks named by `transcript_chunk` entries are read, and only if their hash
    still matches, so a file dropped into the directory is never taken for a transcript.
    """
    logged = [
        e["body"]
        for e in store.entries()
        if e["type"] == "transcript_chunk"
        and e.get("session") == session
        and e.get("project") == project
        and e["body"].get("key") == key
    ]
    if not logged:
        return []
    gen = max(b["generation"] for b in logged)
    records = []
    for body in sorted((b for b in logged if b["generation"] == gen), key=lambda b: b["seq"]):
        try:
            data = (store.transcripts_dir / body["file"]).read_bytes()
        except OSError:
            continue
        if hashlib.sha256(data).hexdigest() != body["sha256"]:
            continue
        for line in data.decode("utf-8", "replace").splitlines():
            try:
                records.append(json.loads(line))
            except ValueError:
                continue
    return records


def transcript_cwd(path: Path, max_lines: int = 200) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i >= max_lines:
                    break
                try:
                    cwd = json.loads(line).get("cwd")
                except (ValueError, AttributeError):
                    continue
                if cwd:
                    return cwd
    except OSError:
        pass
    return None


def sweep(store: Store, backfill: bool = True) -> dict[str, int]:
    """Sync every local transcript that belongs to a registered project."""
    stats = {"sessions": 0, "chunks": 0, "backfilled": 0}
    base = claude_dir() / "projects"
    if not base.is_dir():
        return stats
    known = {e["session"] for e in store.entries() if e["type"] == "session_start"}
    for path in sorted(base.glob("*/*.jsonl")):
        cwd = transcript_cwd(path)
        found = registry.find(store, cwd) if cwd else None
        if not found:
            continue
        project, session = found[0], path.stem
        stats["sessions"] += 1
        stats["chunks"] += sync_session(store, project, session, path)
        if backfill and session not in known:
            stats["backfilled"] += backfill_session(store, project, session)
    return stats


def _text_of(content: object) -> str | None:
    """Text a person typed, or None for tool results and other machine records."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        texts = [b.get("text", "") for b in content if isinstance(b, dict) and "text" in b]
        return "\n".join(texts) if texts else None
    return None


def backfill_session(store: Store, project: str, session: str) -> int:
    """Create entries from a stored transcript for a session the hooks did not see."""
    records = read_transcript(store, project, session)
    if not records:
        return 0
    n = 0
    first = next((r for r in records if r.get("cwd")), {})
    model = next((r["message"].get("model") for r in records if r.get("type") == "assistant"), None)
    common = {"project": project, "session": session, "context": "backfill"}
    store.append(
        "session_start",
        {
            "source": "backfill",
            "model": model,
            "cwd": first.get("cwd"),
            "original_ts": first.get("timestamp"),
        },
        **common,
    )
    n += 1
    for r in records:
        if r.get("isSidechain"):
            continue
        msg = r.get("message") or {}
        if r.get("type") == "user":
            text = _text_of(msg.get("content"))
            if text:
                store.append(
                    "prompt",
                    {
                        "text": text[:2000],
                        "chars": len(text),
                        "payload": store.put_json({"prompt": text}),
                        "original_ts": r.get("timestamp"),
                    },
                    **common,
                )
                n += 1
        elif r.get("type") == "assistant" and isinstance(msg.get("content"), list):
            for block in msg["content"]:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    inp = block.get("input") or {}
                    store.append(
                        "tool_use",
                        {
                            "tool_name": block.get("name"),
                            "tool_use_id": block.get("id"),
                            "file_path": inp.get("file_path"),
                            "payload": store.put_json({"tool_input": inp}),
                            "original_ts": r.get("timestamp"),
                        },
                        **common,
                    )
                    n += 1
    return n


def main(argv: list[str] | None = None) -> int:
    """Entry point of the detached child started by the hook."""
    argv = sys.argv[1:] if argv is None else argv
    store = Store()
    try:
        project, session, transcript = argv[0], argv[1], Path(argv[2])
        time.sleep(float(argv[3]) if len(argv) > 3 else 0)
        sync_session(store, project, session, transcript)
    except Exception as exc:  # noqa: BLE001 - never surface to Claude Code
        store.log_error("transcript-sync", repr(exc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
