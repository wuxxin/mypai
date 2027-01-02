"""Health, host inspector, read-only workflow listing, admin system-op, and privileged-run routes."""

from __future__ import annotations

import logging
from typing import Any, Literal, cast

import httpx
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mypai.gateway.context import GatewayContext
from mypai.gateway.overview import (
    _redact_procs_for_cloud,
    build_overview,
    get_cached_headless_agy_probe,
)
from mypai.gateway.role_auth import is_cloud_restricted
from mypai.gateway.routes.common import NO_STORE_HEADERS, read_json_dict
from mypai.gateway.routes.workflows import is_private_dag_entry
from mypai.gateway.schemas import (
    CallerType,
    DeviceActionRequest,
    DeviceActionResponse,
    LlmOrigin,
    SystemRestartRequest,
    SystemUpgradeRequest,
    resolve_caller_meta,
)
from mypai.gateway.system_dispatch import request_privileged_run

log = logging.getLogger(__name__)


def _caller_role(request: Request) -> str:
    """Derive caller role strictly from middleware-verified ``request.state.caller_role``."""
    raw = getattr(request.state, "caller_role", None)
    return raw.strip().lower() if isinstance(raw, str) else ""


def build_system_routes(ctx: GatewayContext) -> list[Route]:
    """Build /health, /v1/overview, /v1/mypai, /v1/proc, /v1/devices, /v1/system/*, and privileged routes."""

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

    async def api_overview(request: Request) -> JSONResponse:
        cloud_restricted = is_cloud_restricted(request)
        if not cloud_restricted:
            return await ctx.overview_response(include_host=True)
        payload = await build_overview(
            config=ctx.config,
            db=ctx.db,
            channel=ctx.channel,
            approvals=ctx.approvals,
            asks=ctx.asks,
            informs=ctx.informs,
            chat=ctx.chat,
            sessions=ctx.sessions,
            presence=ctx.presence,
            routing=ctx.routing,
            workflows=ctx.workflows,
            started_at=ctx.started_at,
            pim=ctx.pim,
            probe_external=ctx.probe_external_overview,
            include_host=True,
            cloud_restricted=True,
            last_event_ts=ctx.event_bus.last_event_ts,
        )
        return JSONResponse(payload, headers=NO_STORE_HEADERS)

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
        if is_cloud_restricted(request) and isinstance(data, dict):
            data = _redact_procs_for_cloud(data)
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
        eff_role = _caller_role(request)
        if eff_role not in ("admin", "admin-cloud", "coordinator", "desktop-bridge"):
            return JSONResponse(
                {
                    "ok": False,
                    "error": ("GSConnect device actions require admin or coordinator role token"),
                },
                status_code=403,
                headers=NO_STORE_HEADERS,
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
                headers=NO_STORE_HEADERS,
            )
        status_code = rc if 400 <= rc < 600 else 502
        return JSONResponse(
            data if isinstance(data, dict) else {"ok": False, "error": "Device action failed"},
            status_code=status_code,
            headers=NO_STORE_HEADERS,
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
                headers=NO_STORE_HEADERS,
            )
        eff_role = _caller_role(request)
        if eff_role not in ("admin", "admin-cloud"):
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Only token:admin or token:admin-cloud callers may request /v1/system operations",
                },
                status_code=403,
                headers=NO_STORE_HEADERS,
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
        return JSONResponse(res, status_code=rc, headers=NO_STORE_HEADERS)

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

    async def _handle_privileged_run(
        request: Request,
        *,
        internal: bool,
    ) -> JSONResponse:
        eff_role = _caller_role(request)
        if internal:
            if eff_role not in ("dagu-internal", "desktop-bridge"):
                return JSONResponse(
                    {
                        "ok": False,
                        "error": (
                            "POST /internal/privileged/run requires token:dagu-internal "
                            "or token:desktop-bridge"
                        ),
                    },
                    status_code=403,
                    headers=NO_STORE_HEADERS,
                )
        else:
            if eff_role not in (
                "admin",
                "admin-cloud",
                "coordinator",
                "peer",
                "peer-cloud",
                "dagu-internal",
            ):
                return JSONResponse(
                    {
                        "ok": False,
                        "error": (
                            "POST /v1/privileged/run requires admin, admin-cloud, coordinator, "
                            "peer, peer-cloud, or dagu-internal role token"
                        ),
                    },
                    status_code=403,
                    headers=NO_STORE_HEADERS,
                )

        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)},
                status_code=400,
                headers=NO_STORE_HEADERS,
            )

        raw_profile = body.get("profile")
        if not isinstance(raw_profile, str) or not raw_profile.strip():
            return JSONResponse(
                {"ok": False, "error": "profile is required"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        if raw_profile.strip().lower() == "hotrun-omp-real-home" and is_cloud_restricted(request):
            return JSONResponse(
                {
                    "ok": False,
                    "error": (
                        "Privileged profile 'hotrun-omp-real-home' is strictly local-only "
                        "and denied for cloud-restricted tokens"
                    ),
                },
                status_code=403,
                headers=NO_STORE_HEADERS,
            )
        raw_args = body.get("args", [])
        if raw_args is None:
            raw_args = []
        if not isinstance(raw_args, list):
            return JSONResponse(
                {"ok": False, "error": "args must be a list of strings"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        raw_mode = str(body.get("mode") or "async").strip().lower()
        if raw_mode not in ("async", "wait"):
            return JSONResponse(
                {"ok": False, "error": "mode must be 'async' or 'wait'"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        mode: Literal["async", "wait"] = raw_mode
        reason = str(body.get("reason") or "").strip() or None
        raw_source = str(body.get("source") or "").strip()
        default_src = "dagu:/privileged" if internal else "agent:/privileged"
        eff_source, eff_type, eff_llm = resolve_caller_meta(
            request,
            source=raw_source or default_src,
            caller_type=body.get("caller_type"),
            llm=body.get("llm"),
            default_source=default_src,
        )

        if ctx.routing is None:
            return JSONResponse(
                {"ok": False, "error": "Routing engine is not configured"},
                status_code=503,
                headers=NO_STORE_HEADERS,
            )

        token_id = getattr(request.state, "token_id", None)
        rc, res = await request_privileged_run(
            desktop=ctx.routing.desktop_bridge,
            config=ctx.config,
            route_approval_fn=ctx.routing.route_approval,
            profile=raw_profile,
            args=raw_args,
            source=eff_source,
            caller_role=eff_role,
            token_id=str(token_id) if token_id else None,
            reason=reason,
            mode=mode,
            caller_type=eff_type,
            llm=eff_llm,
            raw_payload=body,
        )
        if rc in (200, 201, 202):
            approval = res.get("approval") if isinstance(res, dict) else None
            ap_id = approval.get("id") if isinstance(approval, dict) else None
            ctx.event_bus.publish(
                "approvals",
                {
                    "action": "privileged_run",
                    "profile": raw_profile.strip().lower(),
                    "request_id": ap_id,
                },
            )
        return JSONResponse(res, status_code=rc, headers=NO_STORE_HEADERS)

    async def request_privileged_run_v1(request: Request) -> JSONResponse:
        return await _handle_privileged_run(request, internal=False)

    async def request_privileged_run_internal(request: Request) -> JSONResponse:
        return await _handle_privileged_run(request, internal=True)

    async def api_workflow_dags(request: Request) -> JSONResponse:
        eff_role = _caller_role(request)
        if eff_role == "limited":
            return JSONResponse(
                {"ok": False, "error": "Workflow listing is denied for token:limited"},
                status_code=403,
                headers=NO_STORE_HEADERS,
            )
        list_dags_fn = getattr(ctx.workflows, "list_dags", None)
        if ctx.workflows is None or not callable(list_dags_fn):
            return JSONResponse(
                {"ok": False, "error": "Workflow engine (Dagu) is not configured"},
                status_code=503,
                headers=NO_STORE_HEADERS,
            )
        raw_prefix = request.query_params.get("prefix")
        prefix = raw_prefix if raw_prefix else None
        if prefix is not None and (
            len(prefix) > 128 or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in prefix)
        ):
            return JSONResponse(
                {"ok": False, "error": "prefix must be <= 128 printable characters"},
                status_code=422,
                headers=NO_STORE_HEADERS,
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
                    headers=NO_STORE_HEADERS,
                )
            if per_page < 1 or per_page > 500:
                return JSONResponse(
                    {"ok": False, "error": "per_page must be between 1 and 500"},
                    status_code=422,
                    headers=NO_STORE_HEADERS,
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
                headers=NO_STORE_HEADERS,
            )
        except httpx.HTTPError as exc:
            log.warning("Dagu GET /api/v1/dags failed: %s", type(exc).__name__)
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"Dagu upstream unavailable ({type(exc).__name__})",
                },
                status_code=503,
                headers=NO_STORE_HEADERS,
            )
        except ValueError:
            log.warning("Dagu GET /api/v1/dags returned invalid JSON")
            return JSONResponse(
                {"ok": False, "error": "Invalid JSON response from Dagu upstream"},
                status_code=502,
                headers=NO_STORE_HEADERS,
            )
        if is_cloud_restricted(request):
            dags = [d for d in dags if not is_private_dag_entry(d)]
        return JSONResponse(
            {
                "ok": True,
                "prefix": prefix,
                "count": len(dags),
                "dags": dags,
            },
            headers=NO_STORE_HEADERS,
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
        Route("/v1/privileged/run", request_privileged_run_v1, methods=["POST"]),
        Route("/internal/privileged/run", request_privileged_run_internal, methods=["POST"]),
    ]
