"""`prov run -- <command>`: record what produced a result (R5)."""

from __future__ import annotations

import glob
import hashlib
import os
import platform
import re
import shlex
import subprocess
import sys
import time

from . import gitutil
from .store import Store, invocation_context, new_id, short

_SEED_FLAG = re.compile(r"^--?([A-Za-z0-9_-]*seed[A-Za-z0-9_-]*)(?:=(.*))?$", re.I)
_SEED_KV = re.compile(r"^([A-Za-z0-9_.]*seed[A-Za-z0-9_.]*)=(.+)$", re.I)
_SKIP_PARTS = {"__pycache__", ".venv", ".git", ".pytest_cache", ".ruff_cache", "node_modules"}
MAX_AUTO_OUTPUTS = 200


def detect_seeds(cmd: list[str], env: dict[str, str], explicit: list[str]) -> dict[str, str]:
    seeds: dict[str, str] = {}
    for key, value in env.items():
        if "SEED" in key.upper() and value:
            seeds[f"env:{key}"] = value
    i = 0
    while i < len(cmd):
        m = _SEED_FLAG.match(cmd[i])
        kv = _SEED_KV.match(cmd[i])
        if m:
            value = m.group(2)
            if value is None and i + 1 < len(cmd):
                value = cmd[i + 1]
                i += 1
            if value is not None:
                seeds[m.group(1).lstrip("-")] = value
        elif kv:
            seeds[kv.group(1)] = kv.group(2)
        i += 1
    for item in explicit:
        name, sep, value = item.partition("=")
        seeds[f"declared:{name if sep else 'seed'}"] = value if sep else item
    return seeds


def seed_conflicts(seeds: dict[str, str]) -> list[str]:
    """Seeds declared with --seed that differ from what the command line itself says."""
    out = []
    for key, value in seeds.items():
        name = key.removeprefix("declared:")
        if key.startswith("declared:") and name in seeds and seeds[name] != value:
            out.append(f"--seed says {name}={value} but the command uses {name}={seeds[name]}")
    return out


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def environment(store: Store, root: str) -> dict:
    env: dict = {
        "prov_python": sys.version.split()[0],
        "platform": platform.platform(),
        "python": None,
        "uv_lock_sha256": None,
        "packages_obj": None,
    }
    lock = os.path.join(root, "uv.lock")
    if os.path.exists(lock):
        env["uv_lock_sha256"] = sha256_file(lock)
    for cmd in (["uv", "run", "--no-sync", "python", "-V"], ["python3", "-V"]):
        try:
            out = subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=20)
            if out.returncode == 0:
                env["python"] = (out.stdout or out.stderr).strip()
                break
        except (OSError, subprocess.TimeoutExpired):
            continue
    for cmd in (["uv", "pip", "freeze"], [sys.executable, "-m", "pip", "freeze"]):
        try:
            out = subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=30)
            if out.returncode == 0:
                env["packages_obj"] = store.put_object(out.stdout.encode())
                env["packages"] = len(out.stdout.splitlines())
                break
        except (OSError, subprocess.TimeoutExpired):
            continue
    return env


def _changed_candidates(root: str) -> dict[str, tuple[float, int]]:
    """Modified and untracked (not ignored) files with mtime and size."""
    out = gitutil.run(root, "ls-files", "-z", "-m", "-o", "--exclude-standard", check=False)
    found = {}
    for raw in out.split(b"\0"):
        if not raw:
            continue
        rel = raw.decode(errors="surrogateescape")
        if _SKIP_PARTS & set(rel.split("/")) or rel.endswith(".pyc"):
            continue
        try:
            st = os.stat(os.path.join(root, rel))
        except OSError:
            continue
        found[rel] = (st.st_mtime, st.st_size)
    return found


def dirty_state(store: Store, root: str) -> tuple[bool, str | None, list[str]]:
    """Whether the tree differs from HEAD, and a patch that recreates it from HEAD.

    The patch is the difference between HEAD and a snapshot of the working tree, so
    it includes untracked (not ignored) files, which `git diff HEAD` would miss.
    """
    from .snapshot import snapshot_tree

    status = gitutil.text(root, "status", "--porcelain", check=False)
    if not status:
        return False, None, []
    head = gitutil.head(root)
    base = gitutil.text(root, "rev-parse", "HEAD^{tree}") if head else gitutil.EMPTY_TREE
    patch = gitutil.run(root, "diff", "--binary", base, snapshot_tree(root), check=False)
    untracked = gitutil.text(root, "ls-files", "-o", "--exclude-standard", check=False).splitlines()
    return True, store.put_object(patch), untracked


