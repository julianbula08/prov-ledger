"""Private reports: session, run, slice, AI-use appendix, hours.

These read the raw log and may show prompts and notes. They are for you and
for people you choose, not for a public repository. The appendix is scrubbed of
local paths, e-mail addresses and secrets because it may go into a paper.
"""

from __future__ import annotations

import fnmatch
import tomllib
from collections import Counter
from datetime import date

from .. import gitutil, hours, registry, snapshot
from ..attribution import LABELS, Attribution, tree_report
from ..public import finalize
from ..store import Store, short
from . import LABEL_LEGEND, LABEL_NAMES, LIMITS, share_table, table, verdict_counts

SLICE_TEMPLATE = """# Slices: the parts of your work a report should cover.
# Example:
#
# [slices.paper]
# title = "My project: the part described in the paper"
# projects = ["my-project"]
# paths = ["src/mypkg/parser/", "tests/test_parser*.py"]   # prefixes or globs; empty = everything
# functions = ["src/mypkg/parser/core.py:parse"]  # optional, Python only
# decision_tags = ["paper"]      # empty = all decisions of these projects
# run_tags = ["paper"]           # empty = all runs of these projects
# evidence_tags = ["paper"]      # empty = all evidence of these projects
# since = "2026-01-01"           # optional
# until = "2026-12-31"           # optional
# rev = "HEAD"                   # optional; default is the current working tree
"""


def load_slices(store: Store) -> dict[str, dict]:
    try:
        with open(store.config_dir / "slices.toml", "rb") as f:
            return dict(tomllib.load(f).get("slices", {}))
    except OSError:
        return {}


def slice_config(store: Store, name: str | None, project: str | None) -> dict:
    """A named slice, or an implicit slice covering one whole project."""
    if name:
        slices = load_slices(store)
        if name not in slices:
            raise SystemExit(
                f"no slice {name!r} in {store.config_dir / 'slices.toml'} "
                f"(known: {', '.join(slices) or 'none'})"
            )
        cfg = dict(slices[name])
        cfg.setdefault("title", name)
    else:
        cfg = {"title": f"Project {project}", "projects": [project]}
    known = registry.load(store)
    for p in cfg.get("projects", []):
        if p not in known:
            raise SystemExit(f"slice refers to unknown project {p!r}")
    if not cfg.get("projects"):
        raise SystemExit("a slice needs at least one project")
    return cfg


def _in_period(ts: str, cfg: dict) -> bool:
    day = ts[:10]
    return not (cfg.get("since") and day < cfg["since"]) and not (
        cfg.get("until") and day > cfg["until"]
    )


def _tagged(entry: dict, wanted: list[str]) -> bool:
    return not wanted or bool(set(entry["body"].get("tags", [])) & set(wanted))


def _path_in(path: str, patterns: list[str]) -> bool:
    return not patterns or any(
        path == q or path.startswith(q.rstrip("/") + "/") or fnmatch.fnmatch(path, q)
        for q in patterns
    )


