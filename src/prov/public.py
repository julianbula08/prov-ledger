"""The only door from the raw log to anything public (R8).

Two layers:

1. **Allowlist projection.** Public reports are rendered from `PublicRecord`
   objects only. A record is built field by field through a validator that
   accepts a narrow shape (a hash, a date, a number, one of a fixed set of
   words, a repository-relative path, a tag). Free text enters in exactly one
   place: decisions the user explicitly marked public, and then only scrubbed.
   A field that is not listed here cannot reach a public report.
2. **Scrubber and final check.** The finished text is scrubbed for paths, local
   names, e-mail addresses, private links, ids and secrets, and then checked
   again; if anything still matches, `Leak` is raised and nothing is written.

What is published on purpose, and therefore the user's responsibility: run tags,
seed names and values given on the command line, names of output files given
with `--out`, repository-relative paths and Python names of the published
revision, model names, and the text of decisions marked public.
"""

from __future__ import annotations

import os
import re
from collections import Counter
from dataclasses import dataclass, field

from .attribution import LABELS

PUBLIC_MARK = "<!-- prov:public -->"
PUBLIC_END = "<!-- prov:public-end -->"


class Leak(Exception):
    """Raised instead of producing a public text that might contain raw material."""


# ---- scrubber ----------------------------------------------------------------
#
# Over-scrubbing is fine (a harmless word becomes a placeholder); under-scrubbing
# is not. The scrubber is the second layer only: free text reaches it solely from
# decisions the user marked public, and from the paper appendix.

_END = r"[^\s\"'`)>\]|,;]*"  # rest of a path-like token

