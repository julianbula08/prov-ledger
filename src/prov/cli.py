"""Command line interface."""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import __version__, registry
from .store import HUMAN_SHELL, Store


def _project_here(store: Store, explicit: str | None = None) -> tuple[str, str]:
    projects = registry.load(store)
    if explicit:
        if explicit not in projects:
            raise SystemExit(f"unknown project {explicit!r}; known: {', '.join(projects) or '-'}")
        return explicit, projects[explicit]
    found = registry.find(store, os.getcwd())
    if not found:
        raise SystemExit("this directory is not in a registered project (run `prov init`)")
    return found


# ---- setup -------------------------------------------------------------------


def cmd_install(args) -> int:
    from . import install

    for msg in install.install(Store(), uninstall=args.cmd == "uninstall"):
        print(msg)
    return 0


def cmd_init(args) -> int:
    from . import install

    for msg in install.init_project(Store(), args.path, args.name, not args.no_claude_md):
        print(msg)
    return 0


def cmd_status(args) -> int:
    from .transcripts import claude_dir

    store = Store()
    try:
        projects = registry.load(store)
    except registry.RegistryError as exc:
        print(f"PROBLEM: {exc}\nNothing is being recorded until this file is fixed.")
        return 1
    print(f"data directory: {store.root}")
    try:
        settings = json.loads((claude_dir() / "settings.json").read_text())
        hooked = "prov-hook" in json.dumps(settings.get("hooks", {}))
    except (OSError, ValueError):
        hooked = False
    print(f"Claude Code hooks: {'installed' if hooked else 'NOT installed (run `prov install`)'}")
    here = registry.find(store, os.getcwd())
    print(f"projects: {', '.join(sorted(projects)) or 'none'}")
    if here:
        print(f"this directory: project {here[0]} (sessions here are recorded)")
    else:
        print("this directory: NOT registered. Sessions here are NOT recorded (run `prov init`).")

    counts: dict[str, int] = {}
    drafts = 0
    last_backup = None
    superseded = set()
    for e in store.entries():
        counts[e["type"]] = counts.get(e["type"], 0) + 1
        if e.get("supersedes"):
            superseded.add(e["supersedes"])
        if e["type"] == "backup":
            last_backup = e["ts"]
    for e in store.entries():
        if e["type"] == "decision_draft" and e["id"] not in superseded:
            drafts += 1
    total = sum(counts.values())
    sessions = {e["session"] for e in store.entries() if e["type"] == "session_start"}
    print(f"entries: {total} ({len(sessions)} sessions)")
    print(f"decision drafts waiting: {drafts}" + ("  -> prov confirm" if drafts else ""))
    print(f"last backup: {last_backup or 'never  -> prov backup'}")

    meta = store.read_state("meta")
    meta["pending_drafts"] = drafts
    from .store import fallback_errors_path

    lines, size = [], 0
    for path in (store.errors_path, fallback_errors_path()):
        try:
            lines += path.read_text().splitlines()
            size += path.stat().st_size if path == store.errors_path else 0
        except OSError:
            continue
    if lines:
        new = size > meta.get("errors_seen", 0)
        print(f"hook errors: {len(lines)} logged{' (new since last status)' if new else ''}")
        for line in lines[-5:]:
            print(f"  {line}")
        print(f"  full log: {store.errors_path}")
    else:
        print("hook errors: none")
    meta["errors_seen"] = size
    store.write_state("meta", meta)
    return 0


def cmd_sync(args) -> int:
    from . import transcripts

    stats = transcripts.sweep(Store(), backfill=not args.no_backfill)
    print(
        f"{stats['sessions']} session transcript(s) checked, {stats['chunks']} new chunk(s), "
        f"{stats['backfilled']} entries backfilled"
    )
    return 0


def cmd_verify(args) -> int:
    from .backup import check_against_last_commit, check_history
    from .verify import verify

    store = Store()
    rep = verify(store)
    rep.problems += check_against_last_commit(store) + check_history(store)
    for w in rep.warnings:
        print(f"warning: {w}")
    for p in rep.problems:
        print(f"PROBLEM: {p}")
    state = "OK" if rep.ok else "FAILED"
    print(
        f"{state}: {rep.entries} entries, {rep.objects} objects, "
        f"{rep.chunks} transcript chunks, {rep.anchors} commit anchors checked"
    )
    return 0 if rep.ok else 1