def gather(store: Store, cfg: dict) -> dict:
    """Everything a slice or appendix report needs."""
    projects = cfg["projects"]
    roots = registry.load(store)
    paths = cfg.get("paths", [])
    wanted_fns = cfg.get("functions", [])
    entries = [e for e in store.effective() if e.get("project") in projects]
    in_period = [e for e in entries if _in_period(e["ts"], cfg)]

    files: list[dict] = []
    for project in projects:
        root = roots[project]
        if cfg.get("rev"):
            tree = gitutil.text(root, "rev-parse", f"{cfg['rev']}^{{tree}}")
        else:
            snapshot.observe(store, project, root, "manual", context="cli")
            tree = snapshot.read_state(store, project)["last_tree"]
        attr = Attribution.load(store, project)
        for item in tree_report(attr, root, tree, paths or None):
            item["project"] = project
            files.append(item)

    functions = []
    for f in files:
        for fn in f.get("functions", []):
            key = f"{f['path']}:{fn['name']}"
            if not wanted_fns or key in wanted_fns:
                functions.append({**fn, "path": f["path"], "project": f["project"]})
    lines: Counter = Counter()
    if wanted_fns:
        for fn in functions:
            lines.update(fn["counts"])
    else:
        for f in files:
            lines.update(f["counts"])

    touching = set()  # sessions that changed a file of the slice
    by_actor: Counter = Counter()
    for e in in_period:
        if e["type"] == "transition":
            hit = [c for c in e["body"]["files"] if _path_in(c["path"], paths)]
            if hit:
                by_actor[e["body"]["actor"]] += 1
                if e.get("session"):
                    touching.add(e["session"])
    sessions = []
    for sid in sorted(touching):
        mine = [e for e in in_period if e.get("session") == sid]
        start = next((e for e in mine if e["type"] == "session_start"), mine[0])
        sessions.append(
            {
                "id": sid,
                "project": start.get("project"),
                "day": mine[0]["ts"][:10],
                "model": start["body"].get("model") if start["type"] == "session_start" else None,
                "prompts": sum(e["type"] == "prompt" for e in mine),
                "tool_calls": sum(e["type"] == "tool_use" for e in mine),
            }
        )
    commits = [e for e in in_period if e["type"] == "commit"]
    if paths:
        keep = set()
        for project in projects:
            out = gitutil.text(roots[project], "log", "--format=%H", "--all", "--", *paths,
                               check=False)  # fmt: skip
            keep |= set(out.split())
        commits = [c for c in commits if c["body"]["sha"] in keep]
    return {
        "cfg": cfg,
        "files": files,
        "functions": functions,
        "lines": lines,
        "sessions": sessions,
        "models": sorted({s["model"] for s in sessions if s["model"]}),
        "transitions_by_actor": by_actor,
        "commits": commits,
        "decisions": [
            e for e in in_period
            if e["type"] == "decision" and _tagged(e, cfg.get("decision_tags", []))
        ],
        "drafts": [e for e in in_period if e["type"] == "decision_draft"],
        "runs": [
            e for e in in_period
            if e["type"] == "run" and _tagged(e, cfg.get("run_tags", []))
        ],
        "evidence": [
            e for e in in_period
            if e["type"] == "evidence" and _tagged(e, cfg.get("evidence_tags", []))
        ],
        "reviews": [e for e in in_period if e["type"] == "review"],
    }  # fmt: skip


def _integrity(store: Store) -> str:
    from ..verify import suspicious_commands, verify

    rep = verify(store, check_objects=False, check_projects=False)
    backups = [e for e in store.entries() if e["type"] == "backup"]
    last = backups[-1]["ts"][:10] if backups else "never"
    state = "passes" if rep.ok else f"FAILS ({len(rep.problems)} problem(s))"
    hits = suspicious_commands(store)
    flagged = (
        "No recorded shell command by Claude mentions a human-only action (confirming "
        "decisions, amending or voiding entries, logging hours). This is a text search over the "
        "recorded commands, not a proof."
        if not hits
        else f"{len(hits)} shell command(s) by Claude mention a human-only action (confirming "
        "decisions, amending or voiding entries, logging hours); `prov verify` lists them for "
        "inspection."
    )
    return (
        f"The record is an append-only log of {rep.entries} entries. Each entry contains the "
        f"hash of the one before it, so changing, removing or reordering entries breaks the "
        f"chain. The chain check currently {state}; the hash of the newest entry is "
        f"`{store.head()[:16]}…`. Entries are anchored outside the log in two ways: every "
        f"recorded commit stores the log's newest hash in a git note, and the log is backed up "
        f"to a private repository (last backup: {last}) whose history carries timestamps the "
        f"author does not control. Entries newer than the last anchor are protected by the "
        f"chain only. {flagged}"
    )


def _decision_rows(decisions: list[dict]) -> list[list]:
    return [
        [
            d["ts"][:10],
            d["body"]["type"],
            d["body"]["title"],
            d["body"]["proposed_by"],
            d["body"]["decided_by"],
            d["body"]["rationale"],
            "; ".join(d["body"]["alternatives"]) or "-",
            short(d["id"]),
        ]
        for d in decisions
    ]


