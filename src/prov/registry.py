"""Project registry: `config/projects.toml` in the data directory.

The file is meant to be readable and editable by hand::

    [projects.my-project]
    path = "/home/me/code/my-project"
"""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path

from .store import Store


class RegistryError(Exception):
    """The registry file exists but cannot be read; nothing can be recorded until fixed."""


NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _path(store: Store) -> Path:
    return store.config_dir / "projects.toml"


def load(store: Store) -> dict[str, str]:
    """Return {name: absolute path}."""
    try:
        with open(_path(store), "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RegistryError(f"{_path(store)} cannot be read: {exc}") from exc
    out = {}
    for name, cfg in data.get("projects", {}).items():
        if isinstance(cfg, dict) and isinstance(cfg.get("path"), str):
            out[name] = cfg["path"]
    return out


def toml_str(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def save(store: Store, projects: dict[str, str]) -> None:
    store.ensure()
    lines = ["# Projects recorded by prov. Edit paths here if a project moves.", ""]
    for name in sorted(projects):
        lines += [f"[projects.{toml_str(name)}]", f"path = {toml_str(projects[name])}", ""]
    tmp = _path(store).with_suffix(".tmp")
    tmp.write_text("\n".join(lines))
    os.replace(tmp, _path(store))


def find(store: Store, cwd: str | os.PathLike) -> tuple[str, str] | None:
    """Return (name, root) of the registered project containing `cwd`, if any."""
    projects = load(store)
    if not projects:
        return None
    try:
        here = os.path.realpath(cwd)
    except OSError:
        return None
    best = None
    for name, root in projects.items():
        real = os.path.realpath(root)
        if (here == real or here.startswith(real + os.sep)) and (
            best is None or len(real) > len(best[1])
        ):
            best = (name, real)
    return best


def register(store: Store, name: str, path: str) -> None:
    if not NAME_RE.match(name):
        raise ValueError(f"invalid project name: {name!r}")
    projects = load(store)
    projects[name] = os.path.realpath(path)
    save(store, projects)
