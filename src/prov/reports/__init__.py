"""Markdown report generators. `private` reads the raw log; `release` only a PublicView."""

from __future__ import annotations

from collections import Counter

from ..attribution import LABELS

LABEL_NAMES = {
    "claude": "Claude",
    "human": "me",
    "mixed": "mixed",
    "unattributed": "unattributed",
    "unrecorded": "unrecorded",
    "pre-ledger": "pre-ledger",
}

LABEL_LEGEND = """\
- **Claude**: written by a Claude Code tool call (Edit, Write, or a shell command Claude ran).
- **me**: written while no Claude turn was running and with a complete record of that moment; a lower bound.
- **mixed**: a line one of us wrote and the other then changed.
- **unattributed**: changed during a Claude turn but outside any tool call; could be either, so it is not counted as mine.
- **unrecorded**: arrived without a record (for example through a git operation or from another machine).
- **pre-ledger**: existed before recording started for this repository.
"""

LIMITS = """\
- "me" is meant as a lower bound: a line counts as "me" only if it was written while no Claude turn or git operation was running, with a complete record of that moment. The known exceptions follow.
- Code pasted or retyped by hand from a chat, a patch applied by hand whose content is in no commit or was taken from another path, and a file copied in from a place the recorder does not store (or moved in and saved before the next snapshot) count as "me".
- Labels belong to file contents: a file Claude writes that is byte for byte identical to a version the author wrote earlier counts as "me".
- One or two lines of Claude's copied into another file count as "me"; three or more in a row stay Claude's unless the block was broken up while copying.
- Foreign code brought in by git counts as "me" where three or more of its lines in a row equal lines the author once wrote in the same file.
- A process Claude started that keeps writing files after the turn has ended counts as "me"; so do changes after a Claude session was silent for 30 minutes, changes by a Claude session started outside the repository through shell commands, and a short Claude turn whose recording was blocked throughout.
- In the other direction: a line that, ignoring whitespace, equals one Claude (or an unknown source, or a commit that was not recorded) wrote earlier in the same file keeps that label even if it was typed by hand. Every new line in a block of changes that replaces lines of Claude's is "mixed". An edit made by hand while a Claude tool call was running counts as Claude's.
- Lines brought in by git (merge, rebase, cherry-pick, reset, pull, stash) keep a recorded non-human label; other lines git brings in are "unrecorded" unless a block of three or more recorded lines returns. Hand edits made between such a git operation and the next snapshot are "unrecorded" too.
- Lines of files that were too large to store (over 512 KB) or ignored are "unrecorded" once the file becomes visible. Changes made while a snapshot was missed are "unattributed".
- A whitespace-only change keeps the previous author; blank lines are not counted.
- Function-level figures exist for Python files only. Linked git worktrees are not tracked.
- The recorder runs on the author's machine under the author's account. It prevents mistakes and makes later changes to the record detectable; it cannot prove that the record was not manipulated while it was being written.
"""


def cell(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def table(headers: list[str], rows: list[list[object]]) -> str:
    if not rows:
        return "_none_\n"
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    out += ["| " + " | ".join(cell(c) for c in row) + " |" for row in rows]
    return "\n".join(out) + "\n"


def pct(n: int, total: int) -> str:
    return f"{100 * n / total:.1f}%" if total else "-"


def share_table(counts: Counter | dict, unit: str = "lines") -> str:
    total = sum(counts.values())
    rows = [
        [LABEL_NAMES[lab], counts.get(lab, 0), pct(counts.get(lab, 0), total)]
        for lab in LABELS
        if counts.get(lab)
    ]
    rows.append(["**total**", total, "100%" if total else "-"])
    return table(["author", unit, "share"], rows)


def verdict_counts(items: list) -> Counter:
    return Counter(i["verdict"] for i in items if i["verdict"] != "empty")
