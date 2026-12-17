"""Thin wrappers around the git command line."""

from __future__ import annotations

import os
import subprocess

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

# Git exports these inside its own hooks; they would redirect our commands.
_SCRUB = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_OBJECT_DIRECTORY")


class GitError(Exception):
    pass


def env(extra: dict[str, str] | None = None) -> dict[str, str]:
    e = {k: v for k, v in os.environ.items() if k not in _SCRUB}
    e["GIT_OPTIONAL_LOCKS"] = "0"
    e["LC_ALL"] = "C"
    if extra:
        e.update(extra)
    return e


def run(
    root: str,
    *args: str,
    extra_env: dict[str, str] | None = None,
    stdin: bytes | None = None,
    timeout: float = 10.0,
    check: bool = True,
) -> bytes:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            input=stdin,
            capture_output=True,
            env=env(extra_env),
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"git {args[0]}: {exc}") from exc
    if check and proc.returncode != 0:
        msg = proc.stderr.decode(errors="replace").strip()
        raise GitError(f"git {' '.join(args[:2])} failed: {msg}")
    return proc.stdout


def text(root: str, *args: str, **kw) -> str:
    return run(root, *args, **kw).decode(errors="replace").strip()


def toplevel(path: str) -> str | None:
    try:
        return text(path, "rev-parse", "--show-toplevel")
    except GitError:
        return None


def git_dir(root: str) -> str:
    return text(root, "rev-parse", "--absolute-git-dir")


def head(root: str) -> str | None:
    try:
        return text(root, "rev-parse", "--verify", "-q", "HEAD")
    except GitError:
        return None


def branch(root: str) -> str | None:
    try:
        return text(root, "symbolic-ref", "--short", "-q", "HEAD") or None
    except GitError:
        return None


def ls_tree(root: str, tree: str) -> dict[str, str]:
    """{path: blob sha} for all regular files and symlinks in a tree."""
    out = run(root, "ls-tree", "-r", "-z", tree)
    listing = {}
    for rec in out.split(b"\0"):
        if not rec:
            continue
        meta, path = rec.split(b"\t", 1)
        mode, kind, sha = meta.decode().split()
        if kind == "blob":
            listing[path.decode(errors="surrogateescape")] = sha
    return listing


def read_blobs(root: str, shas: list[str]) -> dict[str, bytes]:
    """Read several blobs with one `git cat-file --batch` call."""
    if not shas:
        return {}
    out = run(root, "cat-file", "--batch", stdin=("\n".join(shas) + "\n").encode())
    blobs: dict[str, bytes] = {}
    pos = 0
    for sha in shas:
        nl = out.index(b"\n", pos)
        header = out[pos:nl].decode().split()
        pos = nl + 1
        if len(header) < 3 or header[1] == "missing":
            continue
        size = int(header[2])
        blobs[sha] = out[pos : pos + size]
        pos += size + 1
    return blobs
