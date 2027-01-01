"""Shared HTTP route helpers for ``mypai-gateway``."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from mypai.gateway.ui_auth import UiAuthManager

if TYPE_CHECKING:
    from mypai.gateway.context import GatewayContext

NO_STORE_HEADERS: dict[str, str] = {"Cache-Control": "no-store"}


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


__all__ = ["NO_STORE_HEADERS", "read_json_dict", "require_ui_cookie_same_origin"]
