"""Claude Code hook entry point (`prov-hook`).

Contract: never block, never crash, never slow a session noticeably.

* Always exits 0. Exit 0 cannot block any hook event.
* Prints nothing except, on SessionStart, one JSON object with `systemMessage`.
* A watchdog ends the process (still exit 0) if it runs too long.
* Any error is written to `hook-errors.log` in the data directory.
* Sessions outside a registered project return before doing any work.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time

from .store import HUMAN_SHELL

WATCHDOG_SECONDS = 4
INLINE_TEXT = 2000
RESPONSE_LIMIT = 20_000

# Tools that cannot change files; no snapshot is taken around them.
READ_ONLY_TOOLS = frozenset(
    {
        "Read", "Grep", "Glob", "WebFetch", "WebSearch", "ToolSearch", "AskUserQuestion",
        "TodoWrite", "Agent", "Task", "Skill", "ExitPlanMode", "EnterPlanMode", "ListAgents",
        "SendMessage", "TaskCreate", "TaskUpdate", "TaskList", "TaskGet", "TaskStop",
    }
)  # fmt: skip


def _timeout(signum, frame):  # pragma: no cover - timing dependent
    try:
        from .store import Store

        Store().log_error("hook", "watchdog: hook took too long and was stopped")
    finally:
        os._exit(0)


def main() -> None:
    try:
        signal.signal(signal.SIGALRM, _timeout)
        signal.alarm(WATCHDOG_SECONDS)
    except (ValueError, OSError):
        pass
    try:
        message = run(sys.stdin.read())
        if message:
            sys.stdout.write(json.dumps({"systemMessage": message}))
    except BaseException as exc:  # noqa: BLE001 - fail open, whatever happens
        try:
            from .store import Store

            Store().log_error("hook", repr(exc))
        except BaseException:  # noqa: BLE001
            pass
    finally:
        try:
            sys.stdout.flush()
        except BaseException:  # noqa: BLE001
            pass
        os._exit(0)


def run(raw: str) -> str | None:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("hook input is not a JSON object")
    from . import registry
    from .store import Store

    store = Store(lock_timeout=1.0)
    try:
        found = registry.find(store, data.get("cwd") or os.getcwd())
        if not found:
            # a session started elsewhere may still edit a registered project by absolute path
            inp = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
            target = inp.get("file_path") or inp.get("notebook_path")
            if isinstance(target, str) and os.path.isabs(target):
                found = registry.find(store, os.path.dirname(target))
    except registry.RegistryError as exc:
        store.log_error("registry", f"NOTHING IS BEING RECORDED: {exc}")
        return None
    if not found:
        return None
    project, root = found
    event = data.get("hook_event_name", "")
    handler = HANDLERS.get(event)
    if handler is None:
        return None
    return handler(store, project, root, data)


# ---- helpers ---------------------------------------------------------------


def _common(project: str, data: dict) -> dict:
    return {"project": project, "session": data.get("session_id"), "context": "hook"}


def _agent(data: dict) -> dict:
    return {k: data[k] for k in ("agent_id", "agent_type") if data.get(k)}


def _observe(store, project, root, kind, data, **kw) -> None:
    from . import snapshot

    try:
        snapshot.observe(
            store,
            project,
            root,
            kind,
            session=data.get("session_id"),
            agent=bool(data.get("agent_id")),
            timeout=snapshot.HOOK_ADD_TIMEOUT,
            **kw,
        )
    except Exception as exc:  # noqa: BLE001 - capture continues without the snapshot
        hint = ""
        if "timed out" in repr(exc).lower():
            hint = " (large or very many untracked files? add them to .gitignore)"
        store.log_error(f"snapshot:{kind}", f"snapshot skipped: {exc!r}{hint}")


def _touch(store, project, data) -> None:
    from . import snapshot

    try:
        snapshot.touch(store, project, data.get("session_id"))
    except Exception:  # noqa: BLE001 - only keeps a turn alive; safe to miss
        pass


def _spawn_sync(store, project: str, data: dict, delay: float = 1.0) -> None:
    path, session = data.get("transcript_path"), data.get("session_id")
    if not path or not session:
        return
    try:
        subprocess.Popen(
            [sys.executable, "-m", "prov.transcripts", project, session, path, str(delay)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env={**os.environ, "PROV_HOME": str(store.root)},
        )
    except OSError as exc:
        store.log_error("transcript-spawn", repr(exc))


def _mutating(tool: str) -> bool:
    return tool not in READ_ONLY_TOOLS


def _tool_summary(data: dict) -> dict:
    inp = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    out = {
        "tool_name": data.get("tool_name"),
        "tool_use_id": data.get("tool_use_id"),
        **_agent(data),
    }
    path = inp.get("file_path") or inp.get("notebook_path")
    if path:
        out["file_path"] = path
    if isinstance(inp.get("command"), str):
        out["command"] = inp["command"][:300]
    return out


# ---- event handlers --------------------------------------------------------


def on_session_start(store, project, root, data) -> str | None:
    from . import gitutil

    store.append(
        "session_start",
        {
            "source": data.get("source"),
            "model": data.get("model"),
            "permission_mode": data.get("permission_mode"),
            "cwd": data.get("cwd"),
            "transcript_path": data.get("transcript_path"),
            "git_head": gitutil.head(root),
            "git_branch": gitutil.branch(root),
            "payload": store.put_json(data),
            **_agent(data),
        },
        **_common(project, data),
    )
    _observe(store, project, root, "session_start", data)
    return reminders(store)


def on_prompt(store, project, root, data) -> None:
    text = data.get("prompt") if isinstance(data.get("prompt"), str) else ""
    store.append(
        "prompt",
        {
            "prompt_id": data.get("prompt_id"),
            "text": text[:INLINE_TEXT],
            "chars": len(text),
            "permission_mode": data.get("permission_mode"),
            "payload": store.put_json(data),
        },
        **_common(project, data),
    )
    _observe(store, project, root, "prompt", data)


def on_pre_tool(store, project, root, data) -> None:
    # The event is written first, so it survives even if the snapshot is slow.
    tool = data.get("tool_name") or ""
    store.append(
        "tool_use",
        {**_tool_summary(data), "payload": store.put_json(data)},
        **_common(project, data),
    )
    if _mutating(tool):
        _observe(store, project, root, "pre", data, tool_use_id=data.get("tool_use_id"))
    else:
        _touch(store, project, data)


def _on_post(store, project, root, data, ok: bool) -> None:
    tool = data.get("tool_name") or ""
    summary = _tool_summary(data)
    payload = dict(data)
    response = json.dumps(payload.get("tool_response"), ensure_ascii=False, default=str)
    if len(response) > RESPONSE_LIMIT:
        # The full response is in the transcript; keep the log small.
        payload["tool_response"] = {"prov_truncated": True, "chars": len(response)}
    store.append(
        "tool_result",
        {
            **summary,
            "ok": ok,
            "duration_ms": data.get("duration_ms"),
            "payload": store.put_json(payload),
        },
        **_common(project, data),
    )
    if _mutating(tool):
        _observe(
            store,
            project,
            root,
            "post",
            data,
            tool_use_id=data.get("tool_use_id"),
            tool_name=tool,
            file_path=summary.get("file_path"),
        )
    else:
        _touch(store, project, data)


def on_post_tool(store, project, root, data) -> None:
    _on_post(store, project, root, data, True)


def on_post_tool_failure(store, project, root, data) -> None:
    _on_post(store, project, root, data, False)


def _on_stop(kind: str):
    def handler(store, project, root, data) -> None:
        store.append(
            "stop",
            {"kind": kind, "payload": store.put_json(data), **_agent(data)},
            **_common(project, data),
        )
        if kind == "subagent_stop":
            _touch(store, project, data)
        else:
            _observe(store, project, root, "stop", data)
        _spawn_sync(store, project, data)

    return handler


def on_pre_compact(store, project, root, data) -> None:
    _touch(store, project, data)
    _spawn_sync(store, project, data, delay=0)


def on_session_end(store, project, root, data) -> None:
    store.append(
        "session_end",
        {"reason": data.get("reason"), "payload": store.put_json(data)},
        **_common(project, data),
    )
    _observe(store, project, root, "session_end", data)
    _spawn_sync(store, project, data)


HANDLERS = {
    "SessionStart": on_session_start,
    "UserPromptSubmit": on_prompt,
    "PreToolUse": on_pre_tool,
    "PostToolUse": on_post_tool,
    "PostToolUseFailure": on_post_tool_failure,
    "Stop": _on_stop("stop"),
    "StopFailure": _on_stop("stop_failure"),
    "SubagentStop": _on_stop("subagent_stop"),
    "PreCompact": on_pre_compact,
    "SessionEnd": on_session_end,
}


# ---- reminders shown to the user at session start ---------------------------

BACKUP_MAX_AGE_DAYS = 7


def reminders(store) -> str | None:
    notes = []
    meta = store.read_state("meta")
    last = meta.get("last_backup")
    if last is None:
        notes.append("the raw log has never been backed up (run `prov backup`)")
    elif time.time() - last > BACKUP_MAX_AGE_DAYS * 86400:
        days = int((time.time() - last) // 86400)
        notes.append(f"last backup was {days} days ago (run `prov backup`)")
    drafts = meta.get("pending_drafts", 0)
    if drafts:
        notes.append(
            f"{drafts} decision draft(s) wait for you (run `prov confirm` in {HUMAN_SHELL})"
        )
    try:
        seen = meta.get("errors_seen", 0)
        size = store.errors_path.stat().st_size
        if size > seen:
            notes.append("hook errors were logged (run `prov status`)")
    except OSError:
        pass
    return "prov: " + "; ".join(notes) if notes else None


if __name__ == "__main__":
    main()
