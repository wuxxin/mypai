"""Principal I/O routes: informs, attachments, reactions, approvals, asks, presence, park/unpark."""

from __future__ import annotations

import json
import logging

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from mypai.gateway.context import GatewayContext
from mypai.gateway.schemas import (
    ApprovalCreateRequest,
    ApprovalResolveRequest,
    AskAnswerRequest,
    AskCreateRequest,
    DesktopDismissedRequest,
    DesktopPresenceUpdateRequest,
    InformCreateRequest,
    InformReactRequest,
    InformReadRequest,
    ManualDndRequest,
    ReactionRequest,
    resolve_caller_meta,
    resolve_session_meta,
    strip_reserved_metadata,
)

log = logging.getLogger(__name__)


def build_principal_io_routes(ctx: GatewayContext) -> list[Route]:
    """Build /v1/{informs,attachments,reactions,approvals,asks,desktop,presence,park,unpark}."""

    async def create_inform(request: Request) -> JSONResponse:
        if ctx.informs is None:
            return JSONResponse({"error": "Inform service not configured"}, status_code=503)
        try:
            body = InformCreateRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        eff_source, eff_type, eff_llm = resolve_caller_meta(
            request,
            source=body.source,
            caller_type=body.caller_type,
            llm=body.llm,
        )
        eff_sid, eff_title, eff_name = resolve_session_meta(
            request,
            session_id=body.session_id,
            session_title=body.session_title,
            session_name=body.session_name,
        )
        idem = body.idempotency_key or request.headers.get("idempotency-key")
        meta = strip_reserved_metadata(body.metadata)
        if eff_name and "session" not in meta:
            meta["session"] = eff_name

        summary_text = body.body.strip() or (
            f"[voice note] {body.voice_text.strip()}"
            if body.voice_text
            else (body.title or "inform")
        )
        attributed = bool(
            ctx.chat is not None
            and ctx.chat.is_busy
            and ctx.chat.note_outbound_reply(summary_text, source=eff_source)
        )

        try:
            result = await ctx.informs.create_inform(
                body=body.body,
                title=body.title,
                fields=body.fields,
                tier=body.tier,
                interaction_mode=body.interaction_mode,
                reaction_actions=body.reaction_actions,
                follow_up=body.follow_up,
                conversation_seed=(
                    body.conversation_seed.model_dump(mode="json")
                    if body.conversation_seed is not None
                    else None
                ),
                attachments=body.attachments,
                ui_surface=body.ui_surface,
                link_preview=(
                    body.link_preview.model_dump(mode="json")
                    if body.link_preview is not None
                    else None
                ),
                render_preview_card=body.render_preview_card,
                voice_note=body.voice_note,
                view_once=body.view_once,
                no_urgent=body.no_urgent,
                voice_text=body.voice_text,
                voice=body.voice,
                voice_model=body.voice_model,
                target_channel=body.target_channel,
                unread_timeout_seconds=body.unread_timeout_seconds,
                on_unread_timeout=body.on_unread_timeout,
                unread_timeout_action=body.unread_timeout_action,
                source=eff_source,
                caller_type=eff_type,
                llm=eff_llm,
                session_id=eff_sid,
                session_title=eff_title,
                idempotency_key=idem,
                metadata=meta,
                force_messenger=attributed,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)
        except Exception as exc:
            log.warning("Failed to create inform: %s", exc, exc_info=True)
            return JSONResponse({"error": f"Inform creation failed: {exc}"}, status_code=502)

        payload = {
            "ok": True,
            "inform_id": result["inform_id"],
            "routing_target": result["routing_target"],
            "routing_reason": result["routing_reason"],
            "delivery_status": result["delivery_status"],
            "attachment_ids": result["attachment_ids"],
            "deduplicated": result["deduplicated"],
        }
        if getattr(ctx.informs, "_event_bus", None) is not ctx.event_bus:
            ctx.event_bus.publish(
                "informs",
                {
                    "inform_id": result["inform_id"],
                    "delivery_status": result["delivery_status"],
                },
            )
        status_code = 200 if result.get("deduplicated") else 201
        return JSONResponse(payload, status_code=status_code)

    async def list_informs(request: Request) -> JSONResponse:
        if ctx.informs is None:
            return JSONResponse({"informs": []})
        unread_only = request.query_params.get("unread", "").lower() in ("1", "true", "yes")
        delivery_status = request.query_params.get("delivery_status") or None
        tier = request.query_params.get("tier") or None
        try:
            limit = int(request.query_params.get("limit", "50"))
        except ValueError:
            limit = 50
        items = await ctx.informs.list_informs(
            unread_only=unread_only,
            delivery_status=delivery_status,
            tier=tier,
            limit=limit,
        )
        return JSONResponse({"informs": items})

    async def get_inform(request: Request) -> JSONResponse:
        if ctx.informs is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        inform_id = request.path_params["inform_id"]
        item = await ctx.informs.get_inform(inform_id)
        if item is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        return JSONResponse(item)

    async def delete_inform(request: Request) -> JSONResponse:
        if ctx.informs is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        inform_id = request.path_params["inform_id"]
        deleted = await ctx.informs.delete_inform(inform_id)
        if not deleted:
            return JSONResponse({"error": "Not found"}, status_code=404)
        if getattr(ctx.informs, "_event_bus", None) is not ctx.event_bus:
            ctx.event_bus.publish("informs", {"inform_id": inform_id, "deleted": True})
        return JSONResponse({"ok": True, "inform_id": inform_id})

    async def mark_inform_read(request: Request) -> JSONResponse:
        if ctx.informs is None:
            return JSONResponse({"error": "Inform service not configured"}, status_code=503)
        inform_id = request.path_params["inform_id"]
        raw = await request.body()
        if raw.strip():
            try:
                body = InformReadRequest.model_validate(json.loads(raw.decode("utf-8")))
            except (ValidationError, ValueError) as exc:
                return JSONResponse({"error": str(exc)}, status_code=422)
        else:
            body = InformReadRequest()
        updated = await ctx.informs.mark_read(
            inform_id,
            read_channel=body.read_channel,
            actor=body.actor,
        )
        if updated is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        if getattr(ctx.informs, "_event_bus", None) is not ctx.event_bus:
            ctx.event_bus.publish(
                "informs",
                {"inform_id": inform_id, "read": True, "channel": body.read_channel},
            )
        return JSONResponse({"ok": True, "inform": updated})

    async def react_inform(request: Request) -> JSONResponse:
        if ctx.informs is None:
            return JSONResponse({"error": "Inform service not configured"}, status_code=503)
        inform_id = request.path_params["inform_id"]
        try:
            body = InformReactRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        res = await ctx.informs.react(inform_id, emoji=body.emoji, channel=body.channel)
        if res is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        if getattr(ctx.informs, "_event_bus", None) is not ctx.event_bus:
            ctx.event_bus.publish(
                "informs",
                {"inform_id": inform_id, "reacted_emoji": body.emoji, "channel": body.channel},
            )
        return JSONResponse(res)

    async def get_attachment(request: Request) -> Response:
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
        return Response(
            content=data,
            media_type=rec.mime_type,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Disposition": f'attachment; filename="{rec.filename}"',
                "Cache-Control": "private, no-store",
            },
        )

    async def send_reaction(request: Request) -> JSONResponse:
        try:
            body = ReactionRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        target_ts = body.target_ts
        if target_ts is None and ctx.chat is not None:
            target_ts = ctx.chat.last_inbound_envelope_ts
        if target_ts is None:
            return JSONResponse(
                {"error": "target_ts is required when no recent inbound message exists"},
                status_code=400,
            )
        if body.remove:
            await ctx.channel.remove_reaction(body.emoji, int(target_ts))
            return JSONResponse(
                {"ok": True, "emoji": body.emoji, "target_ts": int(target_ts), "removed": True}
            )
        await ctx.channel.send_reaction(body.emoji, int(target_ts))
        return JSONResponse({"ok": True, "emoji": body.emoji, "target_ts": int(target_ts)})

    async def create_approval(request: Request) -> JSONResponse:
        try:
            body = ApprovalCreateRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        eff_source, eff_type, eff_llm = resolve_caller_meta(
            request,
            source=body.source,
            caller_type=body.caller_type,
            llm=body.llm,
        )
        idem = body.idempotency_key or request.headers.get("idempotency-key")
        clean_metadata = strip_reserved_metadata(body.metadata)
        eff_sid, eff_title, eff_name = resolve_session_meta(
            request,
            session_id=body.session_id,
            session_title=body.session_title,
            session_name=body.session_name,
        )
        if eff_name and "session" not in clean_metadata:
            clean_metadata["session"] = eff_name

        try:
            if ctx.routing is not None:
                approval = await ctx.routing.route_approval(
                    source=eff_source,
                    title=body.title,
                    summary=body.summary,
                    risk=body.risk,
                    mode=body.mode,
                    ttl_seconds=body.ttl_seconds,
                    target_channel=body.target_channel,
                    on_timeout=body.on_timeout,
                    max_parked_seconds=body.max_parked_seconds,
                    callback_url=body.callback_url,
                    action_hash=body.action_hash,
                    idempotency_key=idem,
                    metadata=clean_metadata,
                    ui_surface=body.ui_surface,
                    caller_type=eff_type,
                    llm=eff_llm,
                    session_id=eff_sid,
                    session_title=eff_title,
                )
            else:
                approval = await ctx.approvals.create_approval(
                    source=eff_source,
                    title=body.title,
                    summary=body.summary,
                    risk=body.risk,
                    mode=body.mode,
                    ttl_seconds=body.ttl_seconds,
                    target_channel=body.target_channel,
                    on_timeout=body.on_timeout,
                    max_parked_seconds=body.max_parked_seconds,
                    callback_url=body.callback_url,
                    action_hash=body.action_hash,
                    idempotency_key=idem,
                    metadata=clean_metadata,
                    ui_surface=body.ui_surface,
                    session_id=eff_sid,
                    session_title=eff_title,
                )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        if approval.get("status") == "pending" and ctx.db is not None:
            try:
                await ctx.db.insert_gateway_event(
                    event_kind="approval",
                    source=eff_source,
                    channel=str(approval.get("routing_target") or "messenger"),
                    summary=(
                        f"[approval:{approval['id']} pending] {body.title} "
                        f"(source={eff_source}, risk={approval.get('risk', body.risk)})"
                    ),
                    payload={
                        "approval_id": approval["id"],
                        "risk": approval.get("risk", body.risk),
                        "status": "pending",
                    },
                    caller_type=eff_type,
                    llm=eff_llm,
                    session_id=eff_sid,
                    session_title=eff_title,
                    ttl_seconds=ctx.config.gateway_event_ttl_seconds,
                )
            except Exception:
                log.debug("Failed to record approval gateway event", exc_info=True)

        ctx.event_bus.publish(
            "approvals", {"request_id": approval.get("id"), "status": approval.get("status")}
        )
        if approval.get("status") != "pending":
            status_code = 202 if approval.get("status") == "parked" else 200
            return JSONResponse(approval, status_code=status_code)

        if body.mode == "wait":
            ttl = (
                body.ttl_seconds
                if body.ttl_seconds is not None
                else ctx.config.routing.default_approval_ttl_seconds
            )
            final = await ctx.approvals.wait_for_resolution(
                approval["id"],
                timeout_seconds=float(ttl) + 2.0,
            )
            return JSONResponse(final, status_code=200)
        return JSONResponse(approval, status_code=202)

    async def list_approvals(request: Request) -> JSONResponse:
        status = request.query_params.get("status")
        items = await ctx.approvals.list_approvals(status=status)
        return JSONResponse({"approvals": items})

    async def get_approval(request: Request) -> JSONResponse:
        approval_id = request.path_params["approval_id"]
        item = await ctx.approvals.get_approval(approval_id)
        if item is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        return JSONResponse(item)

    async def resolve_approval(request: Request) -> JSONResponse:
        approval_id = request.path_params["approval_id"]
        try:
            body = ApprovalResolveRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        resolved = await ctx.approvals.resolve_approval(
            approval_id,
            decision=body.decision,
            resolved_by=body.resolved_by,
            note=body.note,
        )
        if resolved is None:
            existing = await ctx.approvals.get_approval(approval_id)
            if existing is None:
                return JSONResponse({"error": "Not found"}, status_code=404)
            return JSONResponse(
                {"error": "Approval already finalized", "approval": existing},
                status_code=409,
            )
        if ctx.presence is not None and body.resolved_by.startswith(("desktop", "ui", "terminal")):
            ctx.presence.record_interaction("desktop")
        ctx.event_bus.publish(
            "approvals", {"request_id": approval_id, "status": resolved.get("status")}
        )
        return JSONResponse(resolved)

    async def cancel_approval(request: Request) -> JSONResponse:
        approval_id = request.path_params["approval_id"]
        resolved = await ctx.approvals.resolve_approval(
            approval_id,
            decision="cancelled",
            resolved_by="api:cancel",
        )
        if resolved is None:
            existing = await ctx.approvals.get_approval(approval_id)
            if existing is None:
                return JSONResponse({"error": "Not found"}, status_code=404)
            return JSONResponse(
                {"error": "Approval already finalized", "approval": existing},
                status_code=409,
            )
        ctx.event_bus.publish("approvals", {"request_id": approval_id, "status": "cancelled"})
        return JSONResponse(resolved)

    async def create_ask(request: Request) -> JSONResponse:
        try:
            body = AskCreateRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        eff_source, eff_type, eff_llm = resolve_caller_meta(
            request,
            source=body.source,
            caller_type=body.caller_type,
            llm=body.llm,
        )
        ui_surface = body.ui_surface
        idem = body.idempotency_key or request.headers.get("idempotency-key")
        meta = strip_reserved_metadata(body.metadata)
        eff_sid, eff_title, eff_name = resolve_session_meta(
            request,
            session_id=body.session_id,
            session_title=body.session_title,
            session_name=body.session_name,
        )
        if eff_name and "session" not in meta:
            meta["session"] = eff_name

        if ctx.routing is not None:
            try:
                res = await ctx.routing.route_ask(
                    source=eff_source,
                    question=body.question,
                    options=body.options,
                    allow_multiple=body.allow_multiple,
                    free_text=body.free_text,
                    default_option=body.default_option,
                    mode=body.mode,
                    ttl_seconds=body.ttl_seconds,
                    target_channel=body.target_channel,
                    on_timeout=body.on_timeout,
                    max_parked_seconds=body.max_parked_seconds,
                    idempotency_key=idem,
                    metadata=meta,
                    ui_surface=ui_surface,
                    caller_type=eff_type,
                    llm=eff_llm,
                    session_id=eff_sid,
                    session_title=eff_title,
                )
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=422)
            if ctx.chat is not None and ctx.chat.is_busy:
                ctx.chat.note_outbound_reply(f"[Question] {body.question}", source=eff_source)
            ctx.event_bus.publish(
                "asks", {"request_id": res.get("id"), "status": res.get("status")}
            )
            code = 202 if res.get("status") in ("parked", "pending") else 200
            return JSONResponse(res, status_code=code)

        if ctx.asks is None:
            return JSONResponse({"error": "Ask service not configured"}, status_code=503)
        try:
            ask = await ctx.asks.create_ask(
                source=eff_source,
                question=body.question,
                options=body.options,
                allow_multiple=body.allow_multiple,
                free_text=body.free_text or len(body.options) < 2,
                default_option=body.default_option,
                ttl_seconds=body.ttl_seconds,
                target_channel=body.target_channel,
                on_timeout=body.on_timeout,
                max_parked_seconds=body.max_parked_seconds,
                idempotency_key=idem,
                metadata={**meta, "mode": body.mode},
                ui_surface=ui_surface,
                session_id=eff_sid,
                session_title=eff_title,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        attributed = bool(
            ctx.chat is not None
            and ctx.chat.is_busy
            and ctx.chat.note_outbound_reply(f"[Question] {body.question}", source=eff_source)
        )
        if not attributed and ctx.db is not None:
            try:
                await ctx.db.insert_gateway_event(
                    event_kind="ask",
                    source=eff_source,
                    channel="messenger",
                    summary=f"[ask:{ask['id']}] {body.question} ({', '.join(body.options)})",
                    payload={"ask_id": ask["id"], "options": body.options},
                    caller_type=eff_type,
                    llm=eff_llm,
                    session_id=eff_sid,
                    session_title=eff_title,
                    ttl_seconds=ctx.config.gateway_event_ttl_seconds,
                )
            except Exception:
                log.debug("Failed to record ask gateway event", exc_info=True)

        ctx.event_bus.publish("asks", {"request_id": ask.get("id"), "status": ask.get("status")})
        if body.mode == "wait":
            ttl = (
                body.ttl_seconds
                if body.ttl_seconds is not None
                else ctx.config.routing.default_approval_ttl_seconds
            )
            final = await ctx.asks.wait_for_resolution(
                ask["id"],
                timeout_seconds=float(ttl) + 2.0,
            )
            return JSONResponse(final, status_code=200)
        return JSONResponse(ask, status_code=202)

    async def list_asks(request: Request) -> JSONResponse:
        if ctx.asks is None:
            return JSONResponse({"asks": []})
        status = request.query_params.get("status")
        items = await ctx.asks.list_asks(status=status)
        return JSONResponse({"asks": items})

    async def get_ask(request: Request) -> JSONResponse:
        if ctx.asks is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        ask_id = request.path_params["ask_id"]
        item = await ctx.asks.get_ask(ask_id)
        if item is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        return JSONResponse(item)

    async def answer_ask(request: Request) -> JSONResponse:
        if ctx.asks is None:
            return JSONResponse({"error": "Ask service not configured"}, status_code=503)
        ask_id = request.path_params["ask_id"]
        try:
            body = AskAnswerRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        res = await ctx.asks.answer_ask(
            ask_id,
            selected_options=body.selected_options,
            answer=body.answer,
            form_answers=body.form_answers,
            resolved_by=body.resolved_by,
        )
        if res is None:
            return JSONResponse(
                {"error": f"Ask {ask_id} not found or already resolved"}, status_code=409
            )
        if ctx.presence is not None and body.resolved_by.startswith(("desktop", "ui", "terminal")):
            ctx.presence.record_interaction("desktop")
        ctx.event_bus.publish("asks", {"request_id": ask_id, "status": res.get("status")})
        return JSONResponse(res)

    async def cancel_ask(request: Request) -> JSONResponse:
        if ctx.asks is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        ask_id = request.path_params["ask_id"]
        closed = await ctx.asks.close_ask(ask_id, status="cancelled", resolved_by="api:cancel")
        if closed is None:
            existing = await ctx.asks.get_ask(ask_id)
            if existing is None:
                return JSONResponse({"error": "Not found"}, status_code=404)
            return JSONResponse(
                {"error": "Ask already finalized", "ask": existing},
                status_code=409,
            )
        ctx.event_bus.publish("asks", {"request_id": ask_id, "status": "cancelled"})
        return JSONResponse(closed)

    async def get_presence(_request: Request) -> JSONResponse:
        if ctx.presence is None:
            return JSONResponse({"error": "Presence state not configured"}, status_code=503)
        return JSONResponse(ctx.presence.snapshot())

    async def update_desktop_presence(request: Request) -> JSONResponse:
        if ctx.presence is None:
            return JSONResponse({"error": "Presence state not configured"}, status_code=503)
        try:
            body = DesktopPresenceUpdateRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        before = ctx.presence.routing_signature()
        returned = ctx.presence.update_desktop_state(
            active=body.active,
            idle_ms=body.idle_ms,
            locked=body.locked,
            dnd=body.dnd,
            connected=body.connected,
        )
        snap = ctx.presence.snapshot()
        snap["returned_from_afk"] = returned
        if ctx.presence.routing_signature() != before:
            ctx.event_bus.publish("presence", snap)
        return JSONResponse(snap)

    async def set_dnd(request: Request) -> JSONResponse:
        if ctx.presence is None:
            return JSONResponse({"error": "Presence state not configured"}, status_code=503)
        try:
            body = ManualDndRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        snap = ctx.presence.set_manual_dnd(body.enabled, duration_seconds=body.duration_seconds)
        ctx.event_bus.publish("presence", snap)
        return JSONResponse(snap)

    async def desktop_dismissed(request: Request) -> JSONResponse:
        try:
            body = DesktopDismissedRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        if body.kind == "status_pad":
            if ctx.status_pad is None:
                return JSONResponse({"ok": True, "status_pad": "unconfigured"})
            res = await ctx.status_pad.handle_dismissed(
                reason=body.reason,
                notification_id=body.notification_id,
            )
            ctx.event_bus.publish(
                "presence",
                {"action": "status_pad_dismissed", "notification_id": body.notification_id},
            )
            return JSONResponse(res)
        if ctx.routing is None:
            return JSONResponse({"error": "Routing engine not configured"}, status_code=503)
        dismissed_res = await ctx.routing.handle_desktop_dismissed(
            request_id=body.request_id, kind=body.kind
        )
        topic = "approvals" if body.kind == "approval" else "asks"
        ctx.event_bus.publish(
            topic,
            {"action": "desktop_dismissed", "request_id": body.request_id, "kind": body.kind},
        )
        return JSONResponse(dismissed_res)

    async def park_requests(request: Request) -> JSONResponse:
        if ctx.routing is None:
            return JSONResponse({"error": "Routing engine not configured"}, status_code=503)
        request_id: str | None = None
        reason = "api"
        note: str | None = None
        raw = await request.body()
        if raw.strip():
            try:
                data = json.loads(raw.decode("utf-8"))
                if not isinstance(data, dict):
                    return JSONResponse({"error": "Expected JSON object"}, status_code=422)
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=422)
            if data.get("request_id"):
                request_id = str(data["request_id"]).strip() or None
            if data.get("reason"):
                reason = str(data["reason"]).strip() or "api"
            if data.get("note"):
                note = str(data["note"]).strip() or None
        park_res = await ctx.routing.park_pending(reason=reason, request_id=request_id, note=note)
        ctx.event_bus.publish("approvals", {"action": "park", "request_id": request_id})
        ctx.event_bus.publish("asks", {"action": "park", "request_id": request_id})
        return JSONResponse(park_res)

    async def unpark_requests(request: Request) -> JSONResponse:
        if ctx.routing is None:
            return JSONResponse({"error": "Routing engine not configured"}, status_code=503)
        trigger = "api"
        try:
            body = await request.json()
            if isinstance(body, dict) and isinstance(body.get("trigger"), str):
                cleaned = body["trigger"].strip()
                if cleaned:
                    trigger = cleaned[:64]
        except Exception:
            pass
        unpark_res = await ctx.routing.unpark_all(trigger=trigger)
        ctx.event_bus.publish("approvals", {"action": "unpark", "trigger": trigger})
        ctx.event_bus.publish("asks", {"action": "unpark", "trigger": trigger})
        return JSONResponse(unpark_res)

    return [
        Route("/v1/informs", create_inform, methods=["POST"]),
        Route("/v1/informs", list_informs, methods=["GET"]),
        Route("/v1/informs/{inform_id}", get_inform, methods=["GET"]),
        Route("/v1/informs/{inform_id}", delete_inform, methods=["DELETE"]),
        Route("/v1/informs/{inform_id}/read", mark_inform_read, methods=["POST"]),
        Route("/v1/informs/{inform_id}/react", react_inform, methods=["POST"]),
        Route("/v1/attachments/{attachment_id}", get_attachment, methods=["GET"]),
        Route("/v1/reactions", send_reaction, methods=["POST"]),
        Route("/v1/approvals", create_approval, methods=["POST"]),
        Route("/v1/approvals", list_approvals, methods=["GET"]),
        Route("/v1/approvals/{approval_id}", get_approval, methods=["GET"]),
        Route("/v1/approvals/{approval_id}/resolve", resolve_approval, methods=["POST"]),
        Route("/v1/approvals/{approval_id}", cancel_approval, methods=["DELETE"]),
        Route("/v1/asks", create_ask, methods=["POST"]),
        Route("/v1/asks", list_asks, methods=["GET"]),
        Route("/v1/asks/{ask_id}", get_ask, methods=["GET"]),
        Route("/v1/asks/{ask_id}/answer", answer_ask, methods=["POST"]),
        Route("/v1/asks/{ask_id}", cancel_ask, methods=["DELETE"]),
        Route("/v1/desktop/dismissed", desktop_dismissed, methods=["POST"]),
        Route("/v1/presence", get_presence, methods=["GET"]),
        Route("/v1/presence/desktop", update_desktop_presence, methods=["POST"]),
        Route("/v1/presence/dnd", set_dnd, methods=["POST"]),
        Route("/v1/park", park_requests, methods=["POST"]),
        Route("/v1/unpark", unpark_requests, methods=["POST"]),
    ]