def _tree_for(store: Store, project: str, root: str, rev: str | None) -> str:
    from . import gitutil, snapshot

    if rev:
        return gitutil.text(root, "rev-parse", f"{rev}^{{tree}}")
    snapshot.observe(store, project, root, "manual", context="cli")
    return snapshot.read_state(store, project)["last_tree"]


def cmd_attr(args) -> int:
    from .attribution import LABELS, Attribution, share_text, total, tree_report

    store = Store()
    project, root = _project_here(store, args.project)
    tree = _tree_for(store, project, root, args.rev)
    attr = Attribution.load(store, project)
    files = tree_report(attr, root, tree, args.paths or None)
    if args.lines:
        for f in files:
            print(f"== {f['path']}")
            for n, (text, lab) in enumerate(zip(f["lines"], f["labels"], strict=False), 1):
                print(f"{n:5d} {lab:<12} {text}")
        return 0
    width = max([len(f["path"]) for f in files] + [4])
    print(f"{'file':<{width}}  {'verdict':<12} " + " ".join(f"{lab:>12}" for lab in LABELS))
    for f in files:
        cells = " ".join(f"{f['counts'].get(lab, 0):>12}" for lab in LABELS)
        print(f"{f['path']:<{width}}  {f['verdict']:<12} {cells}")
        if args.functions:
            for fn in f.get("functions", []):
                print(
                    f"    {fn['name']:<{width}} {fn['verdict']:<12} lines {fn['start']}-{fn['end']}"
                )
    print(f"total: {share_text(total(files))} (non-blank lines)")
    return 0


def cmd_ai_line(args) -> int:
    from . import githooks

    store = Store()
    project, root = _project_here(store, args.project)
    if args.rev:
        counts = githooks.commit_counts(store, project, root, args.rev)
    else:
        from . import snapshot

        snapshot.observe(store, project, root, "manual", context="cli")
        counts = githooks.staged_counts(store, project, root)
    print(f"{githooks.AI_KEY}: {githooks.ai_line(counts)}")
    return 0


def _context_here(store: Store, explicit: str | None = None) -> tuple[str | None, str | None]:
    """(project, session) for an entry made from this directory; both may be None."""
    from . import snapshot

    if explicit:
        project = _project_here(store, explicit)[0]
    else:
        found = registry.find(store, os.getcwd())
        project = found[0] if found else None
    session = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not session and project:
        session = snapshot.latest_session(store, project)
    return project, session


def cmd_draft_add(args) -> int:
    from . import decisions
    from .store import short

    store = Store()
    if args.json:
        raw = json.loads(sys.stdin.read() if args.json == "-" else args.json)
        items = raw if isinstance(raw, list) else [raw]
    else:
        items = [
            {
                "type": args.type,
                "title": args.title or "",
                "proposed_by": args.proposed_by,
                "decided_by": args.decided_by,
                "rationale": args.rationale or "",
                "alternatives": args.alt or [],
                "tags": args.tag or [],
                "links": [decisions.parse_link(x) for x in args.link or []],
            }
        ]
    project, session = _context_here(store, args.project)
    for raw in items:
        try:
            entry = decisions.add_draft(store, raw, project, session)
        except ValueError as exc:
            raise SystemExit(f"draft refused: {exc}") from exc
        print(f"draft {short(entry['id'])}: {entry['body']['title']}")
    print(f"Drafts count only after you confirm them: run `prov confirm` in {HUMAN_SHELL}.")
    return 0


def cmd_draft_list(args) -> int:
    from . import decisions
    from .store import short

    drafts = decisions.pending(Store())
    for d in drafts:
        b = d["body"]
        print(
            f"{short(d['id'])}  {d['ts'][:10]}  {b['type']:<9} "
            f"proposed:{b['proposed_by']:<6} decided:{b['decided_by']:<6} {b['title']}"
        )
    print(f"{len(drafts)} draft(s) waiting")
    return 0


def cmd_confirm(args) -> int:
    from . import decisions

    store = Store()
    reason = decisions.human_terminal()
    if reason:
        print(f"prov confirm refused: {reason}.", file=sys.stderr)
        print("Use `prov draft list` to see what is waiting.", file=sys.stderr)
        return 2
    if not decisions.pending(store):
        print("no drafts waiting")
        return 0
    stats = decisions.confirm_loop(store)
    print(
        f"\n{stats['confirmed']} confirmed, {stats['rejected']} rejected, "
        f"{stats['skipped']} left for later"
    )
    return 0


