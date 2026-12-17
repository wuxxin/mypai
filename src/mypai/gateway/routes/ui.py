"""Control Plane Web UI routes (/ui, /ui/assets/*, /ui/overview, /ui/events, /ui/actions, /dagu/*)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from mypai.gateway.context import GatewayContext
from mypai.gateway.overview import render_control_plane_html
from mypai.gateway.ui_assets import asset_content_type, asset_hash, resolve_asset_path

log = logging.getLogger(__name__)


def build_ui_routes(ctx: GatewayContext) -> list[Route]:
    """Build Control Plane HTML, static asset, SSE, UI action, and Dagu proxy routes."""

    async def ui_page(request: Request) -> Response:
        session, err = await ctx.require_ui_session(request, allow_html_redirect=True)
        if err is not None or session is None:
            return err or JSONResponse({"error": "Unauthorized"}, status_code=401)
        return HTMLResponse(
            render_control_plane_html(session.csrf_token),
            headers=ctx.ui_sec_headers,
        )

    async def ui_asset(request: Request) -> Response:
        if not ctx.config.ui.enabled:
            return JSONResponse({"error": "Control-plane UI is disabled"}, status_code=404)
        rel_path = str(request.path_params.get("path") or "")
        target = resolve_asset_path(rel_path)
        if target is None:
            return JSONResponse({"error": "Asset not found"}, status_code=404)
        ver = request.query_params.get("v", "").strip()
        cache_hdr = (
            "public, max-age=31536000, immutable"
            if ver and ver == asset_hash(rel_path)
            else "no-cache"
        )
        return Response(
            content=target.read_bytes(),
            media_type=asset_content_type(target),
            headers={
                "Cache-Control": cache_hdr,
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def ui_overview(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        include_host_raw = request.query_params.get("include_host", "1").strip().lower()
        include_host = include_host_raw not in ("0", "false", "no")
        return await ctx.overview_response(include_host=include_host)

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
        req_id = str(body.get("request_id") or "").strip()
        note = str(body.get("note")).strip() if body.get("note") is not None else None
        if note == "":
            note = None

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
            if ctx.polls is None:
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
            raw_answers = body.get("answers")
            answers_dict = raw_answers if isinstance(raw_answers, dict) else None
            if not selected_options and not answer_text and not answers_dict:
                return JSONResponse(
                    {"error": "Provide answer, selected_options, or answers"},
                    status_code=422,
                )
            res = await ctx.polls.answer_poll(
                req_id,
                selected_options=selected_options,
                answer=answer_text,
                answers=answers_dict,
                resolved_by="ui",
            )
            if res is None:
                existing = await ctx.polls.get_poll(req_id)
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
            if ctx.polls is None:
                return JSONResponse({"error": "Ask service not configured"}, status_code=503)
            if not req_id:
                return JSONResponse({"error": "request_id is required"}, status_code=422)
            closed = await ctx.polls.close_poll(req_id, status="cancelled", resolved_by="ui")
            if closed is None:
                existing = await ctx.polls.get_poll(req_id)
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

        if action == "park":
            if ctx.routing is not None:
                res = await ctx.routing.park_pending(
                    request_id=req_id or None,
                    reason="ui_park",
                    note=note,
                )
            else:
                p_app = await ctx.approvals.park_pending(request_id=req_id or None)
                p_ask = await ctx.polls.park_pending(request_id=req_id or None) if ctx.polls else []
                res = {
                    "ok": True,
                    "request_id": req_id or None,
                    "parked_approvals": len(p_app),
                    "parked_polls": len(p_ask),
                }
            await ctx.log_ui_mutation(
                action,
                f"parked {req_id or 'all pending requests'}",
                {"request_id": req_id or None},
            )
            ctx.event_bus.publish("approvals", {"action": "park", "request_id": req_id or None})
            ctx.event_bus.publish("asks", {"action": "park", "request_id": req_id or None})
            return JSONResponse({"ok": True, "action": action, "result": res})

        if action == "unpark":
            if ctx.routing is not None:
                res = await ctx.routing.unpark_all(trigger="ui")
            else:
                u_app = await ctx.approvals.unpark_all()
                u_ask = await ctx.polls.unpark_all() if ctx.polls else []
                res = {"unparked_approvals": len(u_app), "unparked_polls": len(u_ask)}
            await ctx.log_ui_mutation(
                action, "resumed parked requests", res if isinstance(res, dict) else {}
            )
            ctx.event_bus.publish("approvals", {"action": "unpark"})
            ctx.event_bus.publish("asks", {"action": "unpark"})
            return JSONResponse({"ok": True, "action": action, "result": res})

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

        if action in ("deliver_digest", "mark_digest_read"):
            if ctx.routing is None:
                return JSONResponse({"error": "Routing engine not configured"}, status_code=503)
            items = await ctx.routing.consume_deferred_digest()
            delivered_count = len(items)
            if action == "deliver_digest" and items:
                lines = [f"📬 **Deferred Digest ({delivered_count})**"]
                for item in items[:25]:
                    src = item.get("source") or "gateway"
                    title = item.get("title") or ""
                    body_txt = (item.get("body") or "").strip()
                    label = f"**{title}** — {body_txt}" if title else body_txt
                    lines.append(f"• `[{src}]` {label[:220]}")
                digest_text = "\n".join(lines)
                try:
                    await ctx.channel.send_message(digest_text, text_mode="styled")
                except Exception as exc:
                    log.warning("UI deliver_digest Signal send failed: %s", exc)
            await ctx.log_ui_mutation(
                action,
                f"{'delivered' if action == 'deliver_digest' else 'marked read'} {delivered_count} deferred item(s)",
                {"count": delivered_count},
            )
            ctx.event_bus.publish("digest", {"action": action, "count": delivered_count})
            return JSONResponse({"ok": True, "action": action, "count": delivered_count})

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

    async def ui_digest_deliver(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        return await _execute_ui_action({"action": "deliver_digest"})

    async def ui_digest_mark_read(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        return await _execute_ui_action({"action": "mark_digest_read"})

    async def dagu_proxy_handler(request: Request) -> Response:
        return await ctx.dagu_proxy.handle(request)

    return [
        Route("/ui", ui_page, methods=["GET"]),
        Route("/ui/assets/{path:path}", ui_asset, methods=["GET"]),
        Route("/ui/overview", ui_overview, methods=["GET"]),
        Route("/ui/events", ui_events, methods=["GET"]),
        Route("/ui/actions", ui_actions, methods=["POST"]),
        Route("/ui/presence", ui_presence, methods=["POST"]),
        Route("/ui/digest/deliver", ui_digest_deliver, methods=["POST"]),
        Route("/ui/digest/mark-read", ui_digest_mark_read, methods=["POST"]),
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
