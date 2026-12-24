"""Shared HTTP route helpers for ``mypai-gateway``."""

from __future__ import annotations

import json
from typing import Any

from starlette.requests import Request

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


__all__ = ["NO_STORE_HEADERS", "read_json_dict"]
