"""Per-chat workspaces: every chat works in its own folder, outside Forge's own folder."""
from __future__ import annotations

import os
import re
import sys
import uuid
from pathlib import Path


def workspaces_root() -> Path:
    """Where new chat folders are created. Override with the FORGE_WORKSPACES environment variable."""
    env = os.environ.get("FORGE_WORKSPACES", "").strip()
    return Path(env).expanduser() if env else Path.home() / "ForgeWorkspaces"


def app_folder() -> Path | None:
    """The folder that holds Forge itself: the source checkout, the .app bundle or the install folder."""
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        for parent in exe.parents:
            if parent.suffix == ".app":
                return parent
        # A one-folder build keeps its libraries next to the exe; a lone exe may sit in any folder.
        return exe.parent if (exe.parent / "_internal").is_dir() else None
    return Path(__file__).resolve().parents[1]


def is_forge_folder(path) -> bool:
    """True when `path` is Forge's own folder or inside it. Agents must not work there."""
    try:
        app = app_folder()
        if app is None:
            return False
        resolved = Path(path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    return resolved == app or app in resolved.parents


def _slug(text: str, limit: int = 32) -> str:
    words = re.findall(r"[A-Za-z0-9]+", text or "")[:6]
    return "-".join(words).lower()[:limit].strip("-") or "chat"


def new_workspace(task: str, root: Path | None = None) -> Path:
    """Create and return a fresh folder named after the task, e.g. build-a-web-with-scrolling-1a2b."""
    root = Path(root) if root else workspaces_root()
    root.mkdir(parents=True, exist_ok=True)
    base = _slug(task)
    for _ in range(50):
        path = root / f"{base}-{uuid.uuid4().hex[:4]}"
        try:
            path.mkdir()
        except FileExistsError:
            continue
        return path.resolve()
    raise OSError(f"Could not find a free folder name in {root}")
