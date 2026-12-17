"""`prov install`: wire prov into Claude Code. `prov init`: register a project."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import gitutil, registry, snapshot
from .store import Store
from .transcripts import claude_dir

HOOK_EVENTS = [
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "Stop",
    "StopFailure",
    "SubagentStop",
    "PreCompact",
    "SessionEnd",
]
HOOK_TIMEOUT = 5
RETENTION_DAYS = 3650
MARK = "prov-hook"

GIT_HOOKS = ["prepare-commit-msg", "post-commit", "post-rewrite", "post-checkout", "post-merge"]
STUB_MARK = "# prov-managed"

SKILL = """---
name: prov-decisions
description: Draft decision-log entries for this session into the prov ledger. Use at the end of a work session, or when the user asks to log decisions.
---

Review this conversation and draft one entry for each idea, decision, rejection or
change of direction that mattered for the project. Skip routine steps.

For each one run:

    prov draft add --type <idea|decision|rejection|change> \\
      --title "<one line>" \\
      --proposed-by <me|claude|both> --decided-by <me|claude|both> \\
      --rationale "<why>" [--alt "<rejected alternative>"]... [--tag <tag>]...

Rules:

- `me` is the user. Be strict and honest about who proposed and who decided. If you
  proposed something and the user only agreed, that is `--proposed-by claude --decided-by me`.
  When unsure, do not credit the user.
- Drafts do not count until the user confirms them with `prov confirm`. Never run
  `prov confirm` yourself; it refuses to run inside a Claude Code session anyway.
- Finish by listing the drafts you added in one line each and remind the user to run
  `prov confirm` in a Linux or WSL terminal, outside Claude Code (not in PowerShell).
"""

CLAUDE_MD_BLOCK = """<!-- prov:start -->
## Provenance (prov)

This project is recorded by `prov`. When a significant idea, decision, rejection or
change of direction happens in a session, draft it with `prov draft add` (see the
`prov-decisions` skill). State honestly who proposed and who decided. Never run
`prov confirm`. Run experiments through `prov run -- <command>`.
<!-- prov:end -->
"""


def hook_command() -> str:
    found = shutil.which("prov-hook")
    if found:
        return found
    sibling = Path(sys.argv[0]).resolve().parent / "prov-hook"
    if sibling.exists():
        return str(sibling)
    return f"{sys.executable} -m prov.hook"


def prov_command() -> str:
    return shutil.which("prov") or f"{sys.executable} -m prov.cli"


def _is_ours(group: dict) -> bool:
    """A hook group that consists only of prov's own hook command."""
    hooks = group.get("hooks", [])

    def ours(h: dict) -> bool:
        cmd = str(h.get("command", "")).strip()
        return os.path.basename(cmd) == MARK or cmd.endswith("-m prov.hook")

    return bool(hooks) and all(ours(h) for h in hooks)


def merge_settings(settings: dict, command: str) -> dict:
    """Return settings with prov's hooks added (idempotent) and long transcript retention."""
    out = json.loads(json.dumps(settings))
    hooks = out.setdefault("hooks", {})
    for event in HOOK_EVENTS:
        groups = [g for g in hooks.get(event, []) if not _is_ours(g)]
        groups.append({"hooks": [{"type": "command", "command": command, "timeout": HOOK_TIMEOUT}]})
        hooks[event] = groups
    current = out.get("cleanupPeriodDays")
    if not isinstance(current, int) or current < RETENTION_DAYS:
        out["cleanupPeriodDays"] = RETENTION_DAYS
    return out


def strip_settings(settings: dict) -> dict:
    out = json.loads(json.dumps(settings))
    hooks = out.get("hooks", {})
    for event in list(hooks):
        hooks[event] = [g for g in hooks[event] if not _is_ours(g)]
        if not hooks[event]:
            del hooks[event]
    if not hooks:
        out.pop("hooks", None)
    return out