def _origin_table(decisions: list[dict]) -> str:
    combos = Counter((d["body"]["proposed_by"], d["body"]["decided_by"]) for d in decisions)
    rows = [[p, d, n] for (p, d), n in sorted(combos.items())]
    return table(["proposed by", "decided by", "count"], rows)


def _evidence_rows(evidence: list[dict]) -> list[list]:
    return [
        [
            e["body"]["date"],
            e["body"]["kind"],
            e["body"]["summary"],
            e["body"]["me"] or "-",
            e["body"]["claude"] or "-",
            e["body"]["link"] or e["body"]["path"] or "-",
            (e["body"]["sha256"] or "-")[:12],
            "terminal" if e["context"] == "tty" else e["context"],
        ]
        for e in evidence
    ]


def slice_report(store: Store, name: str | None, project: str | None = None) -> str:
    g = gather(store, slice_config(store, name, project))
    cfg = g["cfg"]
    out = [f"# Slice report: {cfg['title']}", ""]
    scope = [["projects", ", ".join(cfg["projects"])]]
    scope.append(["paths", ", ".join(cfg.get("paths", [])) or "all files"])
    if cfg.get("functions"):
        scope.append(["functions", ", ".join(cfg["functions"])])
    scope.append(["revision", cfg.get("rev", "working tree")])
    scope.append(["period", f"{cfg.get('since', 'start')} to {cfg.get('until', 'today')}"])
    scope.append(["generated", date.today().isoformat()])
    out += [table(["scope", "value"], scope)]

    out += ["## My share and Claude's", "", "### Lines (non-blank)", "", share_table(g["lines"])]
    fn = verdict_counts(g["functions"])
    out += ["### Functions and classes (Python)", "", share_table(fn, "functions")]
    out += [LABEL_LEGEND]
    rows = [
        [f["project"], f"`{f['path']}`", LABEL_NAMES.get(f["verdict"], f["verdict"])]
        + [f["counts"].get(lab, 0) for lab in LABELS]
        for f in g["files"]
    ]
    out += [
        "### Files",
        "",
        table(["project", "file", "verdict", *[LABEL_NAMES[lab] for lab in LABELS]], rows),
    ]
    rows = [
        [f"`{fn['path']}`", fn["name"], fn["kind"], LABEL_NAMES.get(fn["verdict"], fn["verdict"])]
        + [fn["counts"].get(lab, 0) for lab in ("claude", "human", "mixed")]
        for fn in g["functions"]
    ]
    out += [
        "### Functions",
        "",
        table(["file", "name", "kind", "verdict", "Claude", "me", "mixed"], rows),
    ]

    out += ["## Decisions by origin", "", _origin_table(g["decisions"])]
    out += [
        table(
            ["date", "type", "what", "proposed by", "decided by", "why", "rejected", "id"],
            _decision_rows(g["decisions"]),
        )
    ]
    if g["drafts"]:
        out += [f"_{len(g['drafts'])} unconfirmed draft(s) are not counted._", ""]

    out += ["## Review trail", ""]
    rows = [
        [s["day"], s["project"], s["id"][:8], s["model"] or "-", s["prompts"], s["tool_calls"]]
        for s in g["sessions"]
    ]
    out += [
        "Sessions that changed files of this slice:",
        "",
        table(["day", "project", "session", "model", "my prompts", "Claude tool calls"], rows),
    ]
    rows = [
        [
            c["body"]["author_date"][:10],
            f"`{c['body']['sha'][:12]}`",
            c["body"]["subject"],
            ", ".join(f"{LABEL_NAMES[k]} {v}" for k, v in c["body"]["lines"].items()) or "-",
        ]
        for c in g["commits"]
    ]
    out += ["Commits:", "", table(["date", "commit", "subject", "changed lines by author"], rows)]
    rows = [[r["ts"][:10], short(r["id"]), str(r["body"])[:160]] for r in g["reviews"]]
    out += ["Recorded reviews:", "", table(["date", "id", "content"], rows)]

    rows = [
        [
            r["ts"][:10],
            short(r["id"]),
            ", ".join(r["body"]["tags"]) or "-",
            f"`{(r['body']['commit'] or '-')[:12]}`",
            "YES" if r["body"]["dirty"] else "no",
            ", ".join(f"{k}={v}" for k, v in r["body"]["seeds"].items()) or "-",
            r["body"]["exit_code"],
        ]
        for r in g["runs"]
    ]
    out += [
        "## Experiments",
        "",
        table(["date", "run", "tags", "commit", "uncommitted", "seeds", "exit"], rows),
    ]
    out += [
        "## Evidence",
        "",
        table(
            [
                "date",
                "kind",
                "summary",
                "my part",
                "Claude's part",
                "where",
                "sha256",
                "entered via",
            ],
            _evidence_rows(g["evidence"]),
        ),  # fmt: skip
    ]
    out += ["## Method limits", "", LIMITS, "## Integrity", "", _integrity(store), ""]
    return "\n".join(out)


