"""Public release report: "How this was built" and results -> commits.

This module must not import the store. Its only input is a `PublicView`, and
its output goes through `public.finalize` before anyone sees it.
"""

from __future__ import annotations

from collections import Counter

from ..attribution import LABELS
from ..public import PUBLIC_END, PUBLIC_MARK, PublicView, finalize
from . import LABEL_LEGEND, LABEL_NAMES, LIMITS, share_table, table, verdict_counts


def render(view: PublicView) -> str:
    s = view.summary
    lines = Counter()
    for f in view.files:
        lines.update(f["counts"])
    out = [PUBLIC_MARK, "## How this was built", ""]
    models = ", ".join(s["models"]) or "not recorded"
    period = f"{s['first_day']} to {s['last_day']}" if s["first_day"] else "not recorded"
    out.append(
        "This project was developed with AI assistance (Claude Code). Sessions, file changes "
        "and commits in this repository were recorded by "
        "a local recorder (prov) in an append-only, hash-chained log that stays private. "
        "What the recorder could not observe is listed under the known limits below. "
        "The figures below are generated from that log; prompts, transcripts and notes are "
        "not published."
    )
    out += [
        "",
        table(
            ["what", "value"],
            [
                ["recorded Claude Code sessions", s["sessions"]],
                ["period", period],
                ["models", models],
                ["prompts written", s["prompts"]],
                ["tool calls by Claude", s["tool_calls"]],
                ["recorded commits", len(view.commits)],
                ["recorded experiment runs", len(view.runs)],
                ["confirmed decisions in the log", s["decisions"]],
                [
                    "logged evidence (chats / notes / derivations)",
                    f"{s['evidence_chats']} / {s['evidence_notes']} / {s['evidence_derivations']}",
                ],
            ],
        ),
        "### Who wrote the code",
        "",
        "Non-blank lines of the published revision, by author:",
        "",
        share_table(lines),
    ]
    if view.functions:
        fn = verdict_counts(view.functions)
        out += [
            'Python functions and classes, by author ("mixed" means both contributed):',
            "",
            share_table(fn, "functions"),
        ]
    out += ["What the labels mean:", "", LABEL_LEGEND]
    out += ["Known limits of the method:", "", LIMITS]

    if view.decisions:
        out += ["### Selected decisions", ""]
        rows = [
            [d["date"], d["type"], d["title"], d["proposed_by"], d["decided_by"], d["rationale"]]
            for d in view.decisions
        ]
        out.append(table(["date", "type", "what", "proposed by", "decided by", "why"], rows))

    out += ["### Results and the commits that produced them", ""]
    rows = []
    for r in view.runs:
        outputs = ", ".join(
            f"`{p}` ({h[:12]})" for p, h in zip(r["output_paths"], r["output_hashes"], strict=False)
        )
        rows.append(
            [
                r["id"],
                r["date"],
                ", ".join(r["tags"]) or "-",
                f"`{r['commit'][:12]}`" if r["commit"] else "-",
                "yes" if r["dirty"] else "no",
                ", ".join(r["seeds"]) or "-",
                r["exit_code"],
                outputs or "-",
            ]
        )
    out.append(
        table(
            [
                "run",
                "date",
                "tags",
                "commit",
                "uncommitted changes",
                "seeds",
                "exit",
                "outputs (sha256)",
            ],
            rows,
        )  # fmt: skip
    )

    out += ["### Files", "", "<details><summary>Per-file attribution</summary>", ""]
    hidden = [f for f in view.files if f["path"] is None]
    if hidden:
        out += [
            f"The paths of {len(hidden)} files are withheld because they contain a private "
            "name; their lines are counted above.",
            "",
        ]
    rows = [
        [
            f"`{f['path']}`" if f["path"] else "(path withheld)",
            LABEL_NAMES.get(f["verdict"], f["verdict"]),
        ]
        + [f["counts"].get(lab, 0) for lab in LABELS]
        for f in view.files
    ]
    out.append(table(["file", "verdict", *[LABEL_NAMES[lab] for lab in LABELS]], rows))
    out += ["</details>", "", PUBLIC_END, ""]
    return finalize("\n".join(out))