def cmd_note(args) -> int:
    from . import decisions
    from .store import short

    store = Store()
    project, session = _context_here(store, args.project)
    try:
        entry = decisions.add_evidence(
            store,
            kind=args.kind,
            summary=" ".join(args.summary),
            link=args.link,
            path=args.path,
            when=args.date,
            me=args.me or "",
            claude=args.claude or "",
            tags=args.tag or [],
            attach=args.attach,
            project=project,
            session=session if store_context_is_claude() else None,
        )
    except (ValueError, OSError) as exc:
        raise SystemExit(f"note refused: {exc}") from exc
    print(
        f"evidence {short(entry['id'])} logged ({entry['body']['kind']}, {entry['body']['date']})"
    )
    return 0


def store_context_is_claude() -> bool:
    from .store import invocation_context

    return invocation_context() == "claude-session"


def _summary(e: dict) -> str:
    b = e["body"]
    for key in ("title", "summary", "text", "subject", "command", "tool_name", "kind", "hook"):
        if b.get(key):
            extra = f" {b['file_path']}" if key == "tool_name" and b.get("file_path") else ""
            return str(b[key]).replace("\n", " ")[:80] + extra
    if e["type"] == "transition":
        return f"{b['actor']}: {len(b['files'])} file(s) ({b['cause']})"
    if e["type"] == "hours":
        return f"{b.get('id')} {b.get('hours')} h"
    return ""


def cmd_log(args) -> int:
    from .store import short

    store = Store()
    voided = store.voided()
    rows = [
        e
        for e in store.entries()
        if (not args.type or e["type"] in args.type)
        and (not args.project or e.get("project") == args.project)
        and (not args.session or (e.get("session") or "").startswith(args.session))
    ]
    for e in rows[-args.n :]:
        sup = " (supersedes " + short(e["supersedes"]) + ")" if e.get("supersedes") else ""
        void = voided.get(e["id"])
        if void:
            sup += "  VOIDED: " + " ".join(void["body"]["reason"].split())
        print(f"{short(e['id'])}  {e['ts'][:19]}  {e['type']:<16} {_summary(e)}{sup}")
    return 0


def cmd_backup(args) -> int:
    from . import backup

    for msg in backup.backup(
        Store(),
        remote=args.remote,
        create=args.create,
        push=not args.no_push,
        accept_changed_history=args.accept_changed_history,
    ):
        print(msg)
    return 0


