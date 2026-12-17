"""Line, function and file attribution, recomputed from `transition` entries.

Each transition says: between two snapshots these files changed, and this
actor is responsible. Replaying them in order gives every line of every file
version (git blob) one label:

    claude        written by a Claude tool call
    human         written while no Claude turn was running
    mixed         a line one of the two wrote and the other then changed
    unattributed  changed inside a Claude turn but outside a tool call
    unrecorded    arrived without a record (git operations, lost state)
    pre-ledger    existed when the project was registered

`human` is the only label that makes a claim for the user, so it needs positive
evidence. A new line is `human` only if all of this holds:

* the transition's actor is `human` (no turn, no open call, no git operation, no
  missed snapshot, tracking state intact; decided in `snapshot.observe`);
* the previous version of the file was stored, the file was visible to the previous
  snapshot, and no unrecorded commit or stash already contains the line;
* the line, ignoring whitespace, was never recorded for this path with another label;
* it is not part of a block of three or more lines recorded anywhere in the project
  with another label;
* it is not in a hunk that replaces lines of Claude's (then it is `mixed`).

Further rules:

* A whitespace-only change keeps the old label (formatters do not steal lines).
* A human edit of an unattributed/unrecorded/pre-ledger line keeps that label.
* Blocks of three or more lines moved within one transition keep their labels.
* Labels belong to the blob, so amends, rebases and cherry-picks do not matter.
* Lines brought by git keep a remembered non-human label; a remembered `human` label
  only returns for a block of three or more remembered lines.
"""

from __future__ import annotations

import ast
import difflib
from collections import Counter

from . import gitutil
from .store import Store

LABELS = ("claude", "human", "mixed", "unattributed", "unrecorded", "pre-ledger")
_IDX = {name: i for i, name in enumerate(LABELS)}
SIMILAR = 0.6
MOVE_MIN = 3
PAIR_LIMIT = 2500
CACHE_VERSION = 3
# When the same line text is known with several labels, the one least favourable to a
# human claim wins.
_STRENGTH = ("claude", "mixed", "unattributed", "unrecorded", "pre-ledger", "human")
_RANK = {name: i for i, name in enumerate(_STRENGTH)}


def split_lines(data: bytes) -> list[str]:
    return data.decode("utf-8", "replace").splitlines()


def _rle(labels: list[str]) -> list[list[int]]:
    out: list[list[int]] = []
    for lab in labels:
        i = _IDX[lab]
        if out and out[-1][0] == i:
            out[-1][1] += 1
        else:
            out.append([i, 1])
    return out


def _unrle(runs: list[list[int]]) -> list[str]:
    out: list[str] = []
    for i, n in runs:
        out.extend([LABELS[i]] * n)
    return out


def combine(old: str, actor: str) -> str:
    """Label of a line with label `old` after `actor` changed it."""
    if actor == old:
        return actor
    if actor == "unattributed":
        return "unattributed"
    if {old, actor} == {"claude", "human"} or old == "mixed":
        return "mixed"
    if actor == "claude":
        return "claude"
    return old  # a human edit never upgrades a line of unknown origin to "human"


def norm(text: str) -> str:
    """Line text without any whitespace: the key of the line memory."""
    return "".join(text.split())


def _stronger(a: str | None, b: str | None) -> str | None:
    if a is None or b is None:
        return a or b
    return a if _RANK[a] <= _RANK[b] else b


_AI = ("claude", "mixed", "unattributed")