def appendix(store: Store, name: str | None, project: str | None = None) -> str:
    g = gather(store, slice_config(store, name, project))
    cfg = g["cfg"]
    prompts = sum(s["prompts"] for s in g["sessions"])
    calls = sum(s["tool_calls"] for s in g["sessions"])
    days = sorted({s["day"] for s in g["sessions"]})
    out = [
        f"# Appendix: Use of AI ({cfg['title']})",
        "",
        "## Tools",
        "",
        f"The code covered by this appendix was developed with Claude Code "
        f"(models: {', '.join(g['models']) or 'not recorded'}). "
        f"{len(g['sessions'])} recorded sessions"
        + (f" between {days[0]} and {days[-1]}" if days else "")
        + f" changed it; in them I wrote {prompts} prompts and Claude made {calls} tool calls. "
        f"In addition, {sum(e['body']['kind'] == 'chat' for e in g['evidence'])} chat(s) with "
        f"Claude outside Claude Code and "
        f"{sum(e['body']['kind'] != 'chat' for e in g['evidence'])} own note(s) or derivation(s) "
        "are logged as evidence below.",
        "",
        "## How authorship was recorded",
        "",
        "A recorder (prov) ran alongside the sessions in this repository. It took a snapshot "
        "of the working tree before and after each tool call of the AI that could change "
        "files, at each commit and at the start of each session. Changed lines are attributed "
        "from those snapshots, not from memory; where a snapshot is missing or the record is "
        "incomplete, the line is not counted as mine:",
        "",
        LABEL_LEGEND,
        "## Who wrote the code",
        "",
        share_table(g["lines"]),
    ]
    fn = verdict_counts(g["functions"])
    if fn:
        out += ["By function or class (Python):", "", share_table(fn, "functions")]
    out += [
        "## Who had the ideas and made the decisions",
        "",
        "Each entry was drafted during the work and counts only because I confirmed it "
        "myself afterwards.",
        "",
        _origin_table(g["decisions"]),
        table(
            ["date", "type", "what", "proposed by", "decided by", "why", "rejected", "id"],
            _decision_rows(g["decisions"]),
        ),
        "## Further evidence",
        "",
        table(
            [
                "date",
                "kind",
                "summary",
                "my part",
                "Claude's part",
                "where",
                "sha256",
                "entered via",
            ],
            _evidence_rows(g["evidence"]),
        ),  # fmt: skip
        "## Limits of this record",
        "",
        LIMITS,
        "## Integrity of the record",
        "",
        _integrity(store),
        "",
    ]
    return finalize("\n".join(out), keep_links=True)


# ---- session and run ---------------------------------------------------------


def find_session(store: Store, ref: str | None) -> str:
    starts = [e for e in store.entries() if e["type"] == "session_start"]
    if not starts:
        raise SystemExit("no sessions recorded yet")
    if not ref or ref == "latest":
        return starts[-1]["session"]
    hits = sorted({e["session"] for e in starts if e["session"].startswith(ref)})
    if len(hits) != 1:
        raise SystemExit(f"{len(hits)} sessions match {ref!r}")
    return hits[0]


