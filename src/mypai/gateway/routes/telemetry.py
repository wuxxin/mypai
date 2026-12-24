"""Bearer-authenticated one-off turn telemetry routes (/v1/telemetry/turns)."""

from __future__ import annotations

from datetime import datetime, timezone

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mypai.gateway.context import GatewayContext
from mypai.gateway.telemetry import TurnTelemetryService, TurnTelemetryUpsertRequest


def _parse_limit(raw: str | None, *, default: int = 50) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError("Query parameter 'limit' must be an integer") from exc
    return max(1, min(value, 500))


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


def build_telemetry_routes(ctx: GatewayContext) -> list[Route]:
    """Build /v1/telemetry/turns ingest and query routes."""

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
            headers={"Cache-Control": "no-store"},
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
            headers={"Cache-Control": "no-store"},
        )

    return [
        Route("/v1/telemetry/turns", upsert_turn_telemetry, methods=["POST"]),
        Route("/v1/telemetry/turns", list_turn_telemetry, methods=["GET"]),
    ]