_PATTERNS: list[tuple[str, re.Pattern, str]] = [
    (
        "private key",
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
        "[secret]",
    ),
    ("ssh key", re.compile(r"\bssh-(?:rsa|ed25519|dss|ecdsa)\s+AAAA[A-Za-z0-9+/=]+"), "[secret]"),
    ("url password", re.compile(r"://[^/\s:@]+:[^/\s@]+@"), "://[secret]@"),
    ("api key", re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{16,}"), "[secret]"),
    (
        "service token",
        re.compile(
            r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|hf_[A-Za-z0-9]{20,}"
            r"|AIza[\w-]{30,}|glpat-[\w-]{16,}|npm_[A-Za-z0-9]{30,}|xox[baprs]-[A-Za-z0-9-]{10,}"
            r"|AKIA[0-9A-Z]{16})"
        ),
        "[secret]",
    ),
    (
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
        "[secret]",
    ),
    (
        "bearer",
        re.compile(r"(?i)\b(bearer|basic)[ \t]+(?!\[secret\])[A-Za-z0-9._~+/=-]{8,}"),
        r"\1 [secret]",
    ),
    (
        "credential",
        re.compile(
            r"(?i)((?:[\w.-]*(?:key|token|secret|password|passwd|pwd|credential|authorization)"
            r"[\w.-]*|\bpw)[ \t]*[:=][ \t]*[\"']?)(?!\[secret\])[^\s,;\"']+"
        ),
        r"\1[secret]",
    ),
    (
        "spoken credential",
        re.compile(
            r"(?i)\b((?:password|passphrase|token|secret|api key|pin)[ \t]+(?:is|was|are)[ \t]+)"
            r"(?!\[secret\])\S+"
        ),
        r"\1[secret]",
    ),
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*"), "[email]"),
    (
        "private link",
        re.compile(
            r"(?:https?://(?:claude\.ai|chatgpt\.com|chat\.openai\.com|gemini\.google\.com"
            r"|docs\.google\.com|drive\.google\.com|(?:www\.)?notion\.so|[\w-]+\.notion\.site)"
            r"|obsidian://)[^\s)>\]]*"
        ),
        "[private link]",
    ),
    ("file url", re.compile(r"file://\S+"), "[path]"),
    ("unc path", re.compile(r"\\\\[^\s\"'`]+"), "[path]"),
    ("windows path", re.compile(r"(?<![A-Za-z])[A-Za-z]:[\\/]" + _END), "[path]"),
    ("home-like path", re.compile(r"/(?:home|Users|mnt|root)/" + _END), "[path]"),
    (
        "system path",
        re.compile(
            r"(?<![\w.:/-])/(?:tmp|var|etc|opt|srv|usr|data|scratch|workspace|Volumes|media|run)"
            r"\b" + _END
        ),
        "[path]",
    ),
    ("absolute path", re.compile(r"(?<![\w.:/~$\]-])/(?:[\w.@+~-]+/)+[\w.@+~-]*"), "[path]"),
    ("home path", re.compile(r"(?:(?<![\w/])~|\$\{?HOME\}?|%USERPROFILE%)[\\/]" + _END), "[path]"),
    ("parent path", re.compile(r"(?:\.\./)+" + _END), "[path]"),
    (
        "session id",
        re.compile(r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"),
        "[id]",
    ),
    ("api id", re.compile(r"\b(?:toolu|msg|req|srvtoolu)_[A-Za-z0-9]{6,}"), "[id]"),
    ("ip address", re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), "[ip]"),
]

_TOKEN = re.compile(r"(?<![A-Za-z0-9+_-])[A-Za-z0-9+_-]{32,}={0,2}")
_HEX = re.compile(r"^[0-9a-fA-F]+$")


def _is_random(token: str) -> bool:
    """A long token mixing cases and digits that is not a plain hash."""
    return (
        not _HEX.match(token)
        and any(c.isdigit() for c in token)
        and any(c.islower() for c in token)
        and any(c.isupper() for c in token)
    )


def _scrub_tokens(text: str) -> str:
    return _TOKEN.sub(lambda m: "[secret]" if _is_random(m.group(0)) else m.group(0), text)


_names_cache: list[tuple[re.Pattern, str]] | None = None


def _local_names() -> list[tuple[re.Pattern, str]]:
    """Home directory, login name, host name and git identity of this machine."""
    global _names_cache
    if _names_cache is not None:
        return _names_cache
    import getpass
    import socket
    import subprocess

    found: list[tuple[re.Pattern, str]] = []
    home = os.path.expanduser("~")
    if home and home not in ("/", "~"):
        found.append((re.compile(re.escape(home)), "[path]"))
    words = set()
    try:
        words.add(getpass.getuser())
    except (OSError, KeyError):
        pass
    try:
        words.add(socket.gethostname())
    except OSError:
        pass
    for key in ("user.name", "user.email"):
        try:
            cmd = ["git", "config", "--global", "--get", key]
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            out = ""
        if out:
            words.add(out)
            words.update(part for part in re.split(r"[\s@]+", out) if len(part) >= 4)
    for word in sorted(words, key=len, reverse=True):
        if len(word) >= 3 and word not in ("root", "user", "localhost"):
            found.append((re.compile(r"(?i)(?<![A-Za-z0-9])" + re.escape(word)
                                     + r"(?![A-Za-z0-9])"), "[name]"))  # fmt: skip
    _names_cache = found
    return found


_LINK = next(pattern for label, pattern, _ in _PATTERNS if label == "private link")


def _scrub_once(text: str) -> str:
    for _ in range(3):
        before = text
        for pattern, repl in _local_names():
            text = pattern.sub(repl, text)
        for _label, pattern, repl in _PATTERNS:
            text = pattern.sub(repl, text)
        text = _scrub_tokens(text)
        if text == before:
            break
    return text


def scrub(text: str, keep_links: bool = False) -> str:
    """Remove local paths, names, e-mail addresses, secrets and ids. `keep_links` keeps
    chat links intact (used for the paper appendix, never for public reports)."""
    if not keep_links:
        return _scrub_once(text)
    out, pos = [], 0
    for m in _LINK.finditer(text):
        out += [_scrub_once(text[pos : m.start()]), m.group(0)]
        pos = m.end()
    out.append(_scrub_once(text[pos:]))
    return "".join(out)


def findings(text: str, keep_links: bool = False) -> list[str]:
    """Names of the patterns that still match `text` (empty list means clean)."""
    if keep_links:
        text = _LINK.sub(" ", text)
    found = [label for label, pattern, _ in _PATTERNS if pattern.search(text)]
    found += ["local name" for pattern, _ in _local_names() if pattern.search(text)]
    if any(_is_random(m.group(0)) for m in _TOKEN.finditer(text)):
        found.append("random-looking token")
    return found


def finalize(text: str, keep_links: bool = False) -> str:
    """Scrub a finished text and refuse to return it if anything is left."""
    clean = scrub(text, keep_links)
    left = findings(clean, keep_links)
    if left:
        raise Leak(f"text still contains: {', '.join(sorted(set(left)))}")
    return clean


# ---- validators: the allowlist of shapes -------------------------------------

_SHA = re.compile(r"^[0-9a-f]{7,64}$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TAG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,39}$")
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,59}$")
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,199}$")


def v_sha(v) -> str:
    if not (isinstance(v, str) and _SHA.match(v)):
        raise Leak("not a hash")
    return v


def v_date(v) -> str:
    v = str(v)[:10]
    if not _DATE.match(v):
        raise Leak("not a date")
    return v