def _write_settings(path: Path, new: dict) -> Path | None:
    backup = None
    path = path.resolve()  # write through a symlink instead of replacing it
    if path.exists():
        backup = path.with_name(f"{path.name}.prov-backup-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(path, backup)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".prov-tmp")
    tmp.write_text(json.dumps(new, indent=2) + "\n")
    os.replace(tmp, path)
    return backup


def install(store: Store, *, uninstall: bool = False) -> list[str]:
    msgs = []
    path = claude_dir() / "settings.json"
    try:
        current = json.loads(path.read_text()) if path.exists() else {}
    except ValueError as exc:
        raise SystemExit(f"{path} is not valid JSON; fix it first ({exc})") from exc
    new = strip_settings(current) if uninstall else merge_settings(current, hook_command())
    if new != current:
        backup = _write_settings(path, new)
        msgs.append(f"updated {path}" + (f" (previous version: {backup.name})" if backup else ""))
    else:
        msgs.append(f"{path} already up to date")
    if uninstall:
        msgs.append("hooks removed; the raw log and the skill were left in place")
        return msgs

    skill = claude_dir() / "skills" / "prov-decisions" / "SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    skill.write_text(SKILL)
    msgs.append(f"installed skill /prov-decisions ({skill})")

    store.ensure()
    from . import hours
    from .reports.private import SLICE_TEMPLATE

    if hours.init_config(store):
        msgs.append(f"created hours plan to edit: {hours.config_path(store)}")
    slices = store.config_dir / "slices.toml"
    if not slices.exists():
        slices.write_text(SLICE_TEMPLATE)
        msgs.append(f"created slice definitions to edit: {slices}")
    if not (store.root / ".git").exists():
        subprocess.run(
            ["git", "init", "-q", "-b", "main", str(store.root)], check=False, env=gitutil.env()
        )
        msgs.append(f"created raw log repository at {store.root}")
    msgs.append("hooks take effect in new Claude Code sessions; check with /hooks")
    return msgs


# ---- project registration ---------------------------------------------------


def _stub(name: str) -> str:
    return (
        "#!/bin/sh\n"
        f"{STUB_MARK}: installed by `prov init`; safe to delete\n"
        f'here="$(dirname "$0")"\n'
        f'if [ -x "$here/{name}.pre-prov" ]; then "$here/{name}.pre-prov" "$@" || exit $?; fi\n'
        f'{prov_command()} githook {name} "$@" 2>/dev/null || true\n'
    )


def install_git_hooks(root: str) -> list[str]:
    hooks_dir = Path(gitutil.text(root, "rev-parse", "--git-path", "hooks"))
    if not hooks_dir.is_absolute():
        hooks_dir = Path(root) / hooks_dir
    hooks_dir.mkdir(parents=True, exist_ok=True)
    done = []
    for name in GIT_HOOKS:
        path = hooks_dir / name
        if path.exists() and STUB_MARK not in path.read_text(errors="replace"):
            os.replace(path, hooks_dir / f"{name}.pre-prov")
        path.write_text(_stub(name))
        path.chmod(0o755)
        done.append(name)
    return done


def add_claude_md(root: str) -> bool:
    path = Path(root) / "CLAUDE.md"
    existing = path.read_text() if path.exists() else ""
    if "<!-- prov:start -->" in existing:
        return False
    sep = "" if not existing or existing.endswith("\n\n") else "\n"
    path.write_text(existing + sep + CLAUDE_MD_BLOCK)
    return True


def init_project(
    store: Store, path: str, name: str | None = None, claude_md: bool = True
) -> list[str]:
    root = gitutil.toplevel(path)
    if not root:
        raise SystemExit(f"{path} is not inside a git repository (run `git init` first)")
    name = name or os.path.basename(root)
    existing = registry.load(store)
    already = existing.get(name)
    if already and os.path.realpath(already) != os.path.realpath(root):
        raise SystemExit(f"project name {name!r} is already used for {already}; pass --name")
    registry.register(store, name, root)
    msgs = [f"registered project {name} at {root}"]
    # Written before the baseline snapshot so prov's own text is never counted as yours.
    if claude_md and not already and add_claude_md(root):
        msgs.append("added a prov section to CLAUDE.md")
    if not already:
        started = time.time()
        snap = snapshot.snapshot(root)
        tree = snap.tree
        listing = gitutil.ls_tree(root, tree)
        store.append(
            "project",
            {
                "name": name,
                "path": root,
                "baseline_tree": tree,
                "baseline_obj": store.put_json(listing),
                "baseline_files": len(listing),
                "git_head": gitutil.head(root),
            },
            project=name,
        )
        state = snapshot.read_state(store, name)
        state["last_tree"] = tree
        state["last_ok"] = started
        store.write_state(f"proj-{name}", state)
        snapshot.save_hidden(store, name, snap.hidden)
        gitutil.run(root, "update-ref", "refs/prov/last", tree, check=False)
        msgs.append(f"baseline recorded ({len(listing)} existing files count as pre-ledger)")
    hooks = install_git_hooks(root)
    msgs.append(f"git hooks installed: {', '.join(hooks)}")
    return msgs
