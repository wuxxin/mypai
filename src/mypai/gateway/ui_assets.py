"""Packaged static UI asset loader and HTML template renderer for :22085/ui."""

from __future__ import annotations

import hashlib
import html
import json
from functools import lru_cache
from pathlib import Path

ASSETS_DIR = Path(__file__).resolve().parent / "ui_assets"

_CONTENT_TYPES: dict[str, str] = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
}


@lru_cache(maxsize=64)
def asset_hash(rel_path: str) -> str:
    """Return an 8-char SHA-256 cache-busting hash for a packaged asset."""
    target = resolve_asset_path(rel_path)
    if target is None:
        return "0"
    return hashlib.sha256(target.read_bytes()).hexdigest()[:8]


def resolve_asset_path(rel_path: str) -> Path | None:
    """Resolve a relative path inside ASSETS_DIR safely (rejects traversal and HTML shells)."""
    cleaned = rel_path.strip().lstrip("/")
    if not cleaned or "\\" in cleaned:
        return None
    try:
        candidate = (ASSETS_DIR / cleaned).resolve()
        root = ASSETS_DIR.resolve()
    except OSError:
        return None
    if not candidate.is_relative_to(root) or not candidate.is_file():
        return None
    if candidate.suffix.lower() not in _CONTENT_TYPES:
        return None
    return candidate


def asset_content_type(path: Path) -> str:
    """Return Content-Type for a resolved asset file."""
    return _CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")


@lru_cache(maxsize=8)
def _read_template(name: str) -> str:
    return (ASSETS_DIR / name).read_text(encoding="utf-8")


def render_login_html(
    *,
    error: str | None = None,
    next_path: str = "/ui",
    default_username: str = "mypai",
) -> str:
    """Render the KeePassXC-autofillable login page (GET /ui/login)."""
    err_html = ""
    if error:
        err_html = f'<div class="alert" role="alert">{html.escape(error)}</div>'
    safe_next = html.escape(next_path, quote=True)
    safe_user = html.escape(default_username, quote=True)
    return (
        _read_template("login.html")
        .replace("__ERR_HTML__", err_html)
        .replace("__SAFE_NEXT__", safe_next)
        .replace("__SAFE_USER__", safe_user)
    )


def render_control_plane_html(csrf_token: str, *, dagu_proxy_path: str = "/dagu") -> str:
    """Render the 5-tab interactive Control Plane UI (GET /ui) referencing cache-busted static assets."""
    cfg_json = json.dumps({"csrfToken": csrf_token, "daguProxyPath": dagu_proxy_path}).replace(
        "</", "<\\/"
    )
    return (
        _read_template("index.html")
        .replace("__CSS_HASH__", asset_hash("styles.css"))
        .replace("__APP_JS_HASH__", asset_hash("js/app.js"))
        .replace("__UI_CONFIG_JSON__", cfg_json)
    )
