"""Health, host inspector, read-only workflow listing, and admin-gated system-op routes."""

from __future__ import annotations

import logging
from typing import Any, Literal, cast

import httpx
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mypai.gateway.context import GatewayContext
from mypai.gateway.overview import get_cached_headless_agy_probe
from mypai.gateway.schemas import (
    CallerType,
    DeviceActionRequest,
    DeviceActionResponse,
    LlmOrigin,
    SystemRestartRequest,
    SystemUpgradeRequest,
    resolve_caller_meta,
)

log = logging.getLogger(__name__)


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
                "headless_agy": get_cached_headless_agy_probe(),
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

    async def api_device_action(request: Request) -> JSONResponse:
        eff_role = (request.headers.get("x-mypai-peers-role") or "").strip().lower()
        if eff_role not in ("admin", "coordinator"):
            return JSONResponse(
                {
                    "ok": False,
                    "error": (
                        "GSConnect device actions require X-MyPAI-Peers-Role: admin or coordinator"
                    ),
                },
                status_code=403,
            )
        if ctx.routing is None:
            return JSONResponse(
                {"ok": False, "error": "Routing engine not configured"}, status_code=503
            )
        try:
            body = DeviceActionRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)
        device_id = str(request.path_params["device_id"])
        bridge = ctx.routing.desktop_bridge
        if not hasattr(bridge, "device_action"):
            return JSONResponse(
                {"ok": False, "error": "Desktop bridge device_action RPC not available"},
                status_code=503,
            )
        rc, data = await bridge.device_action(
            device_id,
            action=body.action,
            url=body.url,
            text=body.text,
            file_path=body.file_path,
            attachment_id=body.attachment_id,
        )
        if rc == 200 and isinstance(data, dict) and data.get("ok"):
            resp = DeviceActionResponse(
                ok=True,
                device_id=str(data.get("device_id") or device_id),
                action=body.action,
                detail=str(data.get("detail") or ""),
            )
            return JSONResponse(
                resp.model_dump(mode="json"),
                headers={"Cache-Control": "no-store"},
            )
        status_code = rc if 400 <= rc < 600 else 502
        return JSONResponse(
            data if isinstance(data, dict) else {"ok": False, "error": "Device action failed"},
            status_code=status_code,
            headers={"Cache-Control": "no-store"},
        )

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

    async def api_workflow_dags(request: Request) -> JSONResponse:
        list_dags_fn = getattr(ctx.workflows, "list_dags", None)
        if ctx.workflows is None or not callable(list_dags_fn):
            return JSONResponse(
                {"ok": False, "error": "Workflow engine (Dagu) is not configured"},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        raw_prefix = request.query_params.get("prefix")
        prefix = raw_prefix if raw_prefix else None
        if prefix is not None and (
            len(prefix) > 128 or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in prefix)
        ):
            return JSONResponse(
                {"ok": False, "error": "prefix must be <= 128 printable characters"},
                status_code=422,
                headers={"Cache-Control": "no-store"},
            )
        raw_per_page = request.query_params.get("per_page")
        per_page = 100
        if raw_per_page is not None and raw_per_page != "":
            try:
                per_page = int(raw_per_page)
            except ValueError:
                return JSONResponse(
                    {"ok": False, "error": "per_page must be an integer between 1 and 500"},
                    status_code=422,
                    headers={"Cache-Control": "no-store"},
                )
            if per_page < 1 or per_page > 500:
                return JSONResponse(
                    {"ok": False, "error": "per_page must be between 1 and 500"},
                    status_code=422,
                    headers={"Cache-Control": "no-store"},
                )
        try:
            dags: list[dict[str, Any]] = await cast(Any, list_dags_fn)(
                prefix=prefix,
                per_page=per_page,
            )
        except httpx.HTTPStatusError as exc:
            log.warning("Dagu GET /api/v1/dags returned HTTP %d", exc.response.status_code)
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"Dagu upstream returned HTTP {exc.response.status_code}",
                },
                status_code=502,
                headers={"Cache-Control": "no-store"},
            )
        except httpx.HTTPError as exc:
            log.warning("Dagu GET /api/v1/dags failed: %s", type(exc).__name__)
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"Dagu upstream unavailable ({type(exc).__name__})",
                },
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        except ValueError:
            log.warning("Dagu GET /api/v1/dags returned invalid JSON")
            return JSONResponse(
                {"ok": False, "error": "Invalid JSON response from Dagu upstream"},
                status_code=502,
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse(
            {
                "ok": True,
                "prefix": prefix,
                "count": len(dags),
                "dags": dags,
            },
            headers={"Cache-Control": "no-store"},
        )

    return [
        Route("/health", health, methods=["GET"]),
        Route("/v1/overview", api_overview, methods=["GET"]),
        Route("/v1/mypai", api_mypai_units, methods=["GET"]),
        Route("/v1/proc", api_mypai_procs, methods=["GET"]),
        Route("/v1/inference-host", api_inference_host, methods=["GET"]),
        Route("/v1/devices", api_devices, methods=["GET"]),
        Route("/v1/devices/{device_id}/action", api_device_action, methods=["POST"]),
        Route("/v1/workflows/dags", api_workflow_dags, methods=["GET"]),
        Route("/v1/system/restart", request_system_restart, methods=["POST"]),
        Route("/v1/system/upgrade", request_system_upgrade, methods=["POST"]),
    ]
