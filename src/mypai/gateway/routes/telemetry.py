"""Bearer-authenticated turn telemetry routes (/v1/telemetry/turns) & cookie-only weekly rollups (/ui/telemetry/weekly)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import httpx
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from mypai.gateway.context import GatewayContext
from mypai.gateway.routes.common import NO_STORE_HEADERS
from mypai.gateway.telemetry import (
    DEFAULT_WEEKLY_ROLLUP_WEEKS,
    MAX_WEEKLY_ROLLUP_WEEKS,
    TurnTelemetryService,
    TurnTelemetryUpsertRequest,
)
from mypai.gateway.ui_auth import UiAuthManager
from mypai.iso_week import ROLLUP_TIMEZONE_NAME, WEEKLY_ROLLUP_RETENTION_WEEKS


def _parse_limit(raw: str | None, *, default: int = 50) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError("Query parameter 'limit' must be an integer") from exc
    return max(1, min(value, 500))


def _parse_weeks(raw: str | None, *, default: int = DEFAULT_WEEKLY_ROLLUP_WEEKS) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError("Query parameter 'weeks' must be an integer") from exc
    return max(1, min(value, MAX_WEEKLY_ROLLUP_WEEKS))


def _parse_since(raw: str | None) -> datetime | None:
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


async def _fetch_router_weekly_usage(
    router_base_url: str,
    *,
    weeks: int = DEFAULT_WEEKLY_ROLLUP_WEEKS,
) -> dict[str, Any]:
    """Proxy ``local-router`` ``GET /v1/usage/weekly`` fail-soft so router downtime never fails UI."""
    router_root = router_base_url.rstrip("/").removesuffix("/v1")
    url = f"{router_root}/v1/usage/weekly"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(3.0, connect=1.0)) as client:
            resp = await client.get(url, params={"weeks": weeks})
        if resp.status_code >= 400:
            return {
                "available": False,
                "weeks": [],
                "error": f"local-router returned HTTP {resp.status_code}",
            }
        data = resp.json() if resp.content else {}
        if not isinstance(data, dict):
            return {
                "available": False,
                "weeks": [],
                "error": "local-router returned non-object weekly usage payload",
            }
        raw_weeks = data.get("weeks")
        week_list = (
            [item for item in raw_weeks if isinstance(item, dict)]
            if isinstance(raw_weeks, list)
            else []
        )
        return {
            **data,
            "available": True,
            "weeks": week_list,
        }
    except Exception as exc:
        return {
            "available": False,
            "weeks": [],
            "error": f"local-router unreachable: {str(exc)[:160]}",
        }


def build_telemetry_routes(ctx: GatewayContext) -> list[Route]:
    """Build /v1/telemetry/turns ingest/query routes and cookie-only /ui/telemetry/weekly."""

    async def upsert_turn_telemetry(request: Request) -> JSONResponse:
        try:
            raw = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=422)
        if not isinstance(raw, dict):
            return JSONResponse({"error": "Request body must be a JSON object"}, status_code=422)

        try:
            body = TurnTelemetryUpsertRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        service = TurnTelemetryService(
            ctx.db,
            event_bus=ctx.event_bus,
            retention_days=ctx.config.telemetry.retention_days,
        )
        try:
            turn = await service.upsert_turn(body)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

        return JSONResponse(
            {"ok": True, "turn": turn},
            headers=NO_STORE_HEADERS,
        )

    async def list_turn_telemetry(request: Request) -> JSONResponse:
        try:
            limit = _parse_limit(request.query_params.get("limit"), default=50)
            since = _parse_since(request.query_params.get("since"))
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        source = request.query_params.get("source", "").strip() or None
        parent_call_id = request.query_params.get("parent_call_id", "").strip() or None

        service = TurnTelemetryService(
            ctx.db,
            event_bus=ctx.event_bus,
            retention_days=ctx.config.telemetry.retention_days,
        )
        turns = await service.list_turns(
            limit=limit,
            source=source,
            parent_call_id=parent_call_id,
            since=since,
        )
        return JSONResponse(
            {"turns": turns, "count": len(turns)},
            headers=NO_STORE_HEADERS,
        )

    async def ui_telemetry_weekly(request: Request) -> Response:
        """Strictly cookie-only 2-year ISO-week (Mo-So) Gateway + local-router weekly rollups."""
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        origin_ok, reason = UiAuthManager.verify_same_origin(request)
        if not origin_ok:
            return JSONResponse({"error": reason}, status_code=403, headers=NO_STORE_HEADERS)

        try:
            weeks = _parse_weeks(
                request.query_params.get("weeks"), default=DEFAULT_WEEKLY_ROLLUP_WEEKS
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS)

        service = TurnTelemetryService(
            ctx.db,
            event_bus=ctx.event_bus,
            retention_days=ctx.config.telemetry.retention_days,
        )
        gateway_weeks = await service.get_weekly_rollups(weeks=weeks, refresh=True)
        router_weekly = await _fetch_router_weekly_usage(ctx.config.router_base_url, weeks=weeks)
        return JSONResponse(
            {
                "weeks_requested": weeks,
                "retention_weeks": WEEKLY_ROLLUP_RETENTION_WEEKS,
                "timezone": ROLLUP_TIMEZONE_NAME,
                "gateway": gateway_weeks,
                "router": router_weekly,
            },
            headers=NO_STORE_HEADERS,
        )

    return [
        Route("/v1/telemetry/turns", upsert_turn_telemetry, methods=["POST"]),
        Route("/v1/telemetry/turns", list_turn_telemetry, methods=["GET"]),
        Route("/ui/telemetry/weekly", ui_telemetry_weekly, methods=["GET"]),
    ]
