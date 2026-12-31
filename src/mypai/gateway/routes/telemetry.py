"""Bearer & cookie-only turn telemetry routes (/v1/telemetry/* & /ui/telemetry/*)."""

from __future__ import annotations

import asyncio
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
    ROOT_SESSION_CLASSES,
    TELEMETRY_SUMMARY_RANGES,
    TurnTelemetryService,
    TurnTelemetryUpsertRequest,
    detect_weekly_anomalies,
    sanitize_call_id,
)
from mypai.gateway.ui_auth import UiAuthManager
from mypai.iso_week import ROLLUP_TIMEZONE_NAME, WEEKLY_ROLLUP_RETENTION_WEEKS

_MAX_TREE_ROUTER_CALL_IDS = 50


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


def _parse_max_depth(raw: str | None, *, default: int = 16) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError("Query parameter 'max_depth' must be an integer") from exc
    return max(1, min(value, 64))


async def _fetch_router_requests_for_call_ids(
    router_base_url: str,
    call_ids: list[str],
    *,
    limit: int = 50,
) -> tuple[dict[str, list[dict[str, Any]]], bool, str | None]:
    """Fetch ``local-router`` ``GET /v1/usage/requests`` for tree nodes fail-soft."""
    bounded_ids = call_ids[:_MAX_TREE_ROUTER_CALL_IDS]
    if not bounded_ids:
        return {}, True, None

    router_root = router_base_url.rstrip("/").removesuffix("/v1")
    url = f"{router_root}/v1/usage/requests"
    sem = asyncio.Semaphore(8)
    requests_by_id: dict[str, list[dict[str, Any]]] = {}
    first_error: str | None = None
    any_ok = False

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(3.0, connect=1.0)) as client:

            async def _fetch_one(cid: str) -> None:
                nonlocal first_error, any_ok
                async with sem:
                    try:
                        resp = await client.get(url, params={"call_id": cid, "limit": limit})
                        if resp.status_code >= 400:
                            if first_error is None:
                                first_error = f"local-router returned HTTP {resp.status_code}"
                            requests_by_id[cid] = []
                            return
                        data = resp.json() if resp.content else {}
                        raw_reqs = data.get("requests") if isinstance(data, dict) else None
                        requests_by_id[cid] = (
                            [item for item in raw_reqs if isinstance(item, dict)]
                            if isinstance(raw_reqs, list)
                            else []
                        )
                        any_ok = True
                    except Exception as exc:
                        if first_error is None:
                            first_error = f"local-router unreachable: {str(exc)[:160]}"
                        requests_by_id[cid] = []

            await asyncio.gather(*(_fetch_one(cid) for cid in bounded_ids))
    except Exception as exc:
        return {}, False, f"local-router unreachable: {str(exc)[:160]}"

    available = any_ok or first_error is None
    return requests_by_id, available, first_error


async def _require_ui_cookie_same_origin(ctx: GatewayContext, request: Request) -> Response | None:
    _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
    if err is not None:
        return err
    origin_ok, reason = UiAuthManager.verify_same_origin(request)
    if not origin_ok:
        return JSONResponse({"error": reason}, status_code=403, headers=NO_STORE_HEADERS)
    return None


