"""Hours against a plan and a hard limit (R6).

`config/hours.toml` in the data directory is edited by hand. Hours are only
ever counted from `hours` entries, which are written by `prov hours add` or by
accepting a suggestion at a terminal. Session times alone count for nothing.
"""

from __future__ import annotations

import tomllib
from collections import defaultdict
from datetime import date, datetime

from .store import HUMAN_SHELL, Store

GAP_SECONDS = 600  # pauses longer than this are not counted as active time

TEMPLATE = """# Hours plan. Edit freely; `prov hours report` reads this file.
limit = 500            # hard limit in hours
deadline = "2030-12-31"
warn_margin = 40       # warn when the projected total comes closer than this to the limit

# One table per ID. `planned` is in hours. Add, remove or rename IDs as needed.
"""

DEFAULT_IDS = ["reading", "design", "implementation", "experiments", "writing"]


def config_path(store: Store):
    return store.config_dir / "hours.toml"


def init_config(store: Store) -> bool:
    path = config_path(store)
    if path.exists():
        return False
    store.ensure()
    body = TEMPLATE + "".join(f'\n[items."{i}"]\ntitle = ""\nplanned = 0\n' for i in DEFAULT_IDS)
    path.write_text(body)
    return True


def load_config(store: Store) -> dict:
    try:
        with open(config_path(store), "rb") as f:
            raw = tomllib.load(f)
    except OSError:
        raw = {}
    items = {
        str(k): {"title": str(v.get("title", "")), "planned": float(v.get("planned", 0))}
        for k, v in raw.get("items", {}).items()
        if isinstance(v, dict)
    }
    return {
        "limit": float(raw.get("limit", 500)),
        "deadline": str(raw.get("deadline", "2030-12-31")),
        "warn_margin": float(raw.get("warn_margin", 40)),
        "items": items,
    }


def add(store: Store, item: str, hours: float, *, when: str | None = None, note: str = "",
        context: str, source: str = "manual", covers: dict | None = None) -> dict:  # fmt: skip
    if context != "tty":
        raise ValueError(f"hours must be logged by you in {HUMAN_SHELL} (not from a script)")
    cfg = load_config(store)
    if cfg["items"] and item not in cfg["items"]:
        raise ValueError(
            f"unknown ID {item!r}; known: {', '.join(cfg['items'])} (edit {config_path(store)})"
        )
    if not 0 < hours <= 24:
        raise ValueError("hours must be between 0 and 24 for one entry")
    if when:
        date.fromisoformat(when)
    body = {
        "id": item,
        "hours": round(float(hours), 2),
        "date": when or date.today().isoformat(),
        "note": note,
        "source": source,
        "covers": covers,
    }
    return store.append("hours", body, context=context)


def logged(store: Store) -> list[dict]:
    return store.effective({"hours"})


def _epoch(ts: str) -> float:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


def session_activity(store: Store) -> dict[tuple[str, str], dict]:
    """Active time per (local day, project) from recorded session events."""
    stamps: dict[tuple[str, str], list[float]] = defaultdict(list)
    for e in store.entries():
        if e["context"] != "hook" or not e.get("session") or not e.get("project"):
            continue
        stamps[(e["session"], e["project"])].append(_epoch(e["ts"]))
    out: dict[tuple[str, str], dict] = {}
    for (session, project), times in stamps.items():
        times.sort()
        for a, b in zip(times, times[1:], strict=False):
            if b - a <= GAP_SECONDS:
                day = datetime.fromtimestamp(a).date().isoformat()
                slot = out.setdefault((day, project), {"seconds": 0.0, "sessions": set()})
                slot["seconds"] += b - a
                slot["sessions"].add(session)
    return out


def suggestions(store: Store) -> list[dict]:
    """Days with session activity that no confirmed hours entry covers yet."""
    covered = {
        (h["body"]["covers"]["date"], h["body"]["covers"]["project"])
        for h in store.entries()
        if h["type"] == "hours" and h["body"].get("covers")
    }
    out = []
    for (day, project), slot in sorted(session_activity(store).items()):
        hours = round(slot["seconds"] / 3600, 2)
        if (day, project) in covered or hours < 0.05:
            continue
        out.append({"date": day, "project": project, "hours": hours,
                    "sessions": len(slot["sessions"])})  # fmt: skip
    return out


def summary(store: Store, today: date | None = None) -> dict:
    cfg = load_config(store)
    today = today or date.today()
    per: dict[str, float] = defaultdict(float)
    for h in logged(store):
        per[h["body"]["id"]] += h["body"]["hours"]
    rows = []
    for item, info in cfg["items"].items():
        done = round(per.get(item, 0.0), 2)
        rows.append(
            {
                "id": item,
                "title": info["title"],
                "planned": info["planned"],
                "logged": done,
                "remaining": round(max(info["planned"] - done, 0.0), 2),
                "over": round(max(done - info["planned"], 0.0), 2) if info["planned"] else 0.0,
            }
        )
    unknown = {k: round(v, 2) for k, v in per.items() if k not in cfg["items"]}
    total_logged = round(sum(per.values()), 2)
    total_planned = round(sum(i["planned"] for i in cfg["items"].values()), 2)
    projected = round(total_logged + sum(r["remaining"] for r in rows), 2)
    deadline = date.fromisoformat(cfg["deadline"])
    days_left = (deadline - today).days
    weeks_left = max(days_left / 7, 0.0)
    warnings = []
    limit, margin = cfg["limit"], cfg["warn_margin"]
    if total_logged > limit:
        warnings.append(f"OVER THE LIMIT: {total_logged} h logged, limit {limit:g} h")
    if total_planned > limit:
        warnings.append(f"the plan itself ({total_planned:g} h) exceeds the limit ({limit:g} h)")
    if projected > limit:
        warnings.append(
            f"projected total {projected:g} h exceeds the limit by {projected - limit:g} h"
        )
    elif projected > limit - margin:
        warnings.append(
            f"margin is thin: projected total {projected:g} h leaves {limit - projected:g} h "
            f"(warning threshold {margin:g} h)"
        )
    for r in rows:
        if r["over"]:
            warnings.append(f"{r['id']} is {r['over']:g} h over its plan")
    if unknown:
        warnings.append(f"hours logged for IDs missing from the plan: {', '.join(unknown)}")
    if days_left < 0:
        warnings.append("the deadline has passed")
    return {
        "rows": rows,
        "unknown": unknown,
        "limit": limit,
        "deadline": cfg["deadline"],
        "days_left": days_left,
        "total_logged": total_logged,
        "total_planned": total_planned,
        "projected": projected,
        "left_under_limit": round(limit - total_logged, 2),
        "pace_needed": round((projected - total_logged) / weeks_left, 2) if weeks_left else None,
        "pace_allowed": round((limit - total_logged) / weeks_left, 2) if weeks_left else None,
        "warnings": warnings,
    }
