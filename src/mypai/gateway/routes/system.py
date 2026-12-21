"""Health, host inspector, and admin-gated system-op routes (/health, /v1/{overview,mypai,proc,inference-host,devices,system/*})."""

from __future__ import annotations

from typing import Literal

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mypai.gateway.context import GatewayContext
from mypai.gateway.schemas import (
    CallerType,
    LlmOrigin,
    SystemRestartRequest,
    SystemUpgradeRequest,
    resolve_caller_meta,
)


def build_system_routes(ctx: GatewayContext) -> list[Route]:
    """Build /health, /v1/overview, /v1/mypai, /v1/proc, /v1/inference-host, /v1/devices, and /v1/system/* routes."""

    async def health(_request: Request) -> JSONResponse:
        db_ok = await ctx.db.ping()
        sse_ok = bool(getattr(ctx.channel, "sse_connected", True))
        return JSONResponse(
            {
                "ok": db_ok,
                "db": db_ok,
                "channel": ctx.channel.name,
                "sse_connected": sse_ok,
                "chat_state": ctx.chat.state.lower() if ctx.chat is not None else "unconfigured",
            },
            status_code=200 if db_ok else 503,
        )

    async def api_overview(_request: Request) -> JSONResponse:
        return await ctx.overview_response(include_host=True)

    async def api_mypai_units(request: Request) -> JSONResponse:
        if ctx.routing is None:
            return JSONResponse(
                {"ok": False, "error": "Routing engine not configured"}, status_code=503
            )
        target = request.query_params.get("target", "").strip().lower()
        bridge = ctx.routing.desktop_bridge
        if target in ("local-inference", "local-inference.target", "all") and hasattr(
            bridge, "_get"
        ):
            data = await bridge._get(f"/v1/mypai?target={target}")
        else:
            data = await bridge.get_mypai_units()
        if data is None:
            return JSONResponse(
                {"ok": False, "error": "mypai-desktop-bridge unavailable"}, status_code=503
            )
        return JSONResponse(data)

    async def api_mypai_procs(request: Request) -> JSONResponse:
        if ctx.routing is None:
            return JSONResponse(
                {"ok": False, "error": "Routing engine not configured"}, status_code=503
            )
        slice_q = request.query_params.get("slice", "").strip().lower()
        bridge = ctx.routing.desktop_bridge
        if slice_q in ("local-inference", "local-inference.slice", "all") and hasattr(
            bridge, "_get"
        ):
            data = await bridge._get(f"/v1/proc?slice={slice_q}")
        else:
            data = await bridge.get_mypai_procs()
        if data is None:
            return JSONResponse(
                {"ok": False, "error": "mypai-desktop-bridge unavailable"}, status_code=503
            )
        return JSONResponse(data)

    async def api_inference_host(_request: Request) -> JSONResponse:
        if ctx.routing is None:
            return JSONResponse(
                {"ok": False, "error": "Routing engine not configured"}, status_code=503
            )
        bridge = ctx.routing.desktop_bridge
        data = await bridge._get("/v1/inference-host") if hasattr(bridge, "_get") else None
        if data is None:
            return JSONResponse(
                {"ok": False, "error": "mypai-desktop-bridge unavailable"}, status_code=503
            )
        return JSONResponse(data)

    async def api_devices(_request: Request) -> JSONResponse:
        if ctx.routing is None:
            return JSONResponse(
                {"ok": False, "error": "Routing engine not configured"}, status_code=503
            )
        bridge = ctx.routing.desktop_bridge
        if hasattr(bridge, "get_devices"):
            data = await bridge.get_devices()
        elif hasattr(bridge, "_get"):
            data = await bridge._get("/v1/devices")
        else:
            data = None
        if data is None:
            return JSONResponse(
                {"ok": False, "error": "mypai-desktop-bridge unavailable"}, status_code=503
            )
        return JSONResponse(data)

    async def _handle_agent_system_op(
        request: Request,
        *,
        action: Literal["restart", "upgrade"],
        target: str,
        source: str,
        caller_type: CallerType | None,
        llm: LlmOrigin | None,
    ) -> JSONResponse:
        if not ctx.config.system_ops.allow_agent_requests:
            return JSONResponse(
                {
                    "ok": False,
                    "error": (
                        "Agent system-op requests are disabled "
                        "(set system_ops.allow_agent_requests: true in gateway.yml)"
                    ),
                },
                status_code=403,
            )
        eff_role = (request.headers.get("x-mypai-peers-role") or "").strip().lower()
        if eff_role != "admin":
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Only admin-role callers (X-MyPAI-Peers-Role: admin) may request /v1/system operations",
                },
                status_code=403,
            )
        if ctx.routing is None:
            return JSONResponse(
                {"ok": False, "error": "Routing engine is not configured"}, status_code=503
            )
        eff_source, eff_type, eff_llm = resolve_caller_meta(
            request,
            source=source,
            caller_type=caller_type,
            llm=llm,
            default_source="agent:/system",
        )
        rc, res = await ctx.routing.request_system_op(
            action=action,
            target=target,
            source=eff_source,
            caller_type=eff_type,
            llm=eff_llm,
        )
        if rc in (200, 201, 202):
            ctx.event_bus.publish(
                "approvals",
                {
                    "action": f"system_{action}",
                    "target": target,
                    "request_id": res.get("approval_id") if isinstance(res, dict) else None,
                },
            )
        return JSONResponse(res, status_code=rc)

    async def request_system_restart(request: Request) -> JSONResponse:
        try:
            body = SystemRestartRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        return await _handle_agent_system_op(
            request,
            action="restart",
            target=body.unit,
            source=body.source,
            caller_type=body.caller_type,
            llm=body.llm,
        )

    async def request_system_upgrade(request: Request) -> JSONResponse:
        try:
            raw = await request.json() if await request.body() else {}
            body = SystemUpgradeRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        return await _handle_agent_system_op(
            request,
            action="upgrade",
            target=body.target,
            source=body.source,
            caller_type=body.caller_type,
            llm=body.llm,
        )

    return [
        Route("/health", health, methods=["GET"]),
        Route("/v1/overview", api_overview, methods=["GET"]),
        Route("/v1/mypai", api_mypai_units, methods=["GET"]),
        Route("/v1/proc", api_mypai_procs, methods=["GET"]),
        Route("/v1/inference-host", api_inference_host, methods=["GET"]),
        Route("/v1/devices", api_devices, methods=["GET"]),
        Route("/v1/system/restart", request_system_restart, methods=["POST"]),
        Route("/v1/system/upgrade", request_system_upgrade, methods=["POST"]),
    ]