def build_telemetry_routes(ctx: GatewayContext) -> list[Route]:
    """Build /v1/telemetry/* and cookie-only /ui/telemetry/* routes."""

    def _service() -> TurnTelemetryService:
        return TurnTelemetryService(
            ctx.db,
            event_bus=ctx.event_bus,
            retention_days=ctx.config.telemetry.retention_days,
        )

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

        service = _service()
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
        root_session_class = request.query_params.get("root_session_class", "").strip() or None
        if root_session_class is not None and root_session_class not in ROOT_SESSION_CLASSES:
            return JSONResponse(
                {
                    "error": (
                        "Query parameter 'root_session_class' must be one of: "
                        + ", ".join(ROOT_SESSION_CLASSES)
                    )
                },
                status_code=422,
                headers=NO_STORE_HEADERS,
            )

        service = _service()
        turns = await service.list_turns(
            limit=limit,
            source=source,
            parent_call_id=parent_call_id,
            root_session_class=root_session_class,
            since=since,
        )
        return JSONResponse(
            {"turns": turns, "count": len(turns)},
            headers=NO_STORE_HEADERS,
        )

    async def _build_call_tree_response(request: Request) -> Response:
        raw_call_id = str(request.path_params.get("call_id") or "")
        call_id = sanitize_call_id(raw_call_id)
        if call_id is None:
            return JSONResponse(
                {"error": "Invalid call_id (must match ^[A-Za-z0-9._:-]{1,128}$)"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        try:
            max_depth = _parse_max_depth(request.query_params.get("max_depth"), default=16)
            requests_limit = _parse_limit(request.query_params.get("requests_limit"), default=50)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS)

        service = _service()
        raw_rows = await service.get_call_tree_rows(call_id, max_depth=max_depth)
        if not raw_rows:
            return JSONResponse(
                {"error": f"Unknown turn telemetry call_id {call_id!r}"},
                status_code=404,
                headers=NO_STORE_HEADERS,
            )
        distinct_ids: list[str] = []
        seen_ids: set[str] = set()
        for row in raw_rows:
            cid = str(row.get("call_id") or "").strip()
            if cid and cid not in seen_ids:
                seen_ids.add(cid)
                distinct_ids.append(cid)
        req_map, router_ok, router_err = await _fetch_router_requests_for_call_ids(
            ctx.config.router_base_url,
            distinct_ids,
            limit=requests_limit,
        )
        tree = await service.get_call_tree(
            call_id,
            max_depth=max_depth,
            router_requests_by_call_id=req_map,
            router_available=router_ok,
            router_error=router_err,
        )
        if tree is None:
            return JSONResponse(
                {"error": f"Unknown turn telemetry call_id {call_id!r}"},
                status_code=404,
                headers=NO_STORE_HEADERS,
            )
        return JSONResponse(tree, headers=NO_STORE_HEADERS)

    async def get_v1_telemetry_tree(request: Request) -> Response:
        return await _build_call_tree_response(request)

    async def get_ui_telemetry_tree(request: Request) -> Response:
        """Strictly cookie-only recursive Call-Tree joined fail-soft with local-router."""
        err = await _require_ui_cookie_same_origin(ctx, request)
        if err is not None:
            return err
        return await _build_call_tree_response(request)

    async def _build_roi_response(request: Request) -> Response:
        range_key = (request.query_params.get("range") or "7d").strip().lower()
        if range_key not in TELEMETRY_SUMMARY_RANGES:
            return JSONResponse(
                {"error": "Query parameter 'range' must be one of: 24h, 7d, 30d"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        service = _service()
        roi = await service.compute_roi(range_key=range_key)
        return JSONResponse(roi.model_dump(mode="json"), headers=NO_STORE_HEADERS)

    async def get_v1_telemetry_roi(request: Request) -> Response:
        return await _build_roi_response(request)

    async def get_ui_telemetry_roi(request: Request) -> Response:
        """Strictly cookie-only Hook & Guard Cost-vs-Catch ROI breakdown."""
        err = await _require_ui_cookie_same_origin(ctx, request)
        if err is not None:
            return err
        return await _build_roi_response(request)

    async def ui_telemetry_weekly(request: Request) -> Response:
        """Strictly cookie-only 2-year ISO-week (Mo-So) Gateway + local-router weekly rollups."""
        err = await _require_ui_cookie_same_origin(ctx, request)
        if err is not None:
            return err

        try:
            weeks = _parse_weeks(
                request.query_params.get("weeks"), default=DEFAULT_WEEKLY_ROLLUP_WEEKS
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS)

        service = _service()
        gateway_weeks = await service.get_weekly_rollups(weeks=weeks, refresh=True)
        router_weekly = await _fetch_router_weekly_usage(ctx.config.router_base_url, weeks=weeks)
        anomalies = detect_weekly_anomalies(gateway_weeks)
        return JSONResponse(
            {
                "weeks_requested": weeks,
                "retention_weeks": WEEKLY_ROLLUP_RETENTION_WEEKS,
                "timezone": ROLLUP_TIMEZONE_NAME,
                "gateway": gateway_weeks,
                "router": router_weekly,
                "anomalies": anomalies,
            },
            headers=NO_STORE_HEADERS,
        )

    return [
        Route("/v1/telemetry/turns", upsert_turn_telemetry, methods=["POST"]),
        Route("/v1/telemetry/turns", list_turn_telemetry, methods=["GET"]),
        Route("/v1/telemetry/tree/{call_id}", get_v1_telemetry_tree, methods=["GET"]),
        Route("/v1/telemetry/roi", get_v1_telemetry_roi, methods=["GET"]),
        Route("/ui/telemetry/weekly", ui_telemetry_weekly, methods=["GET"]),
        Route("/ui/telemetry/tree/{call_id}", get_ui_telemetry_tree, methods=["GET"]),
        Route("/ui/telemetry/roi", get_ui_telemetry_roi, methods=["GET"]),
    ]
