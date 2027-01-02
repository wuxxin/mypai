"""Control Plane Web UI host, presence, PIM, BioFeedback, capture, devices & media routes."""

from __future__ import annotations

import inspect
import logging
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from mypai.gateway.biofeedback import BioFeedbackSnapshotReader, spawn_biofeedback_checkin
from mypai.gateway.context import GatewayContext
from mypai.gateway.routes.common import (
    NO_STORE_HEADERS,
    read_json_dict,
    require_ui_cookie_same_origin,
)
from mypai.gateway.routes.ui_shell import execute_ui_action
from mypai.gateway.schemas import (
    BioFeedbackLogRequest,
    BioFeedbackUiSnapshotResponse,
    DeviceActionRequest,
    DeviceActionResponse,
    ManualDndRequest,
    PimUiSnapshotResponse,
    RoutingModeUpdateRequest,
    UiCaptureResponse,
)

log = logging.getLogger(__name__)


class _UiHostMediaRequest(BaseModel):
    """CSRF + Same-Origin + UI-cookie gated MPRIS control payload for ``POST /ui/host/media``."""

    action: Literal["play_pause", "next", "previous"]
    player: str | None = Field(default=None, max_length=128)

    @field_validator("player")
    @classmethod
    def _clean_player(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None


def build_ui_host_routes(ctx: GatewayContext) -> list[Route]:
    """Build UI-cookie-gated PIM, BioFeedback, capture, device, presence, and host media routes."""

    async def ui_pim(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        if ctx.pim is None or not hasattr(ctx.pim, "ui_snapshot"):
            payload = PimUiSnapshotResponse()
        else:
            raw_snap = ctx.pim.ui_snapshot()
            payload = (
                raw_snap
                if isinstance(raw_snap, PimUiSnapshotResponse)
                else PimUiSnapshotResponse.model_validate(raw_snap)
            )
        return JSONResponse(
            payload.model_dump(mode="json"),
            headers={"Cache-Control": "no-store"},
        )

    def _resolve_biofeedback_reader(request: Request) -> Any:
        if ctx.biofeedback is not None:
            return ctx.biofeedback
        state_reader = getattr(request.app.state, "biofeedback", None)
        if state_reader is not None:
            return state_reader
        return ctx.get_biofeedback_reader()

    async def ui_biofeedback(request: Request) -> Response:
        """Strictly cookie-only read-only (Bio)-Feedback Mind + Body snapshot (401 on Bearer)."""
        err = await require_ui_cookie_same_origin(ctx, request)
        if err is not None:
            return err
        reader = _resolve_biofeedback_reader(request)
        if reader is None or not hasattr(reader, "ui_snapshot"):
            payload = BioFeedbackUiSnapshotResponse()
        else:
            raw_snap = reader.ui_snapshot()
            payload = (
                raw_snap
                if isinstance(raw_snap, BioFeedbackUiSnapshotResponse)
                else BioFeedbackUiSnapshotResponse.model_validate(raw_snap)
            )
        return JSONResponse(
            payload.model_dump(mode="json"),
            headers=NO_STORE_HEADERS,
        )

    async def ui_biofeedback_log(request: Request) -> Response:
        """Cookie + CSRF-protected 0-LLM BioFeedback & Bodyscale write to ``body.jsonl``."""
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        if not ctx.config.biofeedback.enabled:
            return JSONResponse(
                {"ok": False, "error": "Bio-Feedback is disabled in gateway config"},
                status_code=503,
                headers=NO_STORE_HEADERS,
            )
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS
            )
        try:
            req = BioFeedbackLogRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        reader = _resolve_biofeedback_reader(request)
        if reader is None or not hasattr(reader, "log_entry"):
            reader = BioFeedbackSnapshotReader(ctx.config.biofeedback)
        try:
            entry, snapshot = reader.log_entry(req)
        except PermissionError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=403, headers=NO_STORE_HEADERS
            )
        except OSError as exc:
            return JSONResponse(
                {"ok": False, "error": f"Failed to write biofeedback log: {exc}"},
                status_code=500,
                headers=NO_STORE_HEADERS,
            )
        if ctx.presence is not None:
            ctx.presence.record_interaction("desktop")
        ctx.event_bus.publish(
            "biofeedback",
            {"action": "logged", "date": entry.get("date"), "kind": entry.get("kind")},
        )
        await ctx.log_ui_mutation(
            "biofeedback_log",
            f"logged 0-LLM biofeedback ({entry.get('kind')}) to body.jsonl",
            {"date": entry.get("date"), "kind": entry.get("kind"), "source": entry.get("source")},
        )
        return JSONResponse(
            {
                "ok": True,
                "entry": entry,
                "snapshot": snapshot.model_dump(mode="json"),
            },
            status_code=201,
            headers=NO_STORE_HEADERS,
        )

    async def ui_biofeedback_checkin(request: Request) -> Response:
        """Cookie + CSRF-protected async trigger for local ``BioFeedback.ts checkin``."""
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        if not ctx.config.biofeedback.enabled:
            return JSONResponse(
                {"ok": False, "error": "Bio-Feedback is disabled in gateway config"},
                status_code=503,
                headers=NO_STORE_HEADERS,
            )
        reader = _resolve_biofeedback_reader(request)
        state_dir = getattr(reader, "state_dir", ctx.config.biofeedback.state_dir)
        ok, detail = await spawn_biofeedback_checkin(source="ui", state_dir=state_dir)
        if not ok:
            lowered = detail.lower()
            err_status = (
                409 if "already in progress" in lowered else (429 if "recently" in lowered else 503)
            )
            return JSONResponse(
                {"ok": False, "triggered": False, "error": detail},
                status_code=err_status,
                headers=NO_STORE_HEADERS,
            )
        if ctx.presence is not None:
            ctx.presence.record_interaction("desktop")
        await ctx.log_ui_mutation(
            "biofeedback_checkin",
            "triggered local BioFeedback.ts A2UI check-in",
            {"detail": detail},
        )
        return JSONResponse(
            {"ok": True, "triggered": True, "detail": detail},
            status_code=202,
            headers=NO_STORE_HEADERS,
        )

    async def ui_capture(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        if ctx.routing is None:
            return JSONResponse(
                {"ok": False, "error": "Routing engine not configured"},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        bridge = ctx.routing.desktop_bridge
        if not hasattr(bridge, "capture_screen"):
            return JSONResponse(
                {"ok": False, "error": "Desktop bridge capture RPC not available"},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        rc, data = await bridge.capture_screen()
        if rc == 200 and isinstance(data, dict) and data.get("ok") and data.get("attachment_id"):
            resp_model = UiCaptureResponse(
                ok=True,
                attachment_id=str(data["attachment_id"]),
                filename=str(data["filename"]) if data.get("filename") else None,
                mime_type=str(data.get("mime_type") or "image/png"),
                size_bytes=int(data["size_bytes"])
                if isinstance(data.get("size_bytes"), int)
                else None,
            )
            if ctx.presence is not None:
                ctx.presence.record_interaction("desktop")
            await ctx.log_ui_mutation(
                "capture_screen",
                f"captured interactive screenshot ({resp_model.attachment_id})",
                {"attachment_id": resp_model.attachment_id},
            )
            return JSONResponse(
                resp_model.model_dump(mode="json"),
                headers={"Cache-Control": "no-store"},
            )
        status_code = rc if 400 <= rc < 600 else 502
        return JSONResponse(
            data if isinstance(data, dict) else {"ok": False, "error": "Capture failed"},
            status_code=status_code,
            headers={"Cache-Control": "no-store"},
        )

    async def ui_device_action(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        if ctx.routing is None:
            return JSONResponse(
                {"ok": False, "error": "Routing engine not configured"},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = DeviceActionRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)
        device_id = str(request.path_params["device_id"])
        bridge = ctx.routing.desktop_bridge
        if not hasattr(bridge, "device_action"):
            return JSONResponse(
                {"ok": False, "error": "Desktop bridge device_action RPC not available"},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        rc, data = await bridge.device_action(
            device_id,
            action=req.action,
            url=req.url,
            text=req.text,
            file_path=req.file_path,
            attachment_id=req.attachment_id,
        )
        if rc == 200 and isinstance(data, dict) and data.get("ok"):
            resp_model = DeviceActionResponse(
                ok=True,
                device_id=str(data.get("device_id") or device_id),
                action=req.action,
                detail=str(data.get("detail") or ""),
            )
            if ctx.presence is not None:
                ctx.presence.record_interaction("desktop")
            await ctx.log_ui_mutation(
                "device_action",
                f"GSConnect {req.action} on {resp_model.device_id}",
                {"device_id": resp_model.device_id, "action": req.action},
            )
            return JSONResponse(
                resp_model.model_dump(mode="json"),
                headers={"Cache-Control": "no-store"},
            )
        status_code = rc if 400 <= rc < 600 else 502
        return JSONResponse(
            data if isinstance(data, dict) else {"ok": False, "error": "Device action failed"},
            status_code=status_code,
            headers={"Cache-Control": "no-store"},
        )

    async def ui_presence(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return await execute_ui_action(ctx, {"action": "set_dnd", **body})

    async def ui_presence_dnd(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        if ctx.presence is None:
            return JSONResponse({"error": "Presence state not configured"}, status_code=503)
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = ManualDndRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        snap = ctx.presence.set_manual_dnd(req.enabled, duration_seconds=req.duration_seconds)
        await ctx.log_ui_mutation(
            "set_dnd",
            f"manual DND {'enabled' if req.enabled else 'disabled'}",
            {"enabled": req.enabled, "duration_seconds": req.duration_seconds},
        )
        ctx.event_bus.publish("presence", snap)
        return JSONResponse(
            {"ok": True, "presence": snap, **snap},
            headers=NO_STORE_HEADERS,
        )

    async def ui_presence_routing(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        if ctx.presence is None:
            return JSONResponse({"error": "Presence state not configured"}, status_code=503)
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = RoutingModeUpdateRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        snap = ctx.presence.set_routing_mode(req.mode, duration_seconds=req.duration_seconds)
        await ctx.log_ui_mutation(
            "set_routing_mode",
            f"routing mode set to {req.mode}",
            {"mode": req.mode, "duration_seconds": req.duration_seconds},
        )
        ctx.event_bus.publish("presence", snap)
        return JSONResponse(
            {"ok": True, "presence": snap, **snap},
            headers=NO_STORE_HEADERS,
        )

    async def ui_host_media(request: Request) -> Response:
        """Strictly cookie + X-CSRF-Token + Same-Origin gated MPRIS media control proxy."""
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS
            )
        try:
            req = _UiHostMediaRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )

        bridge = getattr(ctx, "desktop_bridge", None)
        if bridge is None and ctx.routing is not None:
            bridge = getattr(ctx.routing, "desktop_bridge", None)
        media_fn = getattr(bridge, "media_control", None) if bridge is not None else None
        if not callable(media_fn):
            return JSONResponse(
                {"ok": False, "error": "Desktop bridge media_control RPC not available"},
                status_code=503,
                headers=NO_STORE_HEADERS,
            )

        try:
            sig = inspect.signature(media_fn)
            accepts_player = "player" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            accepts_player = False

        try:
            if accepts_player:
                raw_res = await media_fn(req.action, player=req.player)
            else:
                raw_res = await media_fn(req.action)
        except Exception as exc:
            return JSONResponse(
                {"ok": False, "action": req.action, "error": f"Desktop bridge error: {exc}"},
                status_code=502,
                headers=NO_STORE_HEADERS,
            )

        rc = 200
        data: dict[str, Any]
        if isinstance(raw_res, tuple) and len(raw_res) == 2:
            rc = int(raw_res[0])
            data = raw_res[1] if isinstance(raw_res[1], dict) else {}
        elif isinstance(raw_res, dict):
            data = dict(raw_res)
            if data.get("ok") is False:
                rc = 502
        else:
            data = {"ok": False, "error": "Invalid media_control response"}
            rc = 502

        if rc >= 400 or data.get("ok") is False:
            status_code = rc if 400 <= rc < 600 else 502
            return JSONResponse(
                {"ok": False, "action": req.action, **data},
                status_code=status_code,
                headers=NO_STORE_HEADERS,
            )

        if ctx.presence is not None:
            music_payload = data.get("desktop_music")
            if isinstance(music_payload, dict):
                if ctx.presence.update_desktop_music(music_payload):
                    ctx.event_bus.publish("presence", ctx.presence.snapshot())
            elif data.get("status") in ("playing", "paused", "stopped"):
                if ctx.presence.update_desktop_music(data):
                    ctx.event_bus.publish("presence", ctx.presence.snapshot())
            ctx.presence.record_interaction("webui")

        await ctx.log_ui_mutation(
            "host_media",
            f"MPRIS {req.action}" + (f" ({req.player})" if req.player else ""),
            {"action": req.action, "player": req.player},
        )
        return JSONResponse(
            {"ok": True, "action": req.action, **data},
            headers=NO_STORE_HEADERS,
        )

    return [
        Route("/ui/pim", ui_pim, methods=["GET"]),
        Route("/ui/biofeedback", ui_biofeedback, methods=["GET"]),
        Route("/ui/biofeedback/log", ui_biofeedback_log, methods=["POST"]),
        Route("/ui/biofeedback/checkin", ui_biofeedback_checkin, methods=["POST"]),
        Route("/ui/capture", ui_capture, methods=["POST"]),
        Route("/ui/devices/{device_id}/action", ui_device_action, methods=["POST"]),
        Route("/ui/presence", ui_presence, methods=["POST"]),
        Route("/ui/presence/dnd", ui_presence_dnd, methods=["POST"]),
        Route("/ui/presence/routing", ui_presence_routing, methods=["POST"]),
        Route("/ui/host/media", ui_host_media, methods=["POST"]),
    ]


__all__ = ["build_ui_host_routes", "spawn_biofeedback_checkin"]