def _parse_value(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return text


def cmd_amend(args) -> int:
    from . import backup
    from .store import invocation_context, short

    store = Store()
    changes = json.loads(args.json) if args.json else {}
    for item in args.set or []:
        key, sep, value = item.partition("=")
        if not sep:
            raise SystemExit(f"--set needs key=value, got {item!r}")
        changes[key] = _parse_value(value)
    if not changes:
        raise SystemExit("nothing to change (use --set key=value or --json)")
    try:
        entry = backup.amend(store, args.id, changes, invocation_context())
    except (KeyError, ValueError) as exc:
        raise SystemExit(f"amend refused: {exc}") from exc
    print(f"{short(entry['id'])} supersedes {short(entry['supersedes'])}; the original is kept")
    return 0


def cmd_void(args) -> int:
    from . import backup
    from .store import invocation_context, short

    store = Store()
    try:
        entry = backup.void(store, args.id, args.reason, invocation_context())
    except (KeyError, ValueError) as exc:
        raise SystemExit(f"void refused: {exc.args[0]}") from exc
    print(f"{short(entry['body']['entry_id'])} is voided ({short(entry['id'])}); "
          "the original and its history are kept")  # fmt: skip
    return 0


def cmd_cat(args) -> int:
    store = Store()
    try:
        sys.stdout.buffer.write(store.get_object(args.object))
    except OSError:
        matches = list(store.objects_dir.glob(f"{args.object[:2]}/{args.object[2:]}*"))
        if len(matches) != 1:
            raise SystemExit(f"no unique object {args.object!r}") from None
        sys.stdout.buffer.write(store.get_object(matches[0].parent.name + matches[0].name))
    return 0


def cmd_run(args) -> int:
    from . import runs

    store = Store()
    project, root = _project_here(store, args.project)
    cmd = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not cmd:
        raise SystemExit("usage: prov run [options] -- <command>")
    _, code = runs.run(
        store, project, root, cmd, seeds=args.seed, configs=args.config, outs=args.out,
        tags=args.tag,
    )  # fmt: skip
    return code


def cmd_record(args) -> int:
    from .store import short

    store = Store()
    body = json.loads(sys.stdin.read() if args.json == "-" else args.json)
    if not isinstance(body, dict):
        raise SystemExit("the body must be a JSON object")
    project, session = _context_here(store, args.project)
    entry = store.append(args.type, body, project=project, session=session)
    print(f"{args.type} {short(entry['id'])} recorded")
    return 0


def cmd_hours(args) -> int:
    from . import hours
    from .store import invocation_context, short

    store = Store()
    if args.hours_cmd == "init":
        created = hours.init_config(store)
        print(f"{'created' if created else 'already there'}: {hours.config_path(store)}")
    elif args.hours_cmd == "add":
        try:
            e = hours.add(store, args.id, args.hours, when=args.date, note=args.note or "",
                          context=invocation_context())  # fmt: skip
        except ValueError as exc:
            raise SystemExit(f"hours refused: {exc}") from exc
        print(f"logged {e['body']['hours']} h on {e['body']['id']} ({short(e['id'])})")
        for w in hours.summary(store)["warnings"]:
            print(f"warning: {w}")
    elif args.hours_cmd == "suggest":
        items = hours.suggestions(store)
        if not items:
            print("no session time without hours")
            return 0
        interactive = invocation_context() == "tty" and not args.list
        ids = ", ".join(hours.load_config(store)["items"])
        for s in items:
            line = (
                f"{s['date']}  {s['project']}: {s['hours']} h active in {s['sessions']} session(s)"
            )
            if not interactive:
                print(line)
                continue
            answer = input(f"{line}\n  ID [hours] to log, Enter to skip ({ids}): ").split()
            if not answer:
                continue
            try:
                amount = float(answer[1]) if len(answer) > 1 else s["hours"]
                hours.add(store, answer[0], amount, when=s["date"], context="tty",
                          source="suggestion",
                          covers={"date": s["date"], "project": s["project"]})  # fmt: skip
                print(f"  logged {amount} h on {answer[0]}")
            except ValueError as exc:
                print(f"  not logged: {exc}")
        if not interactive:
            print(f"Suggestions count for nothing until you log them: run this in {HUMAN_SHELL}.")
    else:
        from .reports import private

        print(private.hours_report(store))
    return 0


def _emit(text: str, out: str | None) -> int:
    if out:
        with open(out, "w", encoding="utf-8") as f:
            f.write(text if text.endswith("\n") else text + "\n")
        print(f"written: {out}")
    else:
        print(text)
    return 0


def release_text(store: Store, projects: list[str], rev: str) -> str:
    from . import gitutil, public
    from .attribution import Attribution, tree_report
    from .reports import release

    roots = registry.load(store)
    files: list[dict] = []
    shas: set[str] = set()
    for project in projects:
        root = roots[project]
        try:
            tree = gitutil.text(root, "rev-parse", f"{rev}^{{tree}}")
        except gitutil.GitError as exc:
            raise SystemExit(f"{project}: no revision {rev!r} to publish ({exc})") from exc
        files += tree_report(Attribution.load(store, project), root, tree)
        shas |= set(gitutil.text(root, "rev-list", rev).split())
    entries = [e for e in store.effective() if e.get("project") in projects]
    return release.render(public.build_view(entries, files, shas))


def cmd_report(args) -> int:
    from . import public
    from .reports import private

    store = Store()
    kind = args.kind
    if kind == "session":
        return _emit(private.session_report(store, args.ref), args.out)
    if kind == "run":
        return _emit(private.run_report(store, args.ref), args.out)
    if kind == "hours":
        return _emit(private.hours_report(store), args.out)
    if kind in ("slice", "appendix"):
        project = None if args.ref else _project_here(store, args.project)[0]
        fn = private.slice_report if kind == "slice" else private.appendix
        try:
            return _emit(fn(store, args.ref, project), args.out)
        except public.Leak as exc:
            print(f"{kind} report refused: {exc}", file=sys.stderr)
            return 3
    # release: the only public report
    projects = args.project_list or [_project_here(store, args.project)[0]]
    for name in projects:
        _project_here(store, name)
    try:
        text = release_text(store, projects, args.rev or "HEAD")
    except public.Leak as exc:
        print(f"release report refused: {exc}", file=sys.stderr)
        return 3
    if args.update:
        with open(args.update, encoding="utf-8") as f:
            readme = f.read()
        a, b = readme.find(public.PUBLIC_MARK), readme.find(public.PUBLIC_END)
        if a >= 0 and b > a:
            readme = readme[:a] + text.strip() + readme[b + len(public.PUBLIC_END) :]
        else:
            readme = readme.rstrip("\n") + "\n\n" + text.strip() + "\n"
        with open(args.update, "w", encoding="utf-8") as f:
            f.write(readme)
        print(f"updated the generated section in {args.update}")
        return 0
    return _emit(text, args.out)


def cmd_githook(args) -> int:
    from . import githooks

    try:
        githooks.dispatch(Store(), args.name, args.args)
    except Exception as exc:  # noqa: BLE001 - a git hook must never break a commit
        Store().log_error(f"githook:{args.name}", repr(exc))
    return 0


# ---- parser ------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="prov", description="Provenance and research ledger")
    p.add_argument("--version", action="version", version=f"prov {__version__}")
    sub = p.add_subparsers(dest="cmd", metavar="<command>")

    s = sub.add_parser("install", help="add prov's hooks to Claude Code (user settings)")
    s.set_defaults(func=cmd_install)
    s = sub.add_parser("uninstall", help="remove prov's hooks from Claude Code")
    s.set_defaults(func=cmd_install)

    s = sub.add_parser("init", help="register a git repository as a recorded project")
    s.add_argument("path", nargs="?", default=".")
    s.add_argument("--name")
    s.add_argument("--no-claude-md", action="store_true", help="do not touch CLAUDE.md")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("status", help="what is recorded, what needs attention")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("sync", help="copy any transcripts the hooks missed")
    s.add_argument("--no-backfill", action="store_true")
    s.set_defaults(func=cmd_sync)

    s = sub.add_parser("verify", help="check the integrity of the raw log")
    s.set_defaults(func=cmd_verify)

    s = sub.add_parser("attr", help="who wrote which lines (working tree or --rev)")
    s.add_argument("paths", nargs="*")
    s.add_argument("--rev")
    s.add_argument("--project")
    s.add_argument("--functions", action="store_true", help="also list Python functions")
    s.add_argument("--lines", action="store_true", help="print every line with its label")
    s.set_defaults(func=cmd_attr)

    s = sub.add_parser("ai-line", help="one-line AI-use summary for staged changes or --rev")
    s.add_argument("--rev")
    s.add_argument("--project")
    s.set_defaults(func=cmd_ai_line)

    s = sub.add_parser("draft", help="decision drafts: add, list")
    dsub = s.add_subparsers(dest="draft_cmd", metavar="<add|list>", required=True)
    a = dsub.add_parser("add", help="draft a decision-log entry (counts only once confirmed)")
    a.add_argument(
        "--type", default="decision", choices=["idea", "decision", "rejection", "change"]
    )
    a.add_argument("--title")
    a.add_argument("--proposed-by", default="claude", choices=["me", "claude", "both"])
    a.add_argument("--decided-by", default="me", choices=["me", "claude", "both", "open"])
    a.add_argument("--rationale")
    a.add_argument("--alt", action="append", help="a rejected alternative (repeatable)")
    a.add_argument("--tag", action="append")
    a.add_argument("--link", action="append", help="kind:ref, e.g. commit:abc123 or a URL")
    a.add_argument("--project")
    a.add_argument("--json", help="one object or a list of objects; `-` reads stdin")
    a.set_defaults(func=cmd_draft_add)
    a = dsub.add_parser("list", help="drafts waiting for confirmation")
    a.set_defaults(func=cmd_draft_list)

    s = sub.add_parser(
        "confirm",
        help="confirm, edit or reject decision drafts (Linux or WSL terminal, not Claude Code)",
    )
    s.set_defaults(func=cmd_confirm)

    s = sub.add_parser("note", help="log a claude.ai chat, a note or a derivation as evidence")
    s.add_argument("summary", nargs="+")
    s.add_argument("--kind", default="note", choices=["chat", "note", "derivation", "other"])
    s.add_argument("--link", help="URL, e.g. of the claude.ai chat")
    s.add_argument("--path", help="file (note, scan, Excalidraw); its hash is recorded")
    s.add_argument("--attach", action="store_true", help="also copy the file into the raw log")
    s.add_argument("--date", help="YYYY-MM-DD (default: today)")
    s.add_argument("--me", help="what I contributed")
    s.add_argument("--claude", help="what Claude contributed")
    s.add_argument("--tag", action="append")
    s.add_argument("--project")
    s.set_defaults(func=cmd_note)

    s = sub.add_parser("log", help="list recent entries")
    s.add_argument("-n", type=int, default=20)
    s.add_argument("--type", action="append")
    s.add_argument("--project")
    s.add_argument("--session")
    s.set_defaults(func=cmd_log)

    s = sub.add_parser("backup", help="commit the raw log and push it to its private remote")
    s.add_argument("--remote", help="git URL of an existing private repository")
    s.add_argument("--create", metavar="NAME", help="create a private GitHub repository via gh")
    s.add_argument("--no-push", action="store_true")
    s.add_argument("--accept-changed-history", action="store_true",
                   help="back up although already backed-up entries have changed")  # fmt: skip
    s.set_defaults(func=cmd_backup)

    s = sub.add_parser("amend", help="correct an entry with a new one that supersedes it")
    s.add_argument("id")
    s.add_argument("--set", action="append", metavar="KEY=VALUE")
    s.add_argument("--json")
    s.set_defaults(func=cmd_amend)

    s = sub.add_parser(
        "void",
        help="cancel a wrong entry; it stays in the log but no longer counts",
        description="Cancel a wrong entry. The entry and its amends stay in the log, marked "
        "VOIDED in `prov log`, and no longer count in totals and reports. This cannot be "
        f"undone. Hours and decisions can only be voided in {HUMAN_SHELL}.",
    )
    s.add_argument("id", help="id of the entry (any version of an amended entry)")
    s.add_argument("--reason", required=True, help="why the entry is wrong")
    s.set_defaults(func=cmd_void)

    s = sub.add_parser("cat", help="print a stored object (e.g. the diff of a dirty run)")
    s.add_argument("object")
    s.set_defaults(func=cmd_cat)

    s = sub.add_parser("run", help="run a command and record what produced its results")
    s.add_argument("--seed", action="append", help="N or name=N (repeatable)")
    s.add_argument("--config", action="append", help="config file to hash and store")
    s.add_argument("--out", action="append", help="output file or glob to hash")
    s.add_argument("--tag", action="append")
    s.add_argument("--project")
    s.add_argument("command", nargs=argparse.REMAINDER)
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("record", help="log a loop_iteration or review entry (for other tools)")
    s.add_argument("type", choices=["loop_iteration", "review"])
    s.add_argument("--json", required=True, help="JSON object; `-` reads stdin")
    s.add_argument("--project")
    s.set_defaults(func=cmd_record)

    s = sub.add_parser("hours", help="hours: init, add, suggest, report")
    hsub = s.add_subparsers(dest="hours_cmd", metavar="<init|add|suggest|report>", required=True)
    hsub.add_parser("init", help="create the hours plan file")
    a = hsub.add_parser("add", help="log hours on an ID")
    a.add_argument("id")
    a.add_argument("hours", type=float)
    a.add_argument("--date")
    a.add_argument("--note")
    a = hsub.add_parser("suggest", help="propose hours from session times; you confirm each")
    a.add_argument("--list", action="store_true", help="only show the suggestions")
    hsub.add_parser("report", help="burn vs. plan and the limit")
    s.set_defaults(func=cmd_hours)

    s = sub.add_parser("report", help="Markdown reports")
    s.add_argument("kind", choices=["session", "run", "slice", "appendix", "release", "hours"])
    s.add_argument("ref", nargs="?", help="session id, run id or slice name")
    s.add_argument("--project")
    s.add_argument("--projects", dest="project_list", nargs="+", help="release: several projects")
    s.add_argument("--rev", help="release: revision to publish (default HEAD)")
    s.add_argument("--update", metavar="README", help="release: replace the generated section")
    s.add_argument("-o", "--out")
    s.set_defaults(func=cmd_report)

    s = sub.add_parser("githook", help=argparse.SUPPRESS)
    s.add_argument("name")
    s.add_argument("args", nargs=argparse.REMAINDER)
    s.set_defaults(func=cmd_githook)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    try:
        return int(args.func(args) or 0)
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