def v_int(v) -> int:
    if isinstance(v, bool) or not isinstance(v, int):
        raise Leak("not an integer")
    return v


def v_number(v) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise Leak("not a number")
    return round(float(v), 3)


def v_bool(v) -> bool:
    if not isinstance(v, bool):
        raise Leak("not a boolean")
    return v


def v_enum(*allowed: str):
    def check(v) -> str:
        if v not in allowed:
            raise Leak("not an allowed word")
        return v

    return check


def v_tag(v) -> str:
    if not (isinstance(v, str) and _TAG.match(v)):
        raise Leak("not a tag")
    return v


_SEED = re.compile(r"^[A-Za-z0-9_.:-]{1,40}=[A-Za-z0-9_.+-]{1,40}$")


def v_seed(v) -> str:
    if not (isinstance(v, str) and _SEED.match(v)):
        raise Leak("not a seed")
    return v


def v_model(v) -> str:
    if not (isinstance(v, str) and _MODEL.match(v)):
        raise Leak("not a model name")
    return v


def v_name(v) -> str:
    if not (isinstance(v, str) and _NAME.match(v)):
        raise Leak("not an identifier")
    return v


def v_relpath(v) -> str:
    """A path inside a repository. Absolute, home-relative and parent paths are refused."""
    if not isinstance(v, str) or not v or len(v) > 300:
        raise Leak("not a path")
    if v.startswith(("/", "~", "\\")) or re.match(r"^[A-Za-z]:", v) or "\n" in v or "\\" in v:
        raise Leak("not a repository-relative path")
    if any(part == ".." for part in v.split("/")):
        raise Leak("path leaves the repository")
    if findings(v):
        raise Leak("path looks private")
    return v


def v_counts(v) -> dict[str, int]:
    return {v_enum(*LABELS)(k): v_int(n) for k, n in dict(v).items()}


def v_public_text(v) -> str:
    """Free text the user marked public. Scrubbed; refused if anything suspicious is left."""
    return finalize(str(v))


@dataclass(frozen=True)
class PublicRecord:
    kind: str
    data: dict = field(default_factory=dict)

    def __getitem__(self, key: str):
        return self.data[key]

    def get(self, key: str, default=None):
        return self.data.get(key, default)


def record(kind: str, /, **fields) -> PublicRecord:
    """Each field is given as (validator, value). Nothing unvalidated gets in."""
    data = {}
    for name, (validator, value) in fields.items():
        if value is None:
            data[name] = None
        elif isinstance(value, (list, tuple)) and validator is not v_counts:
            data[name] = [validator(x) for x in value]
        else:
            data[name] = validator(value)
    return PublicRecord(kind, data)


def _try(fn, *args):
    """Drop a single record that does not fit the allowlist instead of leaking it."""
    try:
        return fn(*args)
    except Leak:
        return None


# ---- projections -------------------------------------------------------------


def project_summary(entries: list[dict]) -> PublicRecord:
    counts = Counter(e["type"] for e in entries)
    models = sorted(
        {
            m
            for e in entries
            if e["type"] == "session_start"
            for m in [e["body"].get("model")]
            if isinstance(m, str) and _MODEL.match(m)
        }
    )
    dates = sorted(e["ts"][:10] for e in entries if e["type"] == "session_start")
    evidence = Counter(e["body"].get("kind") for e in entries if e["type"] == "evidence")
    return record(
        "summary",
        sessions=(v_int, len({e["session"] for e in entries if e["type"] == "session_start"})),
        prompts=(v_int, counts["prompt"]),
        tool_calls=(v_int, counts["tool_use"]),
        commits=(v_int, counts["commit"]),
        runs=(v_int, counts["run"]),
        decisions=(v_int, counts["decision"]),
        first_day=(v_date, dates[0] if dates else None),
        last_day=(v_date, dates[-1] if dates else None),
        models=(v_model, models),
        evidence_chats=(v_int, evidence.get("chat", 0)),
        evidence_notes=(v_int, evidence.get("note", 0)),
        evidence_derivations=(v_int, evidence.get("derivation", 0)),
    )


def project_file(item: dict, withhold: bool = False) -> PublicRecord:
    """`withhold`: publish the figures but not the path (it looks private)."""
    return record(
        "file",
        path=(v_relpath, None if withhold else item["path"]),
        verdict=(v_enum(*LABELS, "empty"), item["verdict"]),
        counts=(v_counts, item["counts"]),
    )