def session_report(store: Store, ref: str | None) -> str:
    sid = find_session(store, ref)
    mine = [e for e in store.entries() if e.get("session") == sid]
    start = next(e for e in mine if e["type"] == "session_start")
    b = start["body"]
    out = [
        f"# Session {sid[:8]}",
        "",
        table(
            ["field", "value"],
            [
                ["session id", sid],
                ["project", start.get("project")],
                ["started", b.get("original_ts") or mine[0]["ts"]],
                ["last event", mine[-1]["ts"]],
                ["model", b.get("model") or "-"],
                ["start kind", b.get("source") or "-"],
                ["git branch / head", f"{b.get('git_branch') or '-'} / {b.get('git_head') or '-'}"],
                ["recorded by", "hooks" if start["context"] == "hook" else start["context"]],
            ],
        ),
        "## Prompts",
        "",
    ]
    prompts = [e for e in mine if e["type"] == "prompt"]
    out.append(
        table(
            ["time", "chars", "prompt (start)"],
            [
                [
                    (e["body"].get("original_ts") or e["ts"])[:19],
                    e["body"]["chars"],
                    e["body"]["text"][:240],
                ]
                for e in prompts
            ],  # fmt: skip
        )
    )
    tools = Counter(e["body"].get("tool_name") for e in mine if e["type"] == "tool_use")
    failed = Counter(
        e["body"].get("tool_name")
        for e in mine
        if e["type"] == "tool_result" and not e["body"]["ok"]
    )
    out += [
        "## Tool calls",
        "",
        table(
            ["tool", "calls", "failed"],
            [[t, n, failed.get(t, 0)] for t, n in tools.most_common()],
        ),
        "## File changes",
        "",
    ]
    changes: dict[str, Counter] = {}
    for e in mine:
        if e["type"] == "transition":
            for c in e["body"]["files"]:
                actor = (e["body"].get("overrides") or {}).get(c["path"], e["body"]["actor"])
                changes.setdefault(c["path"], Counter())[actor] += 1
    actors = ["claude", "human", "unattributed", "vcs"]
    out.append(
        table(
            ["file", *[f"changes by {LABEL_NAMES.get(a, a)}" for a in actors]],
            [[f"`{p}`", *[c.get(a, 0) for a in actors]] for p, c in sorted(changes.items())],
        )
    )
    commits = [e for e in mine if e["type"] == "commit"]
    out += [
        "## Commits",
        "",
        table(
            ["commit", "subject", "changed lines"],
            [
                [
                    f"`{c['body']['sha'][:12]}`",
                    c["body"]["subject"],
                    ", ".join(f"{LABEL_NAMES[k]} {v}" for k, v in c["body"]["lines"].items()),
                ]
                for c in commits
            ],
        ),
        "## Decisions and runs",
        "",
    ]
    superseded = {e["supersedes"] for e in store.entries() if e.get("supersedes")}
    voided = store.voided()
    rows = []
    for e in mine:
        if e["type"] == "decision_draft":
            state = "superseded" if e["id"] in superseded else "DRAFT (unconfirmed)"
            rows.append([e["type"], short(e["id"]), e["body"]["title"], state])
        elif e["type"] == "decision":
            state = "superseded" if e["id"] in superseded else "confirmed"
            state = "VOIDED" if e["id"] in voided else state
            rows.append([e["type"], short(e["id"]), e["body"]["title"], state])
        elif e["type"] == "run":
            rows.append([e["type"], short(e["id"]), " ".join(e["body"]["command"])[:80],
                         f"exit {e['body']['exit_code']}"])  # fmt: skip
    out.append(table(["kind", "id", "what", "state"], rows))
    chunks = [e for e in mine if e["type"] == "transcript_chunk"]
    out += [
        "## Transcript",
        "",
        f"{len(chunks)} chunk(s), {sum(c['body']['length'] for c in chunks)} bytes, stored under "
        f"`transcripts/{start.get('project')}/{sid}/` in the raw log.",
        "",
    ]
    return "\n".join(out)