class Attribution:
    def __init__(self, store: Store, project: str):
        self.store = store
        self.project = project
        self.labels: dict[str, list[str]] = {}  # git blob sha -> label per line
        self.blob_obj: dict[str, str] = {}  # git blob sha -> ledger object
        # path -> {normalised line -> label}: every non-blank line ever recorded for the path
        self.path_known: dict[str, dict[str, str]] = {}
        self.path_last: dict[str, str] = {}  # path -> most recent recorded blob
        self.known: dict[str, str] = {}  # the same memory for the whole project
        self.baseline: dict[str, str] = {}  # path -> blob at registration
        self._baseline_blobs: set[str] = set()
        self._pos: tuple[str, int] | None = None

    # ---- loading -------------------------------------------------------
    @classmethod
    def load(cls, store: Store, project: str, use_cache: bool = False) -> Attribution:
        """Replay the log. `use_cache` resumes from `state/attr-<project>.json`; the cache
        is not evidence, so only time-critical callers (git hooks) use it."""
        self = cls(store, project)
        cache = store.read_state(f"attr-{project}") if use_cache else {}
        if cache.get("version") == CACHE_VERSION:
            self.labels = {k: _unrle(v) for k, v in cache["labels"].items()}
            self.blob_obj = cache["blob_obj"]
            self.path_known = cache["path_known"]
            self.path_last = cache["path_last"]
            self.baseline = cache["baseline"]
            self._pos = tuple(cache["pos"]) if cache.get("pos") else None
            for known in self.path_known.values():
                for key, lab in known.items():
                    self.known[key] = _stronger(self.known.get(key), lab)
        self._baseline_blobs = set(self.baseline.values())
        changed = False
        for entry, pos in store.scan(self._pos):
            self._pos = pos
            if entry.get("project") != project:
                continue
            if entry["type"] == "project" and not self.baseline:
                self.baseline = dict(store.get_json(entry["body"]["baseline_obj"]))
                self._baseline_blobs = set(self.baseline.values())
                changed = True
            elif entry["type"] == "transition":
                self.apply(entry["body"])
                changed = True
        if changed and use_cache:
            try:
                store.write_state(f"attr-{project}", self.cache_data())
            except OSError:
                pass
        return self

    def cache_data(self) -> dict:
        return {
            "version": CACHE_VERSION,
            "labels": {k: _rle(v) for k, v in self.labels.items()},
            "blob_obj": self.blob_obj,
            "path_known": self.path_known,
            "path_last": self.path_last,
            "baseline": self.baseline,
            "pos": list(self._pos) if self._pos else None,
        }

    # ---- replay --------------------------------------------------------
    def _guess(self, sha: str, path: str, lines: list[str]) -> list[str]:
        """Labels for a version nobody observed being written: lines it shares with the
        last recorded version of the path keep their labels, the rest is treated like
        lines brought by git."""
        if sha in self._baseline_blobs:
            return ["pre-ledger"] * len(lines)
        labels: list[str | None] = [None] * len(lines)
        fresh = list(range(len(lines)))
        base = self.path_last.get(path)
        obj = self.blob_obj.get(base) if base else None
        if obj and base in self.labels:
            old_lines = split_lines(self.store.get_object(obj))
            old_labels = self.labels[base]
            if len(old_labels) == len(old_lines):
                fresh = []
                sm = difflib.SequenceMatcher(None, old_lines, lines, autojunk=False)
                for tag, i1, i2, j1, j2 in sm.get_opcodes():
                    if tag == "equal":
                        labels[j1:j2] = old_labels[i1:i2]
                    elif tag != "delete":
                        fresh.extend(range(j1, j2))
        self._label_fresh(path, "vcs", lines, labels, fresh, {}, True)
        return labels  # type: ignore[return-value]

    def _remember(self, path: str, sha: str, obj: str | None, labels: list[str],
                  lines: list[str] | None = None) -> None:  # fmt: skip
        self.labels[sha] = labels
        if obj:
            self.blob_obj[sha] = obj
            self.path_last[path] = sha
        if lines is None:
            return
        known = self.path_known.setdefault(path, {})
        for text, lab in zip(lines, labels, strict=False):
            key = norm(text)
            if not key:
                continue
            if _RANK[lab] < _RANK.get(known.get(key, ""), 99):
                known[key] = lab
            if _RANK[lab] < _RANK.get(self.known.get(key, ""), 99):
                self.known[key] = lab

    def apply(self, body: dict) -> None:
        actor = body.get("actor")
        overrides = body.get("overrides") or {}
        work = []
        pool: dict[str, list[str]] = {}  # text of removed lines -> their labels
        for change in body.get("files", []):
            new_sha, new_obj = change.get("new"), change.get("new_obj")
            old_sha, old_obj = change.get("old"), change.get("old_obj")
            old_lines: list[str] = []
            old_labels: list[str] = []
            if old_sha and old_obj:
                old_lines = split_lines(self.store.get_object(old_obj))
                old_path = change.get("old_path") or change["path"]
                old_labels = self.labels.get(old_sha) or []
                if len(old_labels) != len(old_lines):
                    old_labels = self._guess(old_sha, old_path, old_lines)
                    self._remember(old_path, old_sha, old_obj, old_labels, old_lines)
                if change.get("old_path") and change["old_path"] != change["path"]:
                    # a rename carries the path's line memory with it
                    moved = self.path_known.get(change["old_path"], {})
                    target = self.path_known.setdefault(change["path"], {})
                    for text, lab in moved.items():
                        if _RANK[lab] < _RANK.get(target.get(text, ""), 99):
                            target[text] = lab
            new_lines = split_lines(self.store.get_object(new_obj)) if new_obj else []
            ops = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes()
            for tag, i1, i2, _j1, _j2 in ops:
                if tag in ("delete", "replace"):
                    for text, lab in zip(old_lines[i1:i2], old_labels[i1:i2], strict=True):
                        if text.strip():
                            pool.setdefault(text, []).append(lab)
            # A version that already has labels keeps them: labels belong to the content,
            # and relabelling would change every file and commit that shares it.
            if new_sha and new_obj and new_sha not in self.labels:
                work.append((change, old_lines, old_labels, new_lines, ops))

        for change, old_lines, old_labels, new_lines, ops in work:
            path = change["path"]
            file_actor = overrides.get(path, actor)
            # Is there positive evidence that what is new here was typed just now?
            evidence = not (
                (change.get("old") and not change.get("old_obj"))  # old content not stored
                or change.get("hidden")  # the file existed but snapshots could not see it
                or change.get("unchecked")  # could not be compared with unrecorded commits
            )
            foreign = set(self.store.get_json(change["foreign"])) if change.get("foreign") else ()
            labels: list[str | None] = [None] * len(new_lines)
            fresh: list[int] = []  # new lines with no counterpart in the old version
            replaced: dict[int, str] = {}  # fresh line -> label of the AI line it replaces
            for tag, i1, i2, j1, j2 in ops:
                if tag == "equal":
                    labels[j1:j2] = old_labels[i1:i2]
                elif tag == "insert":
                    fresh.extend(range(j1, j2))
                elif tag == "replace":
                    pairs = _pair(old_lines[i1:i2], new_lines[j1:j2])
                    # Every new line in a hunk that replaces AI-written lines is at best
                    # mixed: a formatter may have split one of them into several.
                    orphans = None
                    for k in range(i2 - i1):
                        if old_lines[i1 + k].strip() and old_labels[i1 + k] in _AI:
                            orphans = _stronger(orphans, old_labels[i1 + k])
                    for off in range(j2 - j1):
                        j = j1 + off
                        k = pairs.get(off)
                        if k is None or file_actor in ("vcs", "baseline"):
                            fresh.append(j)
                            if orphans:
                                replaced[j] = orphans
                        elif old_lines[i1 + k].strip() == new_lines[j].strip():
                            labels[j] = old_labels[i1 + k]
                        else:
                            labels[j] = combine(old_labels[i1 + k], file_actor)
            self._label_fresh(path, file_actor, new_lines, labels, sorted(fresh), pool, evidence,
                              replaced, foreign)  # fmt: skip
            self._remember(path, change["new"], change["new_obj"], labels, new_lines)  # type: ignore[arg-type]

    def _label_fresh(self, path, actor, new_lines, labels, fresh, pool, evidence,
                     replaced=None, foreign=()) -> None:  # fmt: skip
        """Label lines that have no counterpart in the previous version.

        A line whose text (ignoring whitespace) was recorded before for this path with
        a non-human label keeps that label, whoever re-inserts it. This is what keeps
        Claude's lines Claude's across rebase, merge, stash, reset, delete-then-restore
        and reformatting. `human` is only given with positive evidence (module docstring).
        """
        local = self.path_known.get(path, {})
        git = actor in ("vcs", "baseline")
        memory: dict[int, str] = {}  # fresh line -> label taken from the line memory
        for j in fresh:
            key = norm(new_lines[j])
            before = local.get(key) if key else None
            if before and before != "human":
                memory[j] = before
            if actor == "claude":
                labels[j] = "claude"
            elif j in memory:
                labels[j] = memory[j]
            elif git or not evidence or key in foreign:
                labels[j] = "unrecorded"
                if key in foreign:
                    memory[j] = "unrecorded"  # an unrecorded commit already has this line
            elif actor == "human" and replaced and j in replaced:
                labels[j] = combine(replaced[j], actor)
            else:
                labels[j] = actor
        if actor == "claude":
            wanted = None
        elif git or not evidence:
            wanted = local  # a block of remembered lines came back, human ones included
        else:
            wanted = {k: v for k, v in self.known.items() if v != "human"}
        if wanted:
            for run in _runs(fresh, new_lines, lambda j: norm(new_lines[j]) in wanted):
                for k in run:
                    if labels[k] in ("human", "unrecorded") and k not in memory:
                        labels[k] = wanted[norm(new_lines[k])]
                        memory[k] = labels[k]
        if not pool or git:
            return
        # moved blocks: runs of consecutive fresh lines that were all removed elsewhere
        for run in _runs(fresh, new_lines, lambda j: new_lines[j] in pool):
            for k in run:
                moved = None
                for lab in [*pool[new_lines[k]], memory.get(k)]:
                    moved = _stronger(moved, lab)
                labels[k] = moved

    # ---- queries -------------------------------------------------------
    def labels_for(self, sha: str, path: str, content: bytes | None = None) -> list[str] | None:
        """Labels of a blob. Unknown blobs are matched line by line against recorded
        versions of the same path; lines that match nothing are `unrecorded`."""
        if sha in self.labels:
            return self.labels[sha]
        if content is None:
            return None
        if b"\0" in content[:8192]:
            return None
        return self._guess(sha, path, split_lines(content))


