"""Bearer & cookie-only turn telemetry routes (/v1/telemetry/* & /ui/telemetry/*)."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import httpx
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from mypai.gateway.context import GatewayContext
from mypai.gateway.routes.common import (
    NO_STORE_HEADERS,
    parse_limit_param,
    parse_since_param,
    require_ui_cookie_same_origin,
)
from mypai.gateway.telemetry import (
    DEFAULT_WEEKLY_ROLLUP_WEEKS,
    MAX_WEEKLY_ROLLUP_WEEKS,
    ROOT_SESSION_CLASSES,
    TELEMETRY_SUMMARY_RANGES,
    TurnTelemetryService,
    TurnTelemetryUpsertRequest,
    detect_weekly_anomalies,
    infer_root_session_class,
    sanitize_call_id,
)
from mypai.http_clients import RouterClient
from mypai.iso_week import ROLLUP_TIMEZONE_NAME, WEEKLY_ROLLUP_RETENTION_WEEKS

_MAX_TREE_ROUTER_CALL_IDS = 50


def _parse_limit(raw: str | None, *, default: int = 50) -> int:
    return parse_limit_param(raw, default=default, maximum=500)


def _parse_weeks(raw: str | None, *, default: int = DEFAULT_WEEKLY_ROLLUP_WEEKS) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError("Query parameter 'weeks' must be an integer") from exc
    return max(1, min(value, MAX_WEEKLY_ROLLUP_WEEKS))


def _parse_since(raw: str | None) -> datetime | None:
    return parse_since_param(raw)


async def _fetch_router_weekly_usage(
    router_base_url: str,
    *,
    weeks: int = DEFAULT_WEEKLY_ROLLUP_WEEKS,
) -> dict[str, Any]:
    """Proxy ``local-router`` ``GET /v1/usage/weekly`` fail-soft so router downtime never fails UI."""
    try:
        async with RouterClient(
            base_url=router_base_url,
            client_id="mypai",
            timeout=3.0,
        ) as router:
            data = await router.usage_weekly(weeks=weeks, timeout=3.0)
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
    except httpx.HTTPStatusError as exc:
        return {
            "available": False,
            "weeks": [],
            "error": f"local-router returned HTTP {exc.response.status_code}",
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

    sem = asyncio.Semaphore(8)
    requests_by_id: dict[str, list[dict[str, Any]]] = {}
    first_error: str | None = None
    any_ok = False

    try:
        async with RouterClient(
            base_url=router_base_url,
            client_id="mypai",
            timeout=3.0,
        ) as router:

            async def _fetch_one(cid: str) -> None:
                nonlocal first_error, any_ok
                async with sem:
                    try:
                        data = await router.usage_requests(call_id=cid, limit=limit, timeout=3.0)
                        raw_reqs = data.get("requests") if isinstance(data, dict) else None
                        requests_by_id[cid] = (
                            [item for item in raw_reqs if isinstance(item, dict)]
                            if isinstance(raw_reqs, list)
                            else []
                        )
                        any_ok = True
                    except httpx.HTTPStatusError as exc:
                        if first_error is None:
                            first_error = f"local-router returned HTTP {exc.response.status_code}"
                        requests_by_id[cid] = []
                    except Exception as exc:
                        if first_error is None:
                            first_error = f"local-router unreachable: {str(exc)[:160]}"
                        requests_by_id[cid] = []

            await asyncio.gather(*(_fetch_one(cid) for cid in bounded_ids))
    except Exception as exc:
        return {}, False, f"local-router unreachable: {str(exc)[:160]}"

    available = any_ok or first_error is None
    return requests_by_id, available, first_error


async def fetch_router_turn_requests(
    router_base_url: str,
    *,
    call_id: str,
    limit: int = 50,
) -> dict[str, Any]:
    """Proxy ``local-router`` ``GET /v1/usage/requests`` fail-soft for UI turn drill-down."""
    by_id, _available, err = await _fetch_router_requests_for_call_ids(
        router_base_url,
        [call_id],
        limit=limit,
    )
    payload: dict[str, Any] = {"call_id": call_id, "requests": by_id.get(call_id, [])}
    if err:
        payload["error"] = err
    return payload


_require_ui_cookie_same_origin = require_ui_cookie_same_origin


def build_telemetry_routes(ctx: GatewayContext) -> list[Route]:
    """Build /v1/telemetry/* and cookie-only /ui/telemetry/* routes."""

    def _service() -> TurnTelemetryService:
        return TurnTelemetryService(
            ctx.db,
            event_bus=ctx.event_bus,
            retention_days=ctx.config.telemetry.retention_days,
        )

    def _upsert_live_from_payload(call_id: str, raw: dict[str, Any]) -> dict[str, Any]:
        live_calls = ctx.get_live_calls()
        raw_meta_val = raw.get("metadata")
        raw_meta: dict[str, Any] = raw_meta_val if isinstance(raw_meta_val, dict) else {}
        root_class = infer_root_session_class(
            root_session_class=raw.get("root_session_class"),
            caller_type=raw.get("caller_type"),
            source=raw.get("source") or raw.get("actor"),
            harness_call=raw.get("harness_call"),
            metadata=raw_meta,
        )
        return live_calls.upsert(
            call_id=call_id,
            parent_call_id=raw.get("parent_call_id"),
            root_session_class=root_class,
            actor=raw.get("actor") or raw.get("source") or raw.get("runner"),
            source=raw.get("source") or raw.get("actor"),
            dag_name=raw.get("dag_name") or raw_meta.get("dag_name"),
            run_id=raw.get("run_id") or raw_meta.get("run_id"),
            session_id=raw.get("session_id"),
            title=raw.get("title"),
            model=raw.get("model"),
            resolved_model=raw.get("resolved_model"),
            lane=raw.get("lane"),
            runner=raw.get("runner"),
            tools=raw.get("tools") if isinstance(raw.get("tools"), list) else None,
            thinking=raw.get("thinking") if isinstance(raw.get("thinking"), str) else None,
            text_preview=(
                raw.get("text_preview") if isinstance(raw.get("text_preview"), str) else None
            ),
            tokens=raw.get("tokens") if isinstance(raw.get("tokens"), dict) else None,
            input_tokens=raw.get("input_tokens"),
            cached_input_tokens=raw.get("cached_input_tokens"),
            output_tokens=raw.get("output_tokens"),
            status=raw.get("status"),
            error_summary=raw.get("error_summary"),
            started_at=raw.get("started_at"),
            finished_at=raw.get("finished_at"),
            duration_ms=raw.get("duration_ms"),
        )

    async def upsert_turn_telemetry_live(request: Request) -> JSONResponse:
        """RAM-only live trace update endpoint (NEVER writes to Postgres)."""
        raw_call_id = str(request.path_params.get("call_id") or "")
        call_id = sanitize_call_id(raw_call_id)
        if call_id is None:
            return JSONResponse(
                {"error": "Invalid call_id (must match ^[A-Za-z0-9._:-]{1,128}$)"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        try:
            raw = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=422)
        if not isinstance(raw, dict):
            return JSONResponse({"error": "Request body must be a JSON object"}, status_code=422)

        live_snap = _upsert_live_from_payload(call_id, raw)
        return JSONResponse(
            {"ok": True, "call_id": call_id, "live": live_snap},
            headers=NO_STORE_HEADERS,
        )

    async def upsert_turn_telemetry(request: Request) -> JSONResponse:
        try:
            raw = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=422)
        if not isinstance(raw, dict):
            return JSONResponse({"error": "Request body must be a JSON object"}, status_code=422)

        # Live-only tick branch: updates RAM LiveCallRegistry and skips Postgres writes completely.
        if raw.get("live_only") is True:
            cid = sanitize_call_id(raw.get("call_id"))
            if cid is None:
                return JSONResponse(
                    {"error": "live_only updates require a valid call_id"},
                    status_code=422,
                    headers=NO_STORE_HEADERS,
                )
            live_snap = _upsert_live_from_payload(cid, raw)
            return JSONResponse(
                {"ok": True, "live_only": True, "call_id": cid, "live": live_snap},
                headers=NO_STORE_HEADERS,
            )

        # Strip any ephemeral trace fields before Pydantic validation / Postgres persistence.
        db_raw = {
            k: v
            for k, v in raw.items()
            if k
            not in (
                "tools",
                "thinking",
                "text_preview",
                "tokens",
                "live_only",
                "dag_name",
                "run_id",
                "actor",
            )
        }
        try:
            body = TurnTelemetryUpsertRequest.model_validate(db_raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        service = _service()
        try:
            turn = await service.upsert_turn(body)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)

        # Mirror metadata/status into RAM LiveCallRegistry so terminal states stay synchronized
        # without emitting a duplicate SSE event after the canonical 'telemetry' publish.
        try:
            merged_live = {
                **turn,
                **{
                    k: raw[k]
                    for k in (
                        "tools",
                        "thinking",
                        "text_preview",
                        "tokens",
                        "dag_name",
                        "run_id",
                        "actor",
                    )
                    if k in raw
                },
            }
            live_calls = ctx.get_live_calls()
            raw_meta_val = merged_live.get("metadata")
            raw_meta: dict[str, Any] = raw_meta_val if isinstance(raw_meta_val, dict) else {}
            live_calls.upsert(
                call_id=str(turn["call_id"]),
                parent_call_id=merged_live.get("parent_call_id"),
                root_session_class=merged_live.get("root_session_class"),
                actor=merged_live.get("actor")
                or merged_live.get("source")
                or merged_live.get("runner"),
                source=merged_live.get("source") or merged_live.get("actor"),
                dag_name=merged_live.get("dag_name") or raw_meta.get("dag_name"),
                run_id=merged_live.get("run_id") or raw_meta.get("run_id"),
                session_id=merged_live.get("session_id"),
                title=merged_live.get("title"),
                model=merged_live.get("model"),
                resolved_model=merged_live.get("resolved_model"),
                lane=merged_live.get("lane"),
                runner=merged_live.get("runner"),
                tools=merged_live.get("tools")
                if isinstance(merged_live.get("tools"), list)
                else None,
                thinking=merged_live.get("thinking")
                if isinstance(merged_live.get("thinking"), str)
                else None,
                text_preview=merged_live.get("text_preview")
                if isinstance(merged_live.get("text_preview"), str)
                else None,
                tokens=merged_live.get("tokens")
                if isinstance(merged_live.get("tokens"), dict)
                else None,
                input_tokens=merged_live.get("input_tokens"),
                cached_input_tokens=merged_live.get("cached_input_tokens"),
                output_tokens=merged_live.get("output_tokens"),
                status=merged_live.get("status"),
                error_summary=merged_live.get("error_summary"),
                started_at=merged_live.get("started_at"),
                finished_at=merged_live.get("finished_at"),
                duration_ms=merged_live.get("duration_ms"),
                publish=False,
            )
        except Exception:
            pass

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

    async def ui_telemetry_summary(request: Request) -> Response:
        """Strictly cookie-only Total MyPAI Usage summary (24h | 7d | 30d; 401 on Bearer)."""
        err = await _require_ui_cookie_same_origin(ctx, request)
        if err is not None:
            return err
        range_key = (request.query_params.get("range") or "7d").strip().lower()
        if range_key not in TELEMETRY_SUMMARY_RANGES:
            return JSONResponse(
                {"error": "Query parameter 'range' must be one of: 24h, 7d, 30d"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        summary = await _service().summarize_turns(range_key=range_key)
        return JSONResponse(
            summary.model_dump(mode="json"),
            headers=NO_STORE_HEADERS,
        )

    async def ui_telemetry_turn_requests(request: Request) -> Response:
        err = await _require_ui_cookie_same_origin(ctx, request)
        if err is not None:
            return err
        raw_call_id = str(request.path_params.get("call_id") or "")
        call_id = sanitize_call_id(raw_call_id)
        if call_id is None:
            return JSONResponse(
                {"error": "Invalid call_id (must match ^[A-Za-z0-9._:-]{1,128}$)"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        limit_raw = request.query_params.get("limit", "").strip()
        limit = 50
        if limit_raw:
            try:
                limit = max(1, min(int(limit_raw), 200))
            except ValueError:
                return JSONResponse(
                    {"error": "Query parameter 'limit' must be an integer"},
                    status_code=422,
                    headers=NO_STORE_HEADERS,
                )
        payload = await fetch_router_turn_requests(
            ctx.config.router_base_url,
            call_id=call_id,
            limit=limit,
        )
        return JSONResponse(payload, headers=NO_STORE_HEADERS)

    return [
        Route("/v1/telemetry/turns", upsert_turn_telemetry, methods=["POST"]),
        Route("/v1/telemetry/turns/{call_id}/live", upsert_turn_telemetry_live, methods=["POST"]),
        Route("/v1/telemetry/turns", list_turn_telemetry, methods=["GET"]),
        Route("/v1/telemetry/tree/{call_id}", get_v1_telemetry_tree, methods=["GET"]),
        Route("/v1/telemetry/roi", get_v1_telemetry_roi, methods=["GET"]),
        Route("/ui/telemetry/summary", ui_telemetry_summary, methods=["GET"]),
        Route(
            "/ui/telemetry/turns/{call_id}/requests",
            ui_telemetry_turn_requests,
            methods=["GET"],
        ),
        Route("/ui/telemetry/weekly", ui_telemetry_weekly, methods=["GET"]),
        Route("/ui/telemetry/tree/{call_id}", get_ui_telemetry_tree, methods=["GET"]),
        Route("/ui/telemetry/roi", get_ui_telemetry_roi, methods=["GET"]),
    ]