def run_report(store: Store, ref: str | None) -> str:
    runs = store.effective({"run"})
    if not runs:
        raise SystemExit("no runs recorded yet")
    entry = runs[-1] if not ref or ref == "latest" else store.find(ref)
    if entry["type"] != "run":
        raise SystemExit(f"{ref} is a {entry['type']} entry, not a run")
    b = entry["body"]
    env = b["env"]
    out = [
        f"# Run {short(entry['id'])}",
        "",
        table(
            ["field", "value"],
            [
                ["run id", entry["id"]],
                ["project", entry.get("project")],
                ["when", entry["ts"]],
                ["command", f"`{' '.join(b['command'])}`"],
                ["working directory", b["cwd"]],
                ["commit", b["commit"] or "none"],
                ["branch", b["branch"] or "-"],
                ["uncommitted changes", "YES, diff stored with the run" if b["dirty"] else "no"],
                ["seeds", ", ".join(f"{k}={v}" for k, v in b["seeds"].items()) or "none found"],
                ["exit code", b["exit_code"]],
                ["duration", f"{b['duration_s']} s"],
                ["tags", ", ".join(b["tags"]) or "-"],
                ["started by", entry["context"]],
                ["session", entry.get("session") or "-"],
            ],
        ),
        "## Environment",
        "",
        table(
            ["field", "value"],
            [
                ["python", env.get("python") or "-"],
                ["platform", env.get("platform")],
                ["uv.lock sha256", env.get("uv_lock_sha256") or "-"],
                [
                    "installed packages",
                    f"{env.get('packages', '-')} (list: object "
                    f"{(env.get('packages_obj') or '-')[:12]})",
                ],
            ],
        ),  # fmt: skip
        "## Configuration files",
        "",
        table(["file", "sha256"], [[f"`{c['path']}`", c["sha256"]] for c in b["configs"]]),
        "## Output files",
        "",
        table(
            ["file", "bytes", "sha256", "declared with --out"],
            [
                [f"`{o['path']}`", o.get("size"), o["sha256"], "yes" if o["declared"] else "no"]
                for o in b["outputs"]
            ],
        ),  # fmt: skip
        "## Reproduce",
        "",
        "```bash",
        b["repro"],
        "```",
        "",
    ]
    return "\n".join(out)


def hours_report(store: Store, today: date | None = None) -> str:
    s = hours.summary(store, today)
    out = ["# Hours", ""]
    if s["warnings"]:
        out += [*[f"> **Warning:** {w}" for w in s["warnings"]], ""]
    out.append(
        table(
            ["figure", "hours"],
            [
                ["logged so far", s["total_logged"]],
                ["planned in total", s["total_planned"]],
                ["projected total (logged + remaining plan)", s["projected"]],
                ["hard limit", f"{s['limit']:g}"],
                ["left under the limit", s["left_under_limit"]],
                ["margin (limit - projected)", round(s["limit"] - s["projected"], 2)],
            ],
        )
    )
    pace = "-" if s["pace_needed"] is None else f"{s['pace_needed']} h/week"
    allowed = "-" if s["pace_allowed"] is None else f"{s['pace_allowed']} h/week"
    out += [
        f"Deadline {s['deadline']} ({s['days_left']} days left). Pace needed to finish the "
        f"plan: {pace}. Pace that would use up the limit: {allowed}.",
        "",
        "## Burn vs. plan",
        "",
    ]
    rows = [
        [
            r["id"],
            r["title"] or "-",
            f"{r['planned']:g}",
            r["logged"],
            r["remaining"],
            f"{100 * r['logged'] / r['planned']:.0f}%" if r["planned"] else "-",
            f"+{r['over']:g}" if r["over"] else "",
        ]
        for r in s["rows"]
    ]
    rows += [[k, "(not in plan)", "-", v, "-", "-", ""] for k, v in s["unknown"].items()]
    out.append(table(["ID", "title", "planned", "logged", "remaining", "burn", "over"], rows))
    recent = hours.logged(store)[-15:]
    out += [
        "## Latest entries",
        "",
        table(
            ["date", "ID", "hours", "source", "note"],
            [
                [
                    h["body"]["date"],
                    h["body"]["id"],
                    h["body"]["hours"],
                    h["body"]["source"],
                    h["body"]["note"] or "-",
                ]
                for h in recent
            ],
        ),  # fmt: skip
    ]
    return "\n".join(out)