def _runs(fresh: list[int], lines: list[str], eligible) -> list[list[int]]:
    """Runs of consecutive fresh lines that are blank or eligible, with at least
    MOVE_MIN non-blank lines. Returns the non-blank lines of each run."""
    runs: list[list[int]] = []
    run: list[int] = []
    for j in [*fresh, None]:
        ok = j is not None and (not lines[j].strip() or eligible(j))
        if ok and (not run or j == run[-1] + 1):
            run.append(j)
            continue
        solid = [k for k in run if lines[k].strip()]
        if len(solid) >= MOVE_MIN:
            runs.append(solid)
        run = [j] if ok else []
    return runs


def _pair(old: list[str], new: list[str]) -> dict[int, int]:
    """Map index in `new` -> index in `old` for lines that are edits of each other."""
    pairs: dict[int, int] = {}
    if len(old) * len(new) > PAIR_LIMIT:
        for k in range(min(len(old), len(new))):
            if _ratio(old[k], new[k]) >= SIMILAR:
                pairs[k] = k
        return pairs
    used: set[int] = set()
    for j, text in enumerate(new):
        best, best_score = None, SIMILAR
        for i, cand in enumerate(old):
            if i in used:
                continue
            score = _ratio(cand, text)
            if score > best_score or (score == best_score and best is None):
                best, best_score = i, score
        if best is not None:
            pairs[j] = best
            used.add(best)
    return pairs


