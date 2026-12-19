# prov

A local provenance and research ledger for work done with Claude Code. It is meant for people who have to show, or simply want to know, which part of a project is theirs and which part the AI wrote: for a thesis, a paper, or their own records.

`prov` records Claude Code sessions, attributes every line of code to you, Claude or both, keeps a decision log that only counts what you confirmed, records experiment runs, tracks hours, and produces private and public reports.

The raw log is append-only and hash-chained. It lives outside your code repositories, in `~/.local/share/prov/`, and `prov` does not send it anywhere unless you set up a backup to a git remote of your own. It contains your prompts and transcripts as they are, including any secrets in them, so that remote must be private.

## Status

Version 1.0.0. The code was written with Claude Fable 5.2 in Claude Code; Claude Opus 5.5 prepared this public version. The development history is private, so this repository contains only the source.

The attribution is careful but not perfect. Read [What it cannot detect](#what-it-cannot-detect) before you rely on the figures.

## Install

Requirements: Linux or WSL2, Python 3.12 or newer, git, [uv](https://docs.astral.sh/uv/), Claude Code. No other dependencies.

`prov` is not on PyPI. **Do not run `pip install prov`**: that installs an unrelated W3C provenance library, which also uses the import name `prov`. Install from a clone instead:

```bash
git clone https://github.com/julianbula08/prov-ledger.git
cd prov-ledger
uv tool install .
prov install
```

If the shell does not find `prov`, run `uv tool update-shell` and open a new terminal. On Windows, run every `prov` command inside WSL, not in PowerShell or cmd.

`prov install` changes your Claude Code user settings:

- It adds hooks to `~/.claude/settings.json`. The previous file is kept next to it.
- It raises Claude Code's transcript retention to 3650 days.
- It installs the `/prov-decisions` skill in `~/.claude/skills/`.
- It creates the data directory with two files for you to edit: `config/hours.toml` and `config/slices.toml`.

The hooks take effect in new Claude Code sessions.

To remove it, run `prov uninstall` and then `uv tool uninstall prov`. The first command removes the hooks from Claude Code. Your log, the skill, the retention setting, the git hooks in registered projects and the section in their `CLAUDE.md` stay; delete them by hand if you want to.

## Register a project

**Only sessions inside a registered project are recorded.** Register a repository before you first use Claude Code in it:

```bash
cd ~/code/my-project && prov init
```

This records a baseline (existing files count as `pre-ledger`), installs git hooks, and adds a short section to `CLAUDE.md` (leave that out with `--no-claude-md`). `prov status` tells you whether the current directory is recorded.

## Daily workflow

| When | Command |
|---|---|
| Working with Claude Code | nothing; hooks record prompts, tool calls, file changes and transcripts |
| End of a session | type `/prov-decisions` in Claude Code; Claude drafts decision entries |
| Afterwards, in a terminal, outside Claude Code | `prov confirm` (one key per draft: `y` confirm, `n` reject, `e` edit, `p`/`d` change who proposed/decided, `u` public, `s` skip) |
| A claude.ai chat, a note, a derivation on paper | `prov note --kind chat --link <url> --me "…" --claude "…" "summary"` |
| An experiment | `prov run --seed 3 --out "results/*.json" --tag paper -- uv run python exp.py` |
| Hours, in a terminal, outside Claude Code | `prov hours add reading 1.5 --note "…"` or `prov hours suggest` |
| A wrong entry, in a terminal, outside Claude Code | `prov amend <id> --set hours=2` to correct it, `prov void <id> --reason "…"` to cancel it |
| Weekly | `prov backup`, the first time with `--remote <url>` of an existing private repository (you are reminded at session start after 7 days) |
| Any time | `prov status`, `prov log`, `prov attr`, `prov verify` |

Commits made in a registered project get two trailers automatically:

```
AI-Use: 120 lines: 77% Claude, 19% me, 4% mixed
Prov-Id: 1a1dc70a915cb95de4d
```

`prov ai-line` prints the same line for the staged changes, `prov ai-line --rev <commit>` for a commit.

Confirming decisions and logging hours are for you, not for Claude: both refuse to run inside Claude Code.

The hours plan is `~/.local/share/prov/config/hours.toml`. The IDs, the limit of 500 hours and the deadline 2030-12-31 in it are examples; replace them with your own.

## Reports

All reports are Markdown. Add `-o file.md` to write a file.

| Command | Content | Audience |
|---|---|---|
| `prov report session [id]` | prompts, tool calls, file changes, commits of one session | private |
| `prov report run [id]` | everything recorded for one experiment run, with the reproduce command | private |
| `prov report slice <name>` | your share vs. Claude's at line and function level, decisions by origin, review trail, evidence | private |
| `prov report appendix <name>` | AI-use appendix for the paper | for a paper |
| `prov report hours` | burn vs. plan, the hour limit, margin warnings | private |
| `prov report release --update README.md` | "How this was built" section and results → commits | **public** |

A slice is defined in `~/.local/share/prov/config/slices.toml` (projects, paths, functions, tags, period); the file contains a commented example. Without a slice name, `slice` and `appendix` cover the project of the current directory.

Only `release` is meant for publication. It is built from an allowlist of field shapes (numbers, dates, hashes, repository-relative paths, tags) and scrubbed; decision texts appear only if you marked them public in `prov confirm`. If anything suspicious remains, the command refuses to produce output.

## What the labels mean

| Label | Meaning |
|---|---|
| claude | written by a Claude Code tool call (Edit, Write, or a shell command Claude ran) |
| human | written while no Claude turn was running, and the record of that moment is complete |
| mixed | a line one of you wrote and the other then changed |
| unattributed | changed during a Claude turn but outside any tool call; could be either |
| unrecorded | arrived without a record (git operations, another machine, lost state) |
| pre-ledger | existed when the project was registered |

`human` is the only label that makes a claim for you, so it needs positive evidence. A new line is `human` only if all of this holds:

- no Claude turn or tool call was running and git was not moving code;
- the snapshot before it succeeded and the tracking state was intact;
- the previous version of the file was stored (not too large, not ignored), and a new file was written after the previous snapshot;
- the line, ignoring whitespace, was never recorded in that file with another label, and it is not part of a block of three or more lines recorded anywhere in the project with another label;
- no commit the tool did not record, and no stash, already contains the line in that file;
- it is not part of a block of changes that replaces lines of Claude's (then it is `mixed`).

Everything else is `unattributed`, `unrecorded` or `mixed`. The price is that your share is a lower bound: some lines you did write are not counted as yours.

## What it cannot detect

The tool errs against you on purpose, but not everywhere. Both directions are listed.

### Where code that is not yours can still count as yours

- **Pasted or retyped code.** Code you copy or retype from a claude.ai chat counts as yours. Log the chat with `prov note --kind chat`.
- **Patches and copies without a trace.** `git apply` of a patch whose content is in no commit of the repository cannot be told apart from typing. Content of commits the tool did not record (fetched, made elsewhere, made before registration) and of stashes is recognised line by line, but only for the same path: `git show other:a.py > b.py` is not recognised. At most 400 file versions from such commits are read per check, newest first; content that only older ones contain is not recognised.
- **Copies from places snapshots do not store.** A file *moved* into the tree from an ignored directory, from outside the repository or out of a file over 512 KB is `unrecorded` (its modification time is older than the last snapshot). A *copy* (`cp`, copy and paste) gets a new time and counts as yours, and so does a moved file that you save or `touch` before the next snapshot (for example move it in, change a line, commit).
- **Small or interrupted copies.** One or two lines of Claude's copied into another file count as yours. So do the lines of a larger block if you break it up while copying (a line of your own after every two, one variable renamed throughout) or if a file is renamed and most of it rewritten in the same step.
- **Foreign code that looks like yours.** If code brought in by git contains three or more lines in a row that you once wrote in the same file (in any order, ignoring whitespace, for example `else:` / `pass` / `return None`), they count as yours.
- **Identical file versions.** Labels belong to file contents, and a version that was recorded once keeps its labels. If Claude writes a file byte for byte identical to one you wrote (a copy, a two-line `__init__.py`), or deletes lines of yours and later restores the file exactly, those lines count as yours.
- **Background processes.** A process Claude started that keeps writing files after the turn has ended counts as yours. While the turn runs it is `unattributed`.
- **A silent session.** If a Claude session produces no event at all for 30 minutes (no tool call, no prompt), changes after that count as yours. A tool call without a result is forgotten after 6 hours, or when its session ends.
- **Sessions started elsewhere.** A Claude session started outside a registered project is recorded only where it edits a project file with Edit or Write. Changes it makes through shell commands are not seen and count as yours.
- **A busy lock.** If every hook of a short Claude turn waits more than 1 s for the project lock (another `prov` command is running a slow snapshot), the turn leaves no trace and its changes count as yours. Each missed hook is listed by `prov status`.
- **Worktrees.** Linked git worktrees are not tracked.

### Where your share is understated

- **Identical lines.** A line that, ignoring whitespace, equals one Claude (or an unknown source) wrote earlier in the same file keeps that label, even if you typed it. This is what keeps Claude's lines Claude's across rebase, merge, cherry-pick, stash, reset and reformatting. It costs you trivial lines such as `return x`. The same holds for a line that a commit the tool did not record (including commits from before registration) added to the same file.
- **Rewriting Claude's code.** Every new line in a block of changes that replaces lines of Claude's is `mixed`, also a line you added from scratch in the middle of it.
- **Edits during a tool call** count as Claude's (for Edit and Write only in the named file; other files changed in that moment are `unattributed`). If a tool call is interrupted and never reports a result, this lasts until the turn stops.
- **Edits next to a git operation.** Hand edits made between a merge, rebase, pull, reset, checkout or stash and the next snapshot are `unrecorded`. A snapshot happens at every commit, every Claude Code event and every `prov attr`, so commit before you switch branches or pull. A shell command of Claude's that both writes code and moves HEAD is `unrecorded` too.
- **Merges of your own work.** When git merges two versions of a file, a single line of yours coming from the other side is `unrecorded`; blocks of three or more recorded lines keep their label.
- **Large and ignored files.** Files over 512 KB, untracked files over 2 MB and ignored files are not stored. When such a file becomes visible (trimmed, un-ignored), its lines are `unrecorded`, whoever wrote them. With more than 5000 ignored paths, every newly added file is `unrecorded`.
- **Old files.** A new file whose modification time is older than the previous snapshot (restored from a backup, unpacked from an archive) is `unrecorded`.
- **Missed snapshots.** If a snapshot takes longer than 2 s inside a hook (very many new files) or the hook is stopped, it is skipped and logged; `prov status` shows this. Everything that changed until the next successful snapshot is `unattributed`. If more than 200 files change by hand between two snapshots, or git cannot be asked about unrecorded commits, new lines are `unrecorded`.
- **Unregistered or unhooked work.** Work on another machine and commits made with the git hooks disabled are `unrecorded`.
- Function-level figures exist for Python only.

### The record itself

- **`prov` runs as you, and so does Claude Code.** The checks that keep Claude from confirming decisions, amending or voiding entries or logging hours stop mistakes. They are not a security boundary: a shell command can bypass them (for example by unsetting Claude's environment variables), and anything with your user account can write to the log, the spool or the files under `state/` directly. What exists instead is a trace: every shell command Claude runs in a registered project is recorded, and `prov verify` lists those that mention a human-only action. That search is a simple text match; it can be evaded and it produces false alarms.
- **Evidence entries** (`prov note`) can be amended or voided without a terminal; decisions and hours cannot.
- **Changes while recording.** The hash chain detects changes to entries that are followed by others. Entries newer than the last anchor (the last recorded commit in any project, or the last backup) can be removed or replaced without detection.
- **A complete rewrite.** Detected through the anchors: `prov verify` checks that every commit note still points into the log and that no backup commit changed earlier lines, and `prov backup` refuses to back up a log that no longer matches its last backup. `prov verify` does not notice a deleted commit note, a project registered under a wrong path (it then checks no anchors for it), or a backup repository whose history was rewritten and force-pushed. If you back up to a hosting service such as GitHub, the strongest evidence is the push history there, which you do not control after the fact. Back up often.
- **Not in the chain:** `config/hours.toml`, `config/slices.toml` and `config/projects.toml` (they are in the backup history), and the files under `state/`. `state/` holds which Claude turns and tool calls are open and what the last snapshot could not see; these decide the actor of the next change and are not verifiable afterwards. The attribution cache in `state/` is used only for the `AI-Use:` commit trailer; the commit entry in the log and the git note are computed from the log itself, so they are the figures to trust if a trailer disagrees. Because of that, a commit takes longer as the log grows.
- **Commit trailers.** `--amend`, also with `-m` or `-F`, and `-C`/`-c` are told apart by reading the git command line from `/proc`. Through a git alias, or on a system without `/proc`, `--amend -m` is not recognised and the `AI-Use:` trailer then covers only what the amend added; the git note and the log entry are right. Merge commits get trailers but no note and no log entry. A line in your message that starts exactly like one of prov's trailers and then continues (`AI-Use: no line changes were needed in …`) loses that beginning.
- **Speed.** Every commit replays the whole log: about 1 s per 500 recorded file changes on a laptop (2.7 s at 2500), and a rebase pays that for each commit. The check against unrecorded commits may take up to 5 s in a very large history, longer than a Claude Code hook may run (4 s); the hook is then stopped and the change becomes `unattributed`.
- **Pruned snapshots.** If the objects of the last snapshot are pruned from the repository (`refs/prov/last` deleted, then `git prune`), snapshots can fail until the files change or `.git/prov-index` is deleted. `prov status` shows the errors.
- **A damaged `projects.toml`** stops recording. This is written to the error log and shown by `prov status`, but not inside the running Claude session.
- **`prov run`.** The stored patch of uncommitted changes leaves out untracked files over 2 MB without warning, and the printed reproduce command assumes a fresh checkout.
- **Secrets.** The raw log stores prompts and transcripts as they are. Keep the backup repository private.

What the public report publishes on purpose: run tags, seeds given on the command line, names of output files given with `--out`, paths and Python names in the published revision, model names, and decision texts you marked public. Choose those with that in mind. The scrubber is a second layer for free text; it removes many formats of paths, names, addresses and secrets, but not all of them, it cannot recognise a private fact written in plain words, and it sometimes blanks harmless text (for example `max_tokens=4096` or a word equal to your login name). The leak test covers strings; it does not check that numbers (hours, counts) stay private. Read the release section before you publish it.

## Integrity

```bash
prov verify
```

checks the hash chain, every stored object, every transcript chunk, the commit anchors in every registered project, and the whole backup history. It also rebuilds attribution from the log and drops the cache if it disagrees. Nothing in `prov` edits or deletes an entry. `prov amend <id> --set key=value` writes a new entry that supersedes the old one; recorded facts (prompts, tool calls, file changes, commits, runs) cannot be amended at all, and decisions and hours only by you in a terminal. `prov void <id> --reason "…"` cancels a wrong entry under the same rules: it writes a void event with the time and the reason, and the entry no longer counts in totals and reports. The entry and all its amends stay in the log, and `prov log` shows them as `VOIDED` with the reason. `<id>` may be any version of an amended entry. A void cannot be undone.

## For other tools

`prov record loop_iteration --json '{…}'` and `prov record review --json '{…}'` append entries of those types, so a loop runner or verifier can log into the same ledger. `PROV_RUN_ID` is set for commands started by `prov run`.

## Development

```bash
uv run pytest
```

```bash
uv run ruff check . && uv run ruff format --check .
```

The tests take one to two minutes. Comments and tests refer to the original requirements by number:

| | Requirement | | Requirement |
|---|---|---|---|
| R1 | automatic capture through hooks | R7 | reports |
| R2 | attribution of code | R8 | private log, public reports without leaks, backup |
| R3 | decision log | R9 | integrity of the log |
| R4 | manual evidence | R10 | several projects |
| R5 | experiment runs | R11 | entry types for other tools |
| R6 | hours | | |

## License

MIT, see [LICENSE](LICENSE).
