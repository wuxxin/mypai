"""Control Plane Web UI routes (SPA static serving, PIM, capture, GSConnect actions, SSE, board, Dagu proxy)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from mypai.defaults import default_web_dist_dir
from mypai.gateway.attachments import is_inline_safe_mime
from mypai.gateway.board import validate_board_artifact_dir
from mypai.gateway.board_schemas import (
    BoardCardCreateRequest,
    BoardCardPatchRequest,
    BoardParkRequest,
    BoardPrivacyScopeUpdateRequest,
    BoardPromoteRequest,
    BoardReorderRequest,
    BoardRequestChangesRequest,
)
from mypai.gateway.context import UI_SPA_CSP, GatewayContext
from mypai.gateway.ids import short_handle
from mypai.gateway.routes.principal_io import build_attention_queue, read_approval_plan
from mypai.gateway.schemas import (
    DeviceActionRequest,
    DeviceActionResponse,
    PimUiSnapshotResponse,
    UiCaptureResponse,
)
from mypai.gateway.ui_surface import (
    ChoiceGroupComponent,
    collect_surface_actions,
    collect_surface_controls,
    parse_ui_surface,
    validate_surface_submission,
)

log = logging.getLogger(__name__)

_SPA_ASSET_CONTENT_TYPES: dict[str, str] = {
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".json": "application/json; charset=utf-8",
    ".wasm": "application/wasm",
}


def _resolve_ui_dist_dir(ctx: GatewayContext) -> Path:
    return default_web_dist_dir(getattr(ctx.config.ui, "dist_dir", None))


def _resolve_spa_asset_path(dist_dir: Path, rel_path: str) -> Path | None:
    """Resolve a static asset strictly inside ``dist_dir/assets`` (rejects traversal & HTML)."""
    cleaned = rel_path.strip().lstrip("/")
    if not cleaned or "\\" in cleaned or "\x00" in cleaned or ".." in Path(cleaned).parts:
        return None
    assets_root = (dist_dir / "assets").resolve()
    try:
        candidate = (assets_root / cleaned).resolve()
    except OSError:
        return None
    if not candidate.is_relative_to(assets_root) or not candidate.is_file():
        return None
    if candidate.suffix.lower() not in _SPA_ASSET_CONTENT_TYPES:
        return None
    return candidate


def build_ui_routes(ctx: GatewayContext) -> list[Route]:
    """Build Control Plane SPA, static asset, PIM, capture, device, SSE, board, and Dagu proxy routes."""

    spa_headers = {**ctx.ui_sec_headers, "Content-Security-Policy": UI_SPA_CSP}

    async def ui_page(request: Request) -> Response:
        session, err = await ctx.require_ui_session(request, allow_html_redirect=True)
        if err is not None or session is None:
            return err or JSONResponse({"error": "Unauthorized"}, status_code=401)
        dist_dir = _resolve_ui_dist_dir(ctx)
        index_path = dist_dir / "index.html"
        if not index_path.is_file():
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Control-plane UI bundle not built — run `make web-build`",
                },
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        try:
            html_text = index_path.read_text(encoding="utf-8")
        except OSError:
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Control-plane UI bundle unreadable — run `make web-build`",
                },
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        return HTMLResponse(html_text, headers=spa_headers)

    async def ui_asset(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        rel_path = str(request.path_params.get("path") or "")
        dist_dir = _resolve_ui_dist_dir(ctx)
        target = _resolve_spa_asset_path(dist_dir, rel_path)
        if target is None:
            return JSONResponse({"error": "Asset not found"}, status_code=404)
        media_type = _SPA_ASSET_CONTENT_TYPES.get(target.suffix.lower(), "application/octet-stream")
        return Response(
            content=target.read_bytes(),
            media_type=media_type,
            headers={
                "Cache-Control": "public, max-age=31536000, immutable",
                "X-Content-Type-Options": "nosniff",
            },
        )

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
        body, j_err = await _read_json_obj(request)
        if j_err is not None or body is None:
            return j_err or JSONResponse({"error": "Invalid JSON body"}, status_code=400)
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

    async def ui_attachment(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        if ctx.attachments is None:
            return JSONResponse({"error": "Attachment store not configured"}, status_code=503)
        att_id = request.path_params["attachment_id"]
        rec = await ctx.attachments.get(att_id)
        if rec is None:
            return JSONResponse({"error": "Attachment not found"}, status_code=404)
        try:
            data = ctx.attachments.read_bytes(rec)
        except OSError:
            return JSONResponse({"error": "Attachment content missing"}, status_code=404)
        disposition = (
            f'inline; filename="{rec.filename}"'
            if is_inline_safe_mime(rec.mime_type)
            else f'attachment; filename="{rec.filename}"'
        )
        return Response(
            content=data,
            media_type=rec.mime_type,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox",
                "Content-Disposition": disposition,
                "Cache-Control": "no-store",
            },
        )

    async def ui_overview(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        include_host_raw = request.query_params.get("include_host", "1").strip().lower()
        include_host = include_host_raw not in ("0", "false", "no")
        return await ctx.overview_response(include_host=include_host)

    async def ui_attention(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        include_informs = request.query_params.get("include_informs", "").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        queue = await build_attention_queue(ctx, include_informs=include_informs)
        return JSONResponse(
            queue.model_dump(mode="json"),
            headers={"Cache-Control": "no-store"},
        )

    async def ui_approval_plan(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        approval_id = request.path_params["approval_id"]
        status_code, payload = await read_approval_plan(ctx, approval_id)
        return JSONResponse(
            payload,
            status_code=status_code,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    async def ui_events(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err

        async def _stream() -> AsyncIterator[str]:
            init_payload = json.dumps(
                {
                    "seq": ctx.event_bus.last_seq,
                    "ts": ctx.event_bus.last_event_ts or datetime.now(timezone.utc).isoformat(),
                },
                separators=(",", ":"),
            )
            yield f"event: connected\ndata: {init_payload}\n\n"
            async with ctx.event_bus.subscribe() as queue:
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        evt = await asyncio.wait_for(queue.get(), timeout=25.0)
                        yield evt.format_sse()
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"

        return StreamingResponse(
            _stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    async def _execute_ui_action(body: dict[str, Any]) -> JSONResponse:
        action = str(body.get("action") or "").strip().lower()
        req_id = str(body.get("request_id") or body.get("inform_id") or "").strip()
        note = str(body.get("note")).strip() if body.get("note") is not None else None
        if note == "":
            note = None

        if ctx.presence is not None and action:
            ctx.presence.record_interaction("desktop")

        if action in ("approve", "deny", "cancel_approval"):
            if not req_id:
                return JSONResponse({"error": "request_id is required"}, status_code=422)
            decision = (
                "approved" if action == "approve" else "denied" if action == "deny" else "cancelled"
            )
            resolved = await ctx.approvals.resolve_approval(
                req_id,
                decision=decision,
                resolved_by="ui",
                note=note,
            )
            if resolved is None:
                existing = await ctx.approvals.get_approval(req_id)
                if existing is None:
                    return JSONResponse({"error": "Approval not found"}, status_code=404)
                return JSONResponse(
                    {"error": "Approval already finalized", "approval": existing},
                    status_code=409,
                )
            if ctx.routing is not None:
                try:
                    await ctx.routing.desktop_bridge.close_request(req_id)
                except Exception:
                    pass
            await ctx.log_ui_mutation(
                action,
                f"{decision} approval {req_id}",
                {"request_id": req_id, "decision": decision, "note": note},
            )
            ctx.event_bus.publish("approvals", {"request_id": req_id, "status": decision})
            return JSONResponse({"ok": True, "action": action, "approval": resolved})

        if action == "answer_ask":
            if ctx.asks is None:
                return JSONResponse({"error": "Ask service not configured"}, status_code=503)
            if not req_id:
                return JSONResponse({"error": "request_id is required"}, status_code=422)
            raw_opts = body.get("selected_options")
            selected_options = [str(x) for x in raw_opts] if isinstance(raw_opts, list) else None
            answer_text = (
                str(body.get("answer")).strip() if body.get("answer") is not None else None
            )
            if answer_text == "":
                answer_text = None
            raw_form = body.get("form_answers")
            if raw_form is None:
                raw_form = body.get("answers")
            form_answers = raw_form if isinstance(raw_form, dict) else None
            if not selected_options and not answer_text and not form_answers:
                return JSONResponse(
                    {"error": "Provide answer, selected_options, or form_answers"},
                    status_code=422,
                )
            res = await ctx.asks.answer_ask(
                req_id,
                selected_options=selected_options,
                answer=answer_text,
                form_answers=form_answers,
                resolved_by="ui",
            )
            if res is None:
                existing = await ctx.asks.get_ask(req_id)
                if existing is None:
                    return JSONResponse({"error": "Ask not found"}, status_code=404)
                return JSONResponse(
                    {"error": "Ask already finalized", "ask": existing},
                    status_code=409,
                )
            if ctx.routing is not None:
                try:
                    await ctx.routing.desktop_bridge.close_request(req_id)
                except Exception:
                    pass
            await ctx.log_ui_mutation(
                action,
                f"answered ask {req_id}",
                {"request_id": req_id, "answer": answer_text, "selected_options": selected_options},
            )
            ctx.event_bus.publish("asks", {"request_id": req_id, "status": "answered"})
            return JSONResponse({"ok": True, "action": action, "ask": res})

        if action == "cancel_ask":
            if ctx.asks is None:
                return JSONResponse({"error": "Ask service not configured"}, status_code=503)
            if not req_id:
                return JSONResponse({"error": "request_id is required"}, status_code=422)
            closed = await ctx.asks.close_ask(req_id, status="cancelled", resolved_by="ui")
            if closed is None:
                existing = await ctx.asks.get_ask(req_id)
                if existing is None:
                    return JSONResponse({"error": "Ask not found"}, status_code=404)
                return JSONResponse(
                    {"error": "Ask already finalized", "ask": existing},
                    status_code=409,
                )
            if ctx.routing is not None:
                try:
                    await ctx.routing.desktop_bridge.close_request(req_id)
                except Exception:
                    pass
            await ctx.log_ui_mutation(action, f"cancelled ask {req_id}", {"request_id": req_id})
            ctx.event_bus.publish("asks", {"request_id": req_id, "status": "cancelled"})
            return JSONResponse({"ok": True, "action": action, "ask": closed})

        if action == "mark_inform_read":
            if ctx.informs is None:
                return JSONResponse({"error": "Inform service not configured"}, status_code=503)
            if not req_id:
                return JSONResponse({"error": "inform_id is required"}, status_code=422)
            updated = await ctx.informs.mark_read(req_id, read_channel="ui", actor="ui")
            if updated is None:
                return JSONResponse({"error": "Inform not found"}, status_code=404)
            await ctx.log_ui_mutation(action, f"marked inform {req_id} read", {"inform_id": req_id})
            if getattr(ctx.informs, "_event_bus", None) is not ctx.event_bus:
                ctx.event_bus.publish(
                    "informs", {"inform_id": req_id, "read": True, "channel": "ui"}
                )
            return JSONResponse({"ok": True, "action": action, "inform": updated})

        if action == "react_inform":
            if ctx.informs is None:
                return JSONResponse({"error": "Inform service not configured"}, status_code=503)
            emoji = str(body.get("emoji") or "").strip()
            if not req_id or not emoji:
                return JSONResponse({"error": "inform_id and emoji are required"}, status_code=422)
            res = await ctx.informs.react(req_id, emoji=emoji, channel="ui")
            if res is None:
                return JSONResponse({"error": "Inform not found"}, status_code=404)
            await ctx.log_ui_mutation(
                action,
                f"reacted {emoji} to inform {req_id}",
                {"inform_id": req_id, "emoji": emoji},
            )
            if getattr(ctx.informs, "_event_bus", None) is not ctx.event_bus:
                ctx.event_bus.publish(
                    "informs",
                    {"inform_id": req_id, "reacted_emoji": emoji, "channel": "ui"},
                )
            return JSONResponse({"ok": True, "action": action, **res})

        if action == "toggle_work_complete":
            if ctx.informs is None:
                return JSONResponse({"error": "Inform service not configured"}, status_code=503)
            if "enabled" in body:
                desired = bool(body["enabled"])
            else:
                desired = not await ctx.informs.is_work_complete_enabled()
            effective = await ctx.informs.set_work_complete_enabled(desired)
            await ctx.log_ui_mutation(
                action,
                f"work_complete_enabled set to {effective}",
                {"work_complete_enabled": effective},
            )
            if getattr(ctx.informs, "_event_bus", None) is not ctx.event_bus:
                ctx.event_bus.publish("informs", {"work_complete_enabled": effective})
            return JSONResponse({"ok": True, "action": action, "work_complete_enabled": effective})

        if action == "set_dnd":
            if ctx.presence is None:
                return JSONResponse({"error": "Presence state not configured"}, status_code=503)
            enabled = bool(body.get("enabled"))
            dur_raw = body.get("duration_seconds")
            duration_s = int(dur_raw) if dur_raw is not None else None
            snap = ctx.presence.set_manual_dnd(enabled, duration_seconds=duration_s)
            await ctx.log_ui_mutation(
                action,
                f"manual DND {'enabled' if enabled else 'disabled'}",
                {"enabled": enabled, "duration_seconds": duration_s},
            )
            ctx.event_bus.publish("presence", snap)
            return JSONResponse({"ok": True, "action": action, "presence": snap})

        if action == "toggle_status_pad":
            if "enabled" in body:
                desired = bool(body["enabled"])
            else:
                current = ctx.config.presence.status_pad_enabled
                if ctx.db is not None and hasattr(ctx.db, "get_state"):
                    try:
                        saved = await ctx.db.get_state("status_pad_enabled", current)
                        if isinstance(saved, bool):
                            current = saved
                    except Exception:
                        pass
                desired = not bool(current)
            status_pad = getattr(ctx, "status_pad", None)
            if status_pad is not None and hasattr(status_pad, "set_enabled"):
                effective = bool(await status_pad.set_enabled(desired))
            else:
                effective = desired
                if ctx.db is not None and hasattr(ctx.db, "set_state"):
                    await ctx.db.set_state("status_pad_enabled", effective)
            await ctx.log_ui_mutation(
                action,
                f"status_pad_enabled set to {effective}",
                {"status_pad_enabled": effective},
            )
            ctx.event_bus.publish("presence", {"status_pad_enabled": effective})
            return JSONResponse({"ok": True, "action": action, "status_pad_enabled": effective})

        if action == "submit_surface":
            target_kind = str(body.get("target_kind") or "").strip().lower()
            target_id = str(body.get("target_id") or "").strip()
            action_id = str(body.get("action_id") or "").strip()
            raw_values = body.get("values")
            if raw_values is None:
                raw_values = {}
            if target_kind not in ("ask", "approval", "inform"):
                return JSONResponse(
                    {"error": "target_kind must be 'ask', 'approval', or 'inform'"},
                    status_code=422,
                )
            if not target_id:
                return JSONResponse({"error": "target_id is required"}, status_code=422)
            if not action_id:
                return JSONResponse({"error": "action_id is required"}, status_code=422)
            if not isinstance(raw_values, dict):
                return JSONResponse({"error": "values must be a JSON object"}, status_code=422)

            if target_kind == "ask":
                if ctx.asks is None:
                    return JSONResponse({"error": "Ask service not configured"}, status_code=503)
                target_rec = await ctx.asks.get_ask(target_id)
                if target_rec is None:
                    return JSONResponse({"error": "Ask not found"}, status_code=404)
                if target_rec.get("status") != "pending":
                    return JSONResponse(
                        {"error": "Ask already finalized", "ask": target_rec},
                        status_code=409,
                    )
            elif target_kind == "approval":
                target_rec = await ctx.approvals.get_approval(target_id)
                if target_rec is None:
                    return JSONResponse({"error": "Approval not found"}, status_code=404)
                if target_rec.get("status") != "pending":
                    return JSONResponse(
                        {"error": "Approval already finalized", "approval": target_rec},
                        status_code=409,
                    )
            else:
                if ctx.informs is None:
                    return JSONResponse({"error": "Inform service not configured"}, status_code=503)
                target_rec = await ctx.informs.get_inform(target_id)
                if target_rec is None:
                    return JSONResponse({"error": "Inform not found"}, status_code=404)

            raw_surface = target_rec.get("ui_surface")
            if not isinstance(raw_surface, dict):
                return JSONResponse(
                    {"error": f"{target_kind} {target_id} does not have a ui_surface"},
                    status_code=422,
                )
            try:
                surface = parse_ui_surface(raw_surface)
                validated = validate_surface_submission(
                    surface,
                    action_id=action_id,
                    values=raw_values,
                )
            except (ValidationError, ValueError) as exc:
                return JSONResponse({"error": str(exc)}, status_code=422)

            if target_kind == "ask":
                assert ctx.asks is not None
                if action_id.lower() == "cancel":
                    closed = await ctx.asks.close_ask(
                        target_id, status="cancelled", resolved_by="ui"
                    )
                    if closed is None:
                        existing = await ctx.asks.get_ask(target_id)
                        return JSONResponse(
                            {"error": "Ask already finalized", "ask": existing},
                            status_code=409,
                        )
                    if ctx.routing is not None:
                        try:
                            await ctx.routing.desktop_bridge.close_request(target_id)
                        except Exception:
                            pass
                    await ctx.log_ui_mutation(
                        action,
                        f"cancelled ask {target_id} via surface ({action_id})",
                        {
                            "target_kind": "ask",
                            "target_id": target_id,
                            "action_id": action_id,
                            "values": validated,
                        },
                    )
                    ctx.event_bus.publish("asks", {"request_id": target_id, "status": "cancelled"})
                    return JSONResponse(
                        {
                            "ok": True,
                            "action": action,
                            "target_kind": "ask",
                            "target_id": target_id,
                            "action_id": action_id,
                            "values": validated,
                            "ask": closed,
                        }
                    )

                controls = collect_surface_controls(surface)
                selected_opts: list[str] = []
                for cid, ctrl in controls.items():
                    if isinstance(ctrl, ChoiceGroupComponent) and cid in validated:
                        val = validated[cid]
                        if isinstance(val, list):
                            selected_opts.extend(str(x) for x in val if str(x).strip())
                        elif isinstance(val, str) and val.strip():
                            selected_opts.append(val)

                declared_acts = collect_surface_actions(surface)
                act_obj = declared_acts.get(action_id)
                if len(validated) == 1:
                    only_val = next(iter(validated.values()))
                    if isinstance(only_val, list):
                        ans_summary = ", ".join(str(x) for x in only_val)
                    elif only_val is None:
                        ans_summary = act_obj.label if act_obj is not None else action_id
                    else:
                        ans_summary = str(only_val)
                elif validated:
                    ans_summary = json.dumps(validated, ensure_ascii=False)
                else:
                    ans_summary = act_obj.label if act_obj is not None else action_id

                answered = await ctx.asks.answer_ask(
                    target_id,
                    selected_options=selected_opts or None,
                    answer=ans_summary,
                    form_answers=validated or None,
                    resolved_by="ui",
                )
                if answered is None:
                    existing = await ctx.asks.get_ask(target_id)
                    return JSONResponse(
                        {"error": "Ask already finalized", "ask": existing},
                        status_code=409,
                    )
                if ctx.routing is not None:
                    try:
                        await ctx.routing.desktop_bridge.close_request(target_id)
                    except Exception:
                        pass
                await ctx.log_ui_mutation(
                    action,
                    f"answered ask {target_id} via surface ({action_id})",
                    {
                        "target_kind": "ask",
                        "target_id": target_id,
                        "action_id": action_id,
                        "values": validated,
                    },
                )
                ctx.event_bus.publish("asks", {"request_id": target_id, "status": "answered"})
                return JSONResponse(
                    {
                        "ok": True,
                        "action": action,
                        "target_kind": "ask",
                        "target_id": target_id,
                        "action_id": action_id,
                        "values": validated,
                        "ask": answered,
                    }
                )

            if target_kind == "approval":
                act_lower = action_id.lower()
                if act_lower in ("approve", "approved", "confirm", "allow", "accept", "yes"):
                    decision = "approved"
                elif act_lower in ("deny", "denied", "reject", "no"):
                    decision = "denied"
                elif act_lower in ("cancel", "cancelled", "dismiss"):
                    decision = "cancelled"
                else:
                    return JSONResponse(
                        {"error": f"Unsupported approval surface action_id: {action_id!r}"},
                        status_code=422,
                    )
                eff_note: str | None = note
                if isinstance(validated.get("note"), str) and validated["note"].strip():
                    eff_note = validated["note"].strip()
                elif eff_note is None and validated:
                    eff_note = json.dumps(validated, ensure_ascii=False)

                resolved = await ctx.approvals.resolve_approval(
                    target_id,
                    decision=decision,
                    resolved_by="ui",
                    note=eff_note,
                )
                if resolved is None:
                    existing = await ctx.approvals.get_approval(target_id)
                    return JSONResponse(
                        {"error": "Approval already finalized", "approval": existing},
                        status_code=409,
                    )
                if ctx.routing is not None:
                    try:
                        await ctx.routing.desktop_bridge.close_request(target_id)
                    except Exception:
                        pass
                await ctx.log_ui_mutation(
                    action,
                    f"{decision} approval {target_id} via surface ({action_id})",
                    {
                        "target_kind": "approval",
                        "target_id": target_id,
                        "action_id": action_id,
                        "decision": decision,
                        "values": validated,
                    },
                )
                ctx.event_bus.publish("approvals", {"request_id": target_id, "status": decision})
                return JSONResponse(
                    {
                        "ok": True,
                        "action": action,
                        "target_kind": "approval",
                        "target_id": target_id,
                        "action_id": action_id,
                        "values": validated,
                        "approval": resolved,
                    }
                )

            # target_kind == "inform"
            assert ctx.informs is not None
            raw_reactions = target_rec.get("reaction_actions") or {}
            reactions_map = raw_reactions if isinstance(raw_reactions, dict) else {}
            chosen_emoji: str | None = None
            if action_id in reactions_map:
                chosen_emoji = action_id
            elif target_rec.get("interaction_mode") == "confirm":
                if action_id.lower() in ("confirm", "approve", "yes", "ok"):
                    chosen_emoji = "👍"
                elif action_id.lower() in ("dismiss", "deny", "no", "cancel"):
                    chosen_emoji = "👎"

            if chosen_emoji is not None:
                react_res = await ctx.informs.react(target_id, emoji=chosen_emoji, channel="ui")
                extra = react_res if isinstance(react_res, dict) else {}
            else:
                updated_inf = await ctx.informs.mark_read(target_id, read_channel="ui", actor="ui")
                extra = {"inform": updated_inf}

            await ctx.log_ui_mutation(
                action,
                f"submitted surface for inform {target_id} ({action_id})",
                {
                    "target_kind": "inform",
                    "target_id": target_id,
                    "action_id": action_id,
                    "values": validated,
                },
            )
            if getattr(ctx.informs, "_event_bus", None) is not ctx.event_bus:
                ctx.event_bus.publish(
                    "informs",
                    {"inform_id": target_id, "action_id": action_id, "channel": "ui"},
                )
            return JSONResponse(
                {
                    "ok": True,
                    "action": action,
                    "target_kind": "inform",
                    "target_id": target_id,
                    "action_id": action_id,
                    "values": validated,
                    **extra,
                }
            )

        return JSONResponse({"error": f"Unsupported UI action: {action!r}"}, status_code=422)

    async def ui_actions(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "JSON body must be an object"}, status_code=400)
        return await _execute_ui_action(body)

    async def ui_presence(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "JSON body must be an object"}, status_code=400)
        return await _execute_ui_action({"action": "set_dnd", **body})

    async def dagu_proxy_handler(request: Request) -> Response:
        return await ctx.dagu_proxy.handle(request)

    def _board_service() -> tuple[Any, JSONResponse | None]:
        board = getattr(ctx, "board", None)
        if board is None:
            return None, JSONResponse(
                {"error": "Work Board service not configured"},
                status_code=503,
            )
        return board, None

    def _board_error_response(exc: Exception) -> JSONResponse:
        explicit_status = getattr(exc, "status_code", None)
        if isinstance(explicit_status, int) and 400 <= explicit_status < 600:
            status_code = explicit_status
        else:
            name = type(exc).__name__
            if name == "BoardNotFoundError":
                status_code = 404
            elif name in ("BoardAmbiguousHandleError", "BoardConflictError"):
                status_code = 409
            elif name == "BoardForbiddenError":
                status_code = 403
            else:
                status_code = 422
        return JSONResponse({"error": str(exc)}, status_code=status_code)

    async def _read_json_obj(
        request: Request, *, allow_empty: bool = False
    ) -> tuple[dict[str, Any] | None, JSONResponse | None]:
        raw_bytes = await request.body()
        if not raw_bytes.strip():
            if allow_empty:
                return {}, None
            return None, JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        try:
            body = json.loads(raw_bytes.decode("utf-8"))
        except Exception:
            return None, JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return None, JSONResponse({"error": "JSON body must be an object"}, status_code=400)
        return body, None

    async def _after_board_mutation(
        action: str, summary: str, payload: dict[str, Any] | None = None
    ) -> None:
        if ctx.presence is not None:
            ctx.presence.record_interaction("desktop")
        await ctx.log_ui_mutation(action, summary, payload)
        ctx.event_bus.publish("board", {"action": action, **(payload or {})})

    def _parse_since_param(raw: str | None) -> datetime | None:
        if raw is None or not raw.strip():
            return None
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    async def ui_board_list_cards(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        status_q = request.query_params.get("status", "").strip() or None
        scope_q = request.query_params.get("privacy_scope", "").strip() or None
        limit_raw = request.query_params.get("limit", "").strip()
        limit = 200
        if limit_raw:
            try:
                limit = max(1, min(int(limit_raw), 500))
            except ValueError:
                return JSONResponse(
                    {"error": "Query parameter 'limit' must be an integer"},
                    status_code=422,
                )
        try:
            since_dt = _parse_since_param(request.query_params.get("since"))
        except ValueError:
            return JSONResponse(
                {"error": "Query parameter 'since' must be an ISO-8601 timestamp"},
                status_code=422,
            )
        try:
            cards = await board.list_cards(
                status=status_q,
                privacy_scope=scope_q,
                since=since_dt,
                limit=limit,
            )
        except Exception as exc:
            return _board_error_response(exc)
        return JSONResponse({"cards": cards}, headers={"Cache-Control": "no-store"})

    async def ui_board_create_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        body, j_err = await _read_json_obj(request)
        if j_err is not None or body is None:
            return j_err or JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        try:
            req = BoardCardCreateRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        try:
            card = await board.create_card(req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_create",
            f"created board card {card.get('id', '')}",
            {"card_id": card.get("id")},
        )
        return JSONResponse({"ok": True, "card": card}, status_code=201)

    async def ui_board_get_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.get_card(card_id)
            canonical_id = str(card["id"])
            evidence_packs = await board.list_evidence_packs(canonical_id)
            events = await board.list_events(canonical_id)
        except Exception as exc:
            return _board_error_response(exc)
        return JSONResponse(
            {"card": card, "evidence_packs": evidence_packs, "events": events},
            headers={"Cache-Control": "no-store"},
        )

    async def ui_board_patch_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        body, j_err = await _read_json_obj(request)
        if j_err is not None or body is None:
            return j_err or JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        try:
            req = BoardCardPatchRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.patch_card(card_id, req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_patch",
            f"updated board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_delete_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            deleted = await board.delete_card(card_id, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        if not deleted:
            return JSONResponse({"error": "Board card not found"}, status_code=404)
        await _after_board_mutation(
            "board_delete",
            f"deleted board card {card_id}",
            {"card_id": card_id},
        )
        return JSONResponse({"ok": True, "deleted": True})

    async def ui_board_promote_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        body, j_err = await _read_json_obj(request, allow_empty=True)
        if j_err is not None or body is None:
            return j_err or JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        try:
            req = BoardPromoteRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.promote_card(card_id, req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_promote",
            f"promoted board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_approve_plan(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.approve_plan(card_id, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_approve_plan",
            f"approved plan for board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_ship_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.ship_card(card_id, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_ship",
            f"approved shipping for board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_request_changes(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        body, j_err = await _read_json_obj(request)
        if j_err is not None or body is None:
            return j_err or JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        try:
            req = BoardRequestChangesRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.request_changes(card_id, req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_request_changes",
            f"requested changes on board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_replan_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.replan_card(card_id, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_replan",
            f"sent board card {card.get('id', card_id)} back for replan",
            {"card_id": card.get("id", card_id)},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_park_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        body, j_err = await _read_json_obj(request, allow_empty=True)
        if j_err is not None or body is None:
            return j_err or JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        try:
            req = BoardParkRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.park_card(card_id, req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_park",
            f"parked board card {card.get('id', card_id)} ({req.reason})",
            {"card_id": card.get("id", card_id), "reason": req.reason},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_resume_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.resume_card(card_id, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_resume",
            f"resumed board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_update_privacy_scope(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        body, j_err = await _read_json_obj(request)
        if j_err is not None or body is None:
            return j_err or JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        try:
            req = BoardPrivacyScopeUpdateRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.update_privacy_scope(card_id, req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_privacy_scope",
            f"updated privacy_scope for board card {card.get('id', card_id)} to {req.privacy_scope}",
            {"card_id": card.get("id", card_id), "privacy_scope": req.privacy_scope},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_reorder(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        body, j_err = await _read_json_obj(request)
        if j_err is not None or body is None:
            return j_err or JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        try:
            req = BoardReorderRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        try:
            cards = await board.reorder_backlog(req.ordered_ids, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_reorder",
            f"reordered {len(req.ordered_ids)} backlog card(s)",
            {"ordered_ids": req.ordered_ids},
        )
        return JSONResponse({"ok": True, "cards": cards})

    async def ui_board_validity_calibration(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            calibration = await board.get_validity_calibration()
        except Exception as exc:
            return _board_error_response(exc)
        payload = (
            calibration.model_dump(mode="json")
            if hasattr(calibration, "model_dump")
            else calibration
        )
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    async def ui_board_evidence_diff_html(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        card_id = str(request.path_params["card_id"])
        pack_id = str(request.path_params["pack_id"])

        board = getattr(ctx, "board", None)
        pack: dict[str, Any] | None = None
        if board is not None and hasattr(board, "get_evidence_pack"):
            try:
                pack = await board.get_evidence_pack(card_id, pack_id)
            except Exception as exc:
                return _board_error_response(exc)
        elif ctx.db is not None and hasattr(ctx.db, "get_board_evidence_pack"):
            pack = await ctx.db.get_board_evidence_pack(pack_id)
            if pack is None:
                return JSONResponse({"error": "Evidence pack not found"}, status_code=404)
            pack_card_id = str(pack.get("card_id") or "")
            if (
                pack_card_id != card_id
                and short_handle(pack_card_id).upper() != card_id.strip().upper()
            ):
                return JSONResponse(
                    {"error": "Evidence pack does not belong to card"},
                    status_code=404,
                )
        else:
            return JSONResponse({"error": "Work Board service not configured"}, status_code=503)

        if pack is None:
            return JSONResponse({"error": "Evidence pack not found"}, status_code=404)

        privacy_scope: str | None = None
        if board is not None and hasattr(board, "get_card"):
            try:
                card_rec = await board.get_card(str(pack.get("card_id") or card_id))
            except Exception:
                return JSONResponse(
                    {"error": "Unable to verify card privacy scope"},
                    status_code=500,
                )
            if not isinstance(card_rec, dict) or not card_rec.get("privacy_scope"):
                return JSONResponse(
                    {"error": "Card privacy scope unavailable"},
                    status_code=403,
                )
            privacy_scope = str(card_rec["privacy_scope"])
        elif ctx.db is not None and hasattr(ctx.db, "get_board_card"):
            try:
                card_rec = await ctx.db.get_board_card(str(pack.get("card_id") or card_id))
            except Exception:
                return JSONResponse(
                    {"error": "Unable to verify card privacy scope"},
                    status_code=500,
                )
            if not isinstance(card_rec, dict) or not card_rec.get("privacy_scope"):
                return JSONResponse(
                    {"error": "Card privacy scope unavailable"},
                    status_code=403,
                )
            privacy_scope = str(card_rec["privacy_scope"])

        try:
            artifact_dir = validate_board_artifact_dir(
                pack.get("artifact_dir") or "",
                local_work_root=ctx.config.board.local_work_root,
                cloud_work_root=ctx.config.board.cloud_work_root,
                privacy_scope=privacy_scope,
            )
            raw_diff_path = artifact_dir / "diff.html"
            if raw_diff_path.is_symlink():
                return JSONResponse({"error": "Symlinked diff.html rejected"}, status_code=403)
            diff_path = raw_diff_path.resolve()
        except (ValueError, OSError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

        if diff_path.parent != artifact_dir:
            return JSONResponse({"error": "Path traversal rejected"}, status_code=403)
        if not diff_path.is_file():
            return JSONResponse({"error": "diff.html not found"}, status_code=404)
        try:
            html_text = diff_path.read_text(encoding="utf-8")
        except OSError:
            return JSONResponse({"error": "Unable to read diff.html"}, status_code=404)

        return HTMLResponse(
            html_text,
            headers={
                "Content-Type": "text/html; charset=utf-8",
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "SAMEORIGIN",
                "Content-Security-Policy": (
                    "sandbox allow-scripts; default-src 'none'; "
                    "style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                    "img-src data:; frame-ancestors 'self';"
                ),
            },
        )

    return [
        Route("/ui", ui_page, methods=["GET"]),
        Route("/ui/app", ui_page, methods=["GET"]),
        Route("/ui/app/{path:path}", ui_page, methods=["GET"]),
        Route("/ui/assets/{path:path}", ui_asset, methods=["GET"]),
        Route("/ui/attachments/{attachment_id}", ui_attachment, methods=["GET"]),
        Route("/ui/overview", ui_overview, methods=["GET"]),
        Route("/ui/attention", ui_attention, methods=["GET"]),
        Route("/ui/pim", ui_pim, methods=["GET"]),
        Route("/ui/capture", ui_capture, methods=["POST"]),
        Route("/ui/devices/{device_id}/action", ui_device_action, methods=["POST"]),
        Route("/ui/approvals/{approval_id}/plan", ui_approval_plan, methods=["GET"]),
        Route("/ui/events", ui_events, methods=["GET"]),
        Route("/ui/actions", ui_actions, methods=["POST"]),
        Route("/ui/presence", ui_presence, methods=["POST"]),
        Route("/ui/board/cards", ui_board_list_cards, methods=["GET"]),
        Route("/ui/board/cards", ui_board_create_card, methods=["POST"]),
        Route("/ui/board/reorder", ui_board_reorder, methods=["POST"]),
        Route(
            "/ui/board/validity-calibration",
            ui_board_validity_calibration,
            methods=["GET"],
        ),
        Route("/ui/board/cards/{card_id}", ui_board_get_card, methods=["GET"]),
        Route("/ui/board/cards/{card_id}", ui_board_patch_card, methods=["PATCH"]),
        Route("/ui/board/cards/{card_id}", ui_board_delete_card, methods=["DELETE"]),
        Route("/ui/board/cards/{card_id}/promote", ui_board_promote_card, methods=["POST"]),
        Route("/ui/board/cards/{card_id}/approve-plan", ui_board_approve_plan, methods=["POST"]),
        Route("/ui/board/cards/{card_id}/ship", ui_board_ship_card, methods=["POST"]),
        Route(
            "/ui/board/cards/{card_id}/request-changes",
            ui_board_request_changes,
            methods=["POST"],
        ),
        Route("/ui/board/cards/{card_id}/replan", ui_board_replan_card, methods=["POST"]),
        Route("/ui/board/cards/{card_id}/park", ui_board_park_card, methods=["POST"]),
        Route("/ui/board/cards/{card_id}/resume", ui_board_resume_card, methods=["POST"]),
        Route(
            "/ui/board/cards/{card_id}/privacy-scope",
            ui_board_update_privacy_scope,
            methods=["POST"],
        ),
        Route(
            "/ui/board/cards/{card_id}/routing",
            ui_board_update_privacy_scope,
            methods=["POST"],
        ),
        Route(
            "/ui/board/cards/{card_id}/evidence/{pack_id}/diff.html",
            ui_board_evidence_diff_html,
            methods=["GET"],
        ),
        Route(
            "/dagu",
            dagu_proxy_handler,
            methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        ),
        Route(
            "/dagu/{path:path}",
            dagu_proxy_handler,
            methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        ),
    ]
