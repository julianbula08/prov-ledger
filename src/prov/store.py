"""Append-only, hash-chained entry store.

Layout under the data directory (``PROV_HOME`` or ``~/.local/share/prov``)::

    log/YYYY-MM.jsonl   one JSON entry per line, chained by hash
    HEAD                "<hash>\t<log file name>\t<size after write>"
    objects/ab/cdef...  zlib-compressed blobs addressed by sha256
    transcripts/        incremental transcript copies
    config/             files the user edits (projects, hours, slices)
    spool/              entries written while the lock was unavailable
    state/              rebuildable caches (not evidence, not backed up)

Nothing in this module edits or removes a log line. Corrections are new
entries whose ``supersedes`` field names the entry they replace. A void is an
``annotation`` of kind ``voided`` that supersedes an entry without replacing it.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import time
import zlib
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

SCHEMA_VERSION = 1
GENESIS = "0" * 64

# Every entry type the ledger knows. `loop_iteration` and `review` exist so
# later tools can log into the ledger (R11); prov itself only stores them.
ENTRY_TYPES = frozenset(
    {
        "project",
        "session_start",
        "prompt",
        "tool_use",
        "tool_result",
        "transition",
        "transcript_chunk",
        "stop",
        "session_end",
        "commit",
        "vcs_event",
        "decision_draft",
        "decision",
        "evidence",
        "run",
        "hours",
        "backup",
        "annotation",
        "loop_iteration",
        "review",
    }
)

CONTEXTS = frozenset({"hook", "tty", "cli", "claude-session", "git-hook", "backfill"})


class LockTimeout(Exception):
    pass


def home() -> Path:
    env = os.environ.get("PROV_HOME")
    if env:
        return Path(env)
    xdg = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return Path(xdg) / "prov"


def fallback_errors_path() -> Path:
    """Where hook errors go when the data directory itself cannot be written."""
    state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return Path(state) / "prov" / "hook-errors.log"


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def canonical(obj: object) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def entry_hash(entry: dict) -> str:
    return hashlib.sha256(canonical({k: v for k, v in entry.items() if k != "hash"})).hexdigest()


# Where the user runs human-only commands.
HUMAN_SHELL = "a Linux or WSL terminal, outside Claude Code"


def new_id() -> str:
    """Time-sortable id: 11 hex digits of milliseconds plus 8 random hex digits."""
    return f"{int(time.time() * 1000):011x}{secrets.token_hex(4)}"


def short(entry_id: str) -> str:
    return entry_id[-8:]


def invocation_context() -> str:
    """How a CLI command was started: by Claude, by a person at a terminal, or otherwise."""
    if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_SESSION_ID"):
        return "claude-session"
    try:
        if os.isatty(0):
            return "tty"
    except OSError:
        pass
    return "cli"


class Store:
    def __init__(self, root: Path | str | None = None, lock_timeout: float = 2.0):
        self.root = Path(root) if root else home()
        self.lock_timeout = lock_timeout  # hooks use a short one to stay inside their budget

    # ---- paths -----------------------------------------------------------
    @property
    def log_dir(self) -> Path:
        return self.root / "log"

    @property
    def objects_dir(self) -> Path:
        return self.root / "objects"

    @property
    def config_dir(self) -> Path:
        return self.root / "config"

    @property
    def state_dir(self) -> Path:
        return self.root / "state"

    @property
    def spool_dir(self) -> Path:
        return self.root / "spool"

    @property
    def transcripts_dir(self) -> Path:
        return self.root / "transcripts"

    @property
    def errors_path(self) -> Path:
        return self.root / "hook-errors.log"

    def ensure(self) -> None:
        for d in (
            self.log_dir,
            self.objects_dir,
            self.config_dir,
            self.state_dir,
            self.spool_dir,
            self.transcripts_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)
        gi = self.root / ".gitignore"
        if not gi.exists():
            gi.write_text("state/\n*.lock\n*.tmp\n")

    # ---- locking ---------------------------------------------------------
    @contextlib.contextmanager
    def lock(self, name: str = "store", timeout: float = 2.0) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.root / f"{name}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise LockTimeout(name) from None
                    time.sleep(0.01)
            yield
        finally:
            os.close(fd)  # closing releases the flock

    # ---- objects ---------------------------------------------------------
    def put_object(self, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        path = self.objects_dir / digest[:2] / digest[2:]
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            tmp.write_bytes(zlib.compress(data, 6))
            os.replace(tmp, path)
        return digest

    def put_json(self, obj: object) -> str:
        return self.put_object(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode())

    def has_object(self, digest: str) -> bool:
        return (self.objects_dir / digest[:2] / digest[2:]).exists()

    def get_object(self, digest: str) -> bytes:
        return zlib.decompress((self.objects_dir / digest[:2] / digest[2:]).read_bytes())

    def get_json(self, digest: str) -> object:
        return json.loads(self.get_object(digest))

    # ---- chain -----------------------------------------------------------
    def _log_files(self) -> list[Path]:
        if not self.log_dir.is_dir():
            return []
        return sorted(self.log_dir.glob("*.jsonl"))

    def _last_hash_from_log(self) -> str:
        for path in reversed(self._log_files()):
            last = None
            with open(path, "rb") as f:
                for line in f:
                    if line.strip():
                        last = line
            if last is not None:
                return json.loads(last)["hash"]
        return GENESIS

    def head(self) -> str:
        """Hash of the last entry. Trusts HEAD only if it matches the log file size."""
        try:
            digest, fname, size = (self.root / "HEAD").read_text().strip().split("\t")
            if (self.log_dir / fname).stat().st_size == int(size):
                files = self._log_files()
                if files and files[-1].name == fname:
                    return digest
        except (OSError, ValueError):
            pass
        return self._last_hash_from_log()

    def _chain(self, partial: dict) -> dict:
        """Give `partial` a prev and a hash and append it. Caller holds the lock."""
        entry = dict(partial)
        entry["prev"] = self.head()
        entry["hash"] = entry_hash(entry)
        files = self._log_files()
        month = datetime.now(UTC).strftime("%Y-%m") + ".jsonl"
        fname = max(month, files[-1].name) if files else month
        path = self.log_dir / fname
        line = canonical(entry) + b"\n"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line)
            size = os.fstat(fd).st_size
        finally:
            os.close(fd)
        tmp = self.root / f"HEAD.{os.getpid()}.tmp"
        tmp.write_text(f"{entry['hash']}\t{fname}\t{size}\n")
        os.replace(tmp, self.root / "HEAD")
        return entry

    def _drain_spool(self) -> None:
        if not self.spool_dir.is_dir():
            return
        # `.chaining` marks an entry whose chaining was interrupted; it is chained again
        # only if it did not reach the log.
        leftovers = sorted(self.spool_dir.glob("*.chaining"))
        recent = self._recent_ids() if leftovers else set()
        for path in [*leftovers, *sorted(self.spool_dir.glob("*.json"))]:
            try:
                partial = json.loads(path.read_text())
            except (OSError, ValueError):
                continue  # still being written, or damaged: leave it for `prov verify`
            marker = path.with_suffix(".chaining")
            if path.suffix == ".chaining":
                if partial.get("id") in recent:
                    path.unlink()
                    continue
            else:
                os.replace(path, marker)
            self._chain(partial)
            marker.unlink()

    def _recent_ids(self) -> set[str]:
        files = self._log_files()
        if not files:
            return set()
        with open(files[-1], "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 1_000_000))
            tail = f.read().decode("utf-8", "replace")
        return set(re.findall(r'"id":"([0-9a-f]+)"', tail))

    def _partial(
        self,
        type: str,
        body: dict,
        *,
        project: str | None = None,
        session: str | None = None,
        context: str | None = None,
        supersedes: str | None = None,
        entry_id: str | None = None,
    ) -> dict:
        if type not in ENTRY_TYPES:
            raise ValueError(f"unknown entry type: {type}")
        context = context or invocation_context()
        if context not in CONTEXTS:
            raise ValueError(f"unknown context: {context}")
        return {
            "v": SCHEMA_VERSION,
            "id": entry_id or new_id(),
            "ts": now_iso(),
            "type": type,
            "project": project,
            "session": session,
            "context": context,
            "body": body,
            "supersedes": supersedes,
        }

    def append(
        self,
        type: str,
        body: dict,
        *,
        project: str | None = None,
        session: str | None = None,
        context: str | None = None,
        supersedes: str | None = None,
        entry_id: str | None = None,
        lock_timeout: float | None = None,
    ) -> dict:
        partial = self._partial(type, body, project=project, session=session, context=context,
                                supersedes=supersedes, entry_id=entry_id)  # fmt: skip
        self.ensure()
        try:
            with self.lock(timeout=self.lock_timeout if lock_timeout is None else lock_timeout):
                self._drain_spool()
                return self._chain(partial)
        except LockTimeout:
            # Never lose an entry: park it; the next writer chains it.
            tmp = self.spool_dir / f"{partial['id']}.tmp"
            tmp.write_text(json.dumps(partial, ensure_ascii=False))
            os.replace(tmp, self.spool_dir / f"{partial['id']}.json")
            return {**partial, "spooled": True}

    def append_checked(self, build: Callable[[], dict]) -> dict:
        """Append the entry whose `append` arguments `build` returns, or nothing if it raises.

        `build` runs under the lock with the spool drained, so what it checks still holds
        when the entry is chained. The entry is never parked: a busy ledger is an error.
        """
        self.ensure()
        try:
            with self.lock(timeout=self.lock_timeout):
                self._drain_spool()
                return self._chain(self._partial(**build()))
        except LockTimeout:
            raise ValueError("the ledger is busy; nothing was changed, try again") from None

    # ---- reading ---------------------------------------------------------
    def entries(self) -> Iterator[dict]:
        for path in self._log_files():
            with open(path, encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        yield json.loads(line)

    def scan(self, start: tuple[str, int] | None = None) -> Iterator[tuple[dict, tuple[str, int]]]:
        """Yield (entry, position after it). `start` resumes from an earlier position."""
        for path in self._log_files():
            if start and path.name < start[0]:
                continue
            with open(path, "rb") as f:
                if start and path.name == start[0]:
                    f.seek(start[1])
                while True:
                    line = f.readline()
                    if not line:
                        break
                    if line.strip():
                        yield json.loads(line), (path.name, f.tell())

    def effective(self, types: set[str] | None = None) -> list[dict]:
        """Entries that have not been superseded, in log order."""
        all_entries = [e for e in self.entries() if types is None or e["type"] in types]
        superseded = {e["supersedes"] for e in self.entries() if e.get("supersedes")}
        return [e for e in all_entries if e["id"] not in superseded]

    def voided(self) -> dict[str, dict]:
        """Void event by entry id, for every version of every voided entry."""
        older, voids = {}, []
        for e in self.entries():
            if e.get("supersedes"):
                older[e["id"]] = e["supersedes"]
            if e["type"] == "annotation" and e["body"].get("kind") == "voided":
                voids.append(e)
        out: dict[str, dict] = {}
        for void in voids:
            eid = older.get(void["id"])
            while eid and eid not in out:
                out[eid] = void
                eid = older.get(eid)
        return out

    def find(self, ref: str) -> dict:
        """Find an entry by full id or by a unique suffix (the short id)."""
        if not ref:
            raise KeyError("an entry id is required")
        matches = [e for e in self.entries() if e["id"] == ref or e["id"].endswith(ref)]
        if not matches:
            raise KeyError(f"no entry matches {ref!r}")
        exact = [e for e in matches if e["id"] == ref]
        if exact:
            return exact[0]
        if len(matches) > 1:
            raise KeyError(f"{ref!r} is ambiguous ({len(matches)} entries)")
        return matches[0]

    # ---- hook errors -----------------------------------------------------
    def log_error(self, where: str, message: str) -> None:
        line = f"{now_iso()}\t{where}\t{message.replace(chr(10), ' | ')}\n"
        for path in (self.errors_path, fallback_errors_path()):
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "a", encoding="utf-8") as f:
                    f.write(line)
                return
            except OSError:
                continue  # data directory unusable: try the fallback location

    # ---- small state files (caches, never evidence) ----------------------
    def read_state(self, name: str) -> dict:
        try:
            return json.loads((self.state_dir / f"{name}.json").read_text())
        except (OSError, ValueError):
            return {}

    def write_state(self, name: str, data: dict) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.state_dir / f"{name}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self.state_dir / f"{name}.json")
