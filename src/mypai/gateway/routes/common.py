"""Shared HTTP route helpers for ``mypai-gateway``."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from mypai.gateway.ui_auth import UiAuthManager

if TYPE_CHECKING:
    from mypai.gateway.context import GatewayContext

NO_STORE_HEADERS: dict[str, str] = {"Cache-Control": "no-store"}


def caller_role(request: Request) -> str:
    """Return normalized caller role populated by ``RoleBearerAuthMiddleware``."""
    raw = getattr(request.state, "caller_role", None)
    return str(raw).strip().lower() if isinstance(raw, str) else ""


def is_truthy_flag(raw: str | None) -> bool:
    if not isinstance(raw, str):
        return False
    return raw.strip().lower() in ("1", "true", "yes", "on")


def is_ephemeral_request(request: Request) -> bool:
    """Return True when the caller signals AGY_EPHEMERAL=1 via query param or header."""
    return is_truthy_flag(request.query_params.get("ephemeral")) or is_truthy_flag(
        request.headers.get("x-mypai-ephemeral")
    )


def parse_limit_param(raw: str | None, *, default: int = 200, maximum: int = 500) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError("Query parameter 'limit' must be an integer") from exc
    return max(1, min(value, maximum))


def parse_since_param(raw: str | None) -> datetime | None:
    if raw is None or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("Query parameter 'since' must be an ISO-8601 timestamp") from exc
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def read_json_dict(request: Request, *, allow_empty: bool = False) -> dict[str, Any]:
    """Read and validate a JSON object request body (raises ``ValueError`` on malformed input)."""
    raw = await request.body()
    if not raw.strip():
        if allow_empty:
            return {}
        raise ValueError("Request body is required")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ValueError("Invalid JSON body") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Request body must be a JSON object")
    return parsed


async def require_ui_cookie_same_origin(ctx: GatewayContext, request: Request) -> Response | None:
    """Enforce strictly UI-cookie authentication + same-origin checks (401 on Bearer, 403 on cross-origin)."""
    _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
    if err is not None:
        return err
    origin_ok, reason = UiAuthManager.verify_same_origin(request)
    if not origin_ok:
        return JSONResponse({"error": reason}, status_code=403, headers=NO_STORE_HEADERS)
    return None


__all__ = [
    "NO_STORE_HEADERS",
    "caller_role",
    "is_ephemeral_request",
    "is_truthy_flag",
    "parse_limit_param",
    "parse_since_param",
    "read_json_dict",
    "require_ui_cookie_same_origin",
]