def project_function(path: str, fn: dict, withhold: bool = False) -> PublicRecord:
    return record(
        "function",
        path=(v_relpath, None if withhold else path),
        name=(v_name, None if withhold else fn["name"]),
        kind=(v_enum("function", "class"), fn["kind"]),
        verdict=(v_enum(*LABELS, "empty"), fn["verdict"]),
        counts=(v_counts, fn["counts"]),
    )


def project_commit(entry: dict) -> PublicRecord:
    b = entry["body"]
    return record(
        "commit",
        sha=(v_sha, b["sha"]),
        date=(v_date, b.get("author_date") or entry["ts"]),
        counts=(v_counts, b.get("lines", {})),
    )


def project_run(entry: dict) -> PublicRecord:
    b = entry["body"]
    # Seeds taken from environment variables are not published (any variable with SEED in
    # its name is recorded). Only output files named with --out are published.
    seeds = [
        f"{k}={v}" for k, v in sorted((b.get("seeds") or {}).items()) if not k.startswith("env:")
    ]
    outputs = [
        o
        for o in b.get("outputs", [])
        if o.get("declared") is True and _try(v_relpath, o.get("path")) and o.get("sha256")
    ]
    return record(
        "run",
        id=(v_sha, entry["id"][-8:]),
        date=(v_date, entry["ts"]),
        commit=(v_sha, b.get("commit")),
        dirty=(v_bool, bool(b.get("dirty"))),
        exit_code=(v_int, b.get("exit_code")),
        seconds=(v_number, b.get("duration_s")),
        tags=(v_tag, [t for t in b.get("tags", []) if _try(v_tag, t)]),
        seeds=(v_seed, [s for s in seeds if _try(v_seed, s)]),
        output_paths=(v_relpath, [o["path"] for o in outputs]),
        output_hashes=(v_sha, [o["sha256"] for o in outputs]),
    )


def project_decision(entry: dict) -> PublicRecord | None:
    b = entry["body"]
    if b.get("public") is not True or entry["type"] != "decision":
        return None
    return record(
        "decision",
        date=(v_date, entry["ts"]),
        type=(v_enum("idea", "decision", "rejection", "change"), b["type"]),
        proposed_by=(v_enum("me", "claude", "both"), b["proposed_by"]),
        decided_by=(v_enum("me", "claude", "both", "open"), b["decided_by"]),
        title=(v_public_text, b["title"]),
        rationale=(v_public_text, b.get("rationale", "")),
        alternatives=(v_public_text, b.get("alternatives", [])),
        tags=(v_tag, [t for t in b.get("tags", []) if _try(v_tag, t)]),
    )


@dataclass
class PublicView:
    """Everything a public report may use. Built only from PublicRecords."""

    summary: PublicRecord
    files: list[PublicRecord]
    functions: list[PublicRecord]
    commits: list[PublicRecord]
    runs: list[PublicRecord]
    decisions: list[PublicRecord]
    dropped: int = 0  # records refused by the allowlist
    withheld: int = 0  # files and functions counted without their path or name


def build_view(entries: list[dict], files: list[dict], commit_shas: set[str] | None) -> PublicView:
    """`entries`: effective entries of the chosen projects. `files`: tree_report output
    for the published revision. `commit_shas`: commits reachable from it (None = all)."""
    dropped = 0

    def keep(items):
        nonlocal dropped
        out = []
        for fn, *args in items:
            rec = _try(fn, *args)
            if rec is None:
                dropped += 1
            else:
                out.append(rec)
        return out

    # A file or function whose path or name looks private still counts: leaving it out
    # would publish shares that do not describe the published code.
    withheld = 0

    def counted(fn, *args):
        nonlocal withheld
        rec = _try(fn, *args)
        if rec is None:
            withheld += 1
            rec = fn(*args, withhold=True)
        return rec

    pub_files = [counted(project_file, f) for f in files]
    pub_functions = [
        counted(project_function, f["path"], fn) for f in files for fn in f.get("functions", [])
    ]
    commits = [
        e
        for e in entries
        if e["type"] == "commit" and (commit_shas is None or e["body"].get("sha") in commit_shas)
    ]
    runs = [
        e
        for e in entries
        if e["type"] == "run" and (commit_shas is None or e["body"].get("commit") in commit_shas)
    ]
    decisions = [e for e in entries if e["type"] == "decision" and e["body"].get("public") is True]
    pub_decisions = keep((project_decision, e) for e in decisions)
    return PublicView(
        summary=project_summary(entries),
        files=pub_files,
        functions=pub_functions,
        commits=keep((project_commit, e) for e in commits),
        runs=keep((project_run, e) for e in runs),
        decisions=pub_decisions,
        dropped=dropped,
        withheld=withheld,
    )