def repro_command(
    root: str,
    cwd: str,
    commit: str | None,
    cmd: list[str],
    patch_obj: str | None = None,
    seeds: dict[str, str] | None = None,
) -> str:
    parts = [f"cd {shlex.quote(root)}"]
    if commit:
        parts.append(f"git checkout {commit}")
    if patch_obj:
        parts.append(f"prov cat {patch_obj} | git apply")
    if os.path.exists(os.path.join(root, "uv.lock")):
        parts.append("uv sync --frozen")
    rel = os.path.relpath(cwd, root)
    if rel != ".":
        parts.append(f"cd {shlex.quote(rel)}")
    env = [
        f"{k.removeprefix('env:')}={shlex.quote(v)}"
        for k, v in sorted((seeds or {}).items())
        if k.startswith("env:")
    ]
    parts.append(" ".join([*env, shlex.join(cmd)]))
    return " && ".join(parts)


def run(
    store: Store,
    project: str,
    root: str,
    cmd: list[str],
    *,
    seeds: list[str] | None = None,
    configs: list[str] | None = None,
    outs: list[str] | None = None,
    tags: list[str] | None = None,
    err=None,
) -> tuple[dict, int]:
    err = err or sys.stderr
    cwd = os.getcwd()
    run_id = new_id()
    commit = gitutil.head(root)
    dirty, patch_obj, untracked = dirty_state(store, root)
    if dirty:
        bar = "!" * 72
        print(
            f"{bar}\n!! prov run: the working tree has UNCOMMITTED CHANGES.\n"
            f"!! This result cannot be reproduced from commit {(commit or 'none')[:12]} alone.\n"
            f"!! The difference (including untracked files) is stored with the run;\n"
            f"!! commit first for a clean record.\n"
            f"{bar}",
            file=err,
        )
    config_info = []
    for path in configs or []:
        with open(path, "rb") as f:
            data = f.read()
        config_info.append(
            {
                "path": os.path.relpath(os.path.realpath(path), root),
                "sha256": hashlib.sha256(data).hexdigest(),
                "content_obj": store.put_object(data),
            }
        )
    seed_info = detect_seeds(cmd, dict(os.environ), seeds or [])
    env_info = environment(store, root)
    before = _changed_candidates(root)
    child_env = {**os.environ, "PROV_RUN_ID": run_id}
    started = time.time()
    try:
        proc = subprocess.Popen(cmd, env=child_env)
    except OSError as exc:
        raise SystemExit(f"prov run: cannot start {cmd[0]!r}: {exc}") from exc
    while True:
        try:
            exit_code = proc.wait()
            break
        except KeyboardInterrupt:
            continue  # the child received the same signal; wait for it to finish
    ended = time.time()

    outputs: dict[str, dict] = {}
    for pattern in outs or []:
        for path in sorted(glob.glob(pattern, recursive=True)):
            if os.path.isfile(path):
                rel = os.path.relpath(os.path.realpath(path), root)
                outputs[rel] = {"path": rel, "declared": True}
    after = _changed_candidates(root)
    auto = [rel for rel, sig in after.items() if before.get(rel) != sig and rel not in outputs]
    for rel in sorted(auto)[:MAX_AUTO_OUTPUTS]:
        outputs[rel] = {"path": rel, "declared": False}
    for rel, info in outputs.items():
        full = os.path.join(root, rel)
        try:
            info["sha256"] = sha256_file(full)
            info["size"] = os.path.getsize(full)
        except OSError:
            info["sha256"] = None
    body = {
        "command": cmd,
        "cwd": cwd,
        "commit": commit,
        "branch": gitutil.branch(root),
        "dirty": dirty,
        "dirty_patch_obj": patch_obj,
        "untracked": untracked[:200],
        "seeds": seed_info,
        "configs": config_info,
        "env": env_info,
        "started": started,
        "duration_s": round(ended - started, 3),
        "exit_code": exit_code,
        "outputs": [o for o in outputs.values() if o.get("sha256")],
        "tags": tags or [],
        "repro": repro_command(root, cwd, commit, cmd, patch_obj, seed_info),
    }
    entry = store.append(
        "run",
        body,
        project=project,
        session=os.environ.get("CLAUDE_CODE_SESSION_ID"),
        context=invocation_context(),
        entry_id=run_id,
    )
    print(f"\nprov run {short(run_id)}: exit {exit_code}, {body['duration_s']} s, "
          f"{len(body['outputs'])} output file(s) hashed", file=err)  # fmt: skip
    if not seed_info:
        print("prov run: no seed found (pass --seed N if the command uses randomness)", file=err)
    for conflict in seed_conflicts(seed_info):
        print(f"prov run: WARNING: {conflict}. --seed only records; it is not passed on.",
              file=err)  # fmt: skip
    print(f"reproduce with:\n  {body['repro']}", file=err)
    return entry, exit_code