def _ratio(a: str, b: str) -> float:
    a, b = a.strip(), b.strip()
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    m = difflib.SequenceMatcher(None, a, b, autojunk=False)
    if m.quick_ratio() < SIMILAR:
        return 0.0
    return m.ratio()


# ---- reports over a tree -----------------------------------------------------


def count(lines: list[str], labels: list[str]) -> Counter:
    c: Counter = Counter()
    for text, lab in zip(lines, labels, strict=False):
        if text.strip():
            c[lab] += 1
    return c


def verdict(counts: Counter) -> str:
    total = sum(counts.values())
    if not total:
        return "empty"
    present = [lab for lab in LABELS if counts.get(lab)]
    if len(present) == 1:
        return present[0]
    if counts.get("mixed") or (counts.get("claude") and counts.get("human")):
        return "mixed"
    return max(present, key=lambda lab: counts[lab])


def functions(source: str, labels: list[str]) -> list[dict]:
    """Per function/class attribution of a Python file. Empty list if it does not parse."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    lines = source.splitlines()
    out: list[dict] = []

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f"{prefix}{child.name}"
                start = min([child.lineno, *(d.lineno for d in child.decorator_list)])
                end = child.end_lineno or child.lineno
                counts = count(lines[start - 1 : end], labels[start - 1 : end])
                out.append(
                    {
                        "name": name,
                        "kind": "class" if isinstance(child, ast.ClassDef) else "function",
                        "start": start,
                        "end": end,
                        "counts": dict(counts),
                        "verdict": verdict(counts),
                    }
                )
                visit(child, name + ".")

    visit(tree, "")
    return out


def tree_report(
    attr: Attribution, root: str, tree: str, paths: list[str] | None = None
) -> list[dict]:
    """Attribution of every text file in a git tree (optionally filtered by path prefix/glob)."""
    import fnmatch

    listing = gitutil.ls_tree(root, tree)
    if paths:
        listing = {
            p: s
            for p, s in listing.items()
            if any(_path_match(p, q, fnmatch.fnmatch) for q in paths)
        }
    contents = gitutil.read_blobs(root, sorted(set(listing.values())))
    files = []
    for path in sorted(listing):
        sha = listing[path]
        data = contents.get(sha)
        if data is None or b"\0" in data[:8192]:
            continue
        labels = attr.labels_for(sha, path, data)
        if labels is None:
            continue
        lines = split_lines(data)
        counts = count(lines, labels)
        item = {
            "path": path,
            "blob": sha,
            "counts": dict(counts),
            "verdict": verdict(counts),
            "lines": lines,
            "labels": labels,
        }
        if path.endswith(".py"):
            item["functions"] = functions("\n".join(lines), labels)
        files.append(item)
    return files


def _path_match(path: str, pattern: str, glob) -> bool:
    return path == pattern or path.startswith(pattern.rstrip("/") + "/") or glob(path, pattern)


def total(files: list[dict]) -> Counter:
    c: Counter = Counter()
    for f in files:
        c.update(f["counts"])
    return c


def changed_line_counts(attr: Attribution, root: str, old_tree: str, new_tree: str) -> Counter:
    """Labels of the lines that `new_tree` adds or changes relative to `old_tree`."""
    from .snapshot import diff_trees

    changes = [c for c in diff_trees(root, old_tree, new_tree) if c.get("new")]
    shas = sorted({c[k] for c in changes for k in ("old", "new") if c.get(k)})
    blobs = gitutil.read_blobs(root, shas)
    counts: Counter = Counter()
    for c in changes:
        data = blobs.get(c["new"])
        if data is None:
            continue
        labels = attr.labels_for(c["new"], c["path"], data)
        if labels is None:
            continue
        new_lines = split_lines(data)
        old_data = blobs.get(c["old"]) if c.get("old") else b""
        old_lines = split_lines(old_data or b"")
        sm = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
        for tag, _i1, _i2, j1, j2 in sm.get_opcodes():
            if tag in ("insert", "replace"):
                counts.update(count(new_lines[j1:j2], labels[j1:j2]))
    return counts


NAMES = {"claude": "Claude", "human": "me"}


def share_text(counts: Counter | dict) -> str:
    total_lines = sum(counts.values())
    if not total_lines:
        return "no line changes"
    parts = []
    for lab in LABELS:
        n = counts.get(lab, 0)
        if n:
            parts.append(f"{round(100 * n / total_lines)}% {NAMES.get(lab, lab)}")
    return f"{total_lines} lines: " + ", ".join(parts)
