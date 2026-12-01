"""Optional same-origin static UI resolution for container/Render deployments."""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import unquote

from starlette.types import Scope


def static_ui_dir() -> Path | None:
    """Return the configured built frontend directory when valid, else None."""
    raw = os.environ.get("SPREADLINE_STATIC_DIR", "").strip()
    if not raw:
        return None
    root = Path(raw).expanduser().resolve()
    try:
        index = (root / "index.html").resolve()
    except OSError:
        return None
    if not root.is_dir() or not index.is_file() or index.parent != root:
        return None
    return root


def resolve_ui_asset(root: Path, request_path: str) -> Path | None:
    """Resolve only `/` (`index.html`) or regular files inside `<root>/assets/`."""
    if request_path == "/":
        index = (root / "index.html").resolve()
        return index if index.is_file() and index.parent == root else None
    if not request_path.startswith("/assets/"):
        return None
    relative = request_path.removeprefix("/assets/")
    if not relative or "\\" in relative or "\x00" in relative:
        return None
    parts = Path(relative).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        return None
    assets_dir = (root / "assets").resolve()
    if not assets_dir.is_dir():
        return None
    try:
        candidate = (assets_dir / relative).resolve()
    except OSError:
        return None
    if not candidate.is_relative_to(assets_dir) or not candidate.is_file():
        return None
    return candidate


def is_public_ui_request(scope: Scope) -> bool:
    """True only for GET/HEAD `/` or existing files under `/assets/` without traversal."""
    if scope.get("method") not in ("GET", "HEAD"):
        return False
    raw_path = scope.get("raw_path")
    if isinstance(raw_path, (bytes, bytearray)):
        decoded_raw = unquote(raw_path.decode("latin-1"))
        if ".." in decoded_raw or "\\" in decoded_raw or "\x00" in decoded_raw:
            return False
    root = static_ui_dir()
    if root is None:
        return False
    return resolve_ui_asset(root, str(scope.get("path", ""))) is not None
