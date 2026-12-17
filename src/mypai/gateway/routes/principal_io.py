"""Principal I/O routes: notifications, reactions, approvals, asks, presence, park, conversations."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mypai.gateway.context import GatewayContext
from mypai.gateway.formatting import (
    format_markdown_for_signal,
    format_spoiler_block,
    format_structured_card,
)
from mypai.gateway.schemas import (
    ApprovalCreateRequest,
    ApprovalResolveRequest,
    AskAnswerRequest,
    AskCreateRequest,
    ConversationStartRequest,
    DesktopDismissedRequest,
    DesktopPresenceUpdateRequest,
    ManualDndRequest,
    NotificationRequest,
    ReactionRequest,
    resolve_caller_meta,
    resolve_session_meta,
    strip_reserved_metadata,
    validate_notification_attachment,
)

log = logging.getLogger(__name__)


def build_principal_io_routes(ctx: GatewayContext) -> list[Route]:
    """Build /v1/{notifications,reactions,approvals,asks,desktop,conversations,presence,park,unpark,deferred}."""

    async def create_notification(request: Request) -> JSONResponse:
        try:
            body = NotificationRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        eff_source, eff_type, eff_llm = resolve_caller_meta(
            request,
            source=body.source,
            caller_type=body.caller_type,
            llm=body.llm,
        )
        ui_surface = body.ui_surface

        effective_mode = body.mode
        if effective_mode == "text" and body.title:
            effective_mode = "structured"
        elif effective_mode == "text" and body.markdown:
            effective_mode = "markdown"

        has_voice = bool(body.voice_text.strip())
        if effective_mode == "structured":
            if not body.title or not body.title.strip():
                return JSONResponse(
                    {"error": "title is required when mode='structured'"}, status_code=422
                )
            rendered = format_structured_card(
                title=body.title,
                description=body.description or body.text,
                icon=body.icon,
                fields=body.fields,
                footer=body.footer,
                spoiler=body.spoiler,
            )
            text_mode = "styled"
        elif effective_mode == "markdown":
            if not body.text.strip() and not body.attachments and not has_voice:
                return JSONResponse(
                    {"error": "text, attachments, or voice_text is required"}, status_code=422
                )
            rendered = format_markdown_for_signal(body.text) if body.text else ""
            if body.spoiler:
                sp = format_spoiler_block(body.spoiler)
                rendered = f"{rendered}\n\n{sp}".strip() if rendered else sp
            text_mode = "styled"
        else:
            if not body.text.strip() and not body.attachments and not has_voice:
                return JSONResponse(
                    {"error": "text, attachments, or voice_text is required"}, status_code=422
                )
            rendered = body.text
            if body.spoiler:
                sp = format_spoiler_block(body.spoiler)
                rendered = f"{rendered}\n\n{sp}".strip() if rendered else sp
            text_mode = "normal"

        validated_attachments: list[str] = []
        for raw_att in body.attachments:
            try:
                validated_attachments.append(
                    validate_notification_attachment(raw_att, config=ctx.config)
                )
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=422)

        all_attachments = list(validated_attachments)
        tts_path: Path | None = None
        try:
            if has_voice:
                if ctx.media is None:
                    return JSONResponse(
                        {"error": "Media pipeline not configured for voice_text"}, status_code=503
                    )
                try:
                    tts_path = await ctx.media.synthesize_tts(
                        body.voice_text.strip(),
                        voice=body.voice,
                        model=body.voice_model,
                    )
                except Exception as exc:
                    return JSONResponse(
                        {"error": f"Local TTS synthesis failed: {exc}"},
                        status_code=502,
                    )
                all_attachments.insert(0, str(tts_path))

            idem = body.idempotency_key or request.headers.get("idempotency-key")
            summary_text = rendered or f"[voice note] {body.voice_text.strip()}"
            attributed = bool(
                ctx.chat is not None
                and ctx.chat.is_busy
                and ctx.chat.note_outbound_reply(summary_text, source=eff_source)
            )
            event_payload: dict[str, Any] = {"mode": effective_mode}
            if has_voice:
                event_payload["voice"] = True
            if ui_surface is not None:
                event_payload["ui_surface"] = ui_surface

            eff_sid, eff_title = resolve_session_meta(
                request,
                session_id=body.session_id,
                session_title=body.session_title,
            )
            if ctx.routing is not None:
                out = await ctx.routing.route_notification(
                    rendered_text=rendered,
                    title=body.title,
                    source=eff_source,
                    priority=body.priority,
                    mode=effective_mode,
                    text_mode=text_mode,
                    attachments=all_attachments,
                    idempotency_key=idem,
                    # Active Signal chat replies and TTS audio notes always route to Signal
                    force_signal=attributed or has_voice,
                    ui_surface=ui_surface,
                    caller_type=eff_type,
                    llm=eff_llm,
                    session_id=eff_sid,
                    session_title=eff_title,
                    icon=body.icon,
                    description=body.description or body.text,
                    fields=body.fields,
                    footer=body.footer,
                )
                if has_voice:
                    out["voice"] = True
                if not attributed and not out.get("deferred") and ctx.db is not None:
                    try:
                        await ctx.db.insert_gateway_event(
                            event_kind="notify",
                            source=eff_source,
                            channel=str(out.get("channel") or ctx.channel.name),
                            summary=f"[notify:{eff_source}] {summary_text[:400]}",
                            payload={**event_payload, "sent_ts": out.get("sent_ts")},
                            caller_type=eff_type,
                            llm=eff_llm,
                            session_id=eff_sid,
                            session_title=eff_title,
                            ttl_seconds=ctx.config.gateway_event_ttl_seconds,
                        )
                    except Exception:
                        log.debug("Failed to record notify gateway event", exc_info=True)
                return JSONResponse(out)

            res = await ctx.channel.send_message(
                rendered,
                attachments=all_attachments,
                idempotency_key=idem,
                text_mode=text_mode,
            )
            if not attributed and ctx.db is not None:
                try:
                    await ctx.db.insert_gateway_event(
                        event_kind="notify",
                        source=eff_source,
                        channel=ctx.channel.name,
                        summary=f"[notify:{eff_source}] {summary_text[:400]}",
                        payload={**event_payload, "sent_ts": res.sent_ts},
                        caller_type=eff_type,
                        llm=eff_llm,
                        session_id=eff_sid,
                        session_title=eff_title,
                        ttl_seconds=ctx.config.gateway_event_ttl_seconds,
                    )
                except Exception:
                    log.debug("Failed to record notify gateway event", exc_info=True)
            out_plain: dict[str, Any] = {
                "ok": True,
                "mode": effective_mode,
                "channel": res.channel,
                "sent_ts": res.sent_ts,
                "chunks": res.chunks,
                "deduplicated": res.deduplicated,
            }
            if has_voice:
                out_plain["voice"] = True
            if ui_surface is not None:
                out_plain["ui_surface"] = ui_surface
            return JSONResponse(out_plain)
        finally:
            if tts_path is not None:
                try:
                    tts_path.unlink(missing_ok=True)
                except OSError:
                    pass

    async def list_notifications(request: Request) -> JSONResponse:
        if ctx.routing is None:
            return JSONResponse({"notifications": []})
        include_all = request.query_params.get("all", "").lower() in ("1", "true", "yes")
        items = await ctx.routing.list_deferred_notifications(include_delivered=include_all)
        return JSONResponse({"notifications": items})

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
        eff_sid, eff_title = resolve_session_meta(
            request,
            session_id=body.session_id,
            session_title=body.session_title,
            metadata=clean_metadata,
        )
        if ctx.routing is not None:
            approval = await ctx.routing.route_approval(
                source=eff_source,
                title=body.title,
                summary=body.summary,
                risk=body.risk,
                mode=body.mode,
                ttl_seconds=body.ttl_seconds,
                callback_url=body.callback_url,
                action_hash=body.action_hash,
                idempotency_key=idem,
                metadata=clean_metadata,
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
                callback_url=body.callback_url,
                action_hash=body.action_hash,
                idempotency_key=idem,
                metadata=clean_metadata,
                session_id=eff_sid,
                session_title=eff_title,
            )

        if approval.get("status") == "pending" and ctx.db is not None:
            try:
                await ctx.db.insert_gateway_event(
                    event_kind="approval",
                    source=eff_source,
                    channel=str(approval.get("routing_target") or ctx.channel.name),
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
                else ctx.config.approval_default_ttl_seconds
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
        eff_sid, eff_title = resolve_session_meta(
            request,
            session_id=body.session_id,
            session_title=body.session_title,
            metadata=meta,
        )
        if ui_surface is not None:
            meta["ui_surface"] = ui_surface

        if ctx.routing is not None:
            res = await ctx.routing.route_ask(
                source=eff_source,
                question=body.question,
                options=body.options,
                allow_multiple=body.allow_multiple,
                free_text=body.free_text,
                default_option=body.default_option,
                mode=body.mode,
                ttl_seconds=body.ttl_seconds,
                idempotency_key=idem,
                metadata=meta,
                ui_surface=ui_surface,
                caller_type=eff_type,
                llm=eff_llm,
                session_id=eff_sid,
                session_title=eff_title,
            )
            if ctx.chat is not None and ctx.chat.is_busy:
                ctx.chat.note_outbound_reply(f"[Question] {body.question}", source=eff_source)
            code = 202 if res.get("status") in ("parked", "pending") else 200
            return JSONResponse(res, status_code=code)

        if ctx.polls is None:
            return JSONResponse({"error": "Ask service not configured"}, status_code=503)
        try:
            ask = await ctx.polls.create_poll(
                source=eff_source,
                question=body.question,
                options=body.options,
                allow_multiple=body.allow_multiple,
                default_option=body.default_option,
                ttl_seconds=body.ttl_seconds,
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
                    channel=ctx.channel.name,
                    summary=f"[ask:{ask['id']}] {body.question} ({', '.join(body.options)})",
                    payload={"ask_id": ask["id"], "options": body.options},
                    caller_type=eff_type,
                    llm=eff_llm,
                    session_id=eff_sid,
                    session_title=eff_title,
                    ttl_seconds=ctx.config.gateway_event_ttl_seconds,
                )
            except Exception:
                log.debug("Failed to record approval gateway event", exc_info=True)

        if body.mode == "wait":
            ttl = (
                body.ttl_seconds
                if body.ttl_seconds is not None
                else ctx.config.approval_default_ttl_seconds
            )
            final = await ctx.polls.wait_for_resolution(
                ask["id"],
                timeout_seconds=float(ttl) + 2.0,
            )
            return JSONResponse(final, status_code=200)
        return JSONResponse(ask, status_code=202)

    async def list_asks(request: Request) -> JSONResponse:
        if ctx.polls is None:
            return JSONResponse({"asks": []})
        status = request.query_params.get("status")
        items = await ctx.polls.list_polls(status=status)
        return JSONResponse({"asks": items})

    async def get_ask(request: Request) -> JSONResponse:
        if ctx.polls is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        ask_id = request.path_params["ask_id"]
        item = await ctx.polls.get_poll(ask_id)
        if item is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        return JSONResponse(item)

    async def cancel_ask(request: Request) -> JSONResponse:
        if ctx.polls is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        ask_id = request.path_params["ask_id"]
        closed = await ctx.polls.close_poll(ask_id, status="cancelled", resolved_by="api:cancel")
        if closed is None:
            existing = await ctx.polls.get_poll(ask_id)
            if existing is None:
                return JSONResponse({"error": "Not found"}, status_code=404)
            return JSONResponse(
                {"error": "Ask already finalized", "ask": existing},
                status_code=409,
            )
        ctx.event_bus.publish("asks", {"request_id": ask_id, "status": "cancelled"})
        return JSONResponse(closed)

    async def list_conversations(_request: Request) -> JSONResponse:
        if ctx.db is None or not hasattr(ctx.db, "list_open_conversation_seeds"):
            return JSONResponse({"conversations": []})
        rows = await ctx.db.list_open_conversation_seeds()
        items: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            for key in ("created_at", "expires_at"):
                val = item.get(key)
                if isinstance(val, datetime):
                    item[key] = val.astimezone(timezone.utc).isoformat()
            items.append(item)
        return JSONResponse({"conversations": items})

    async def start_conversation(request: Request) -> JSONResponse:
        try:
            body = ConversationStartRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        eff_source, eff_type, eff_llm = resolve_caller_meta(
            request,
            source=body.source,
            caller_type=body.caller_type,
            llm=body.llm,
            default_source="lifeos",
        )
        eff_sid, eff_title = resolve_session_meta(
            request,
            session_id=body.session_id,
            session_title=body.session_title,
        )
        idem = body.idempotency_key or request.headers.get("idempotency-key")
        rendered_msg = format_markdown_for_signal(body.message) if body.markdown else body.message
        res = await ctx.channel.send_message(
            rendered_msg,
            idempotency_key=idem,
            text_mode="styled" if body.markdown else "normal",
        )
        ttl = (
            body.ttl_seconds
            if body.ttl_seconds is not None
            else ctx.config.seed_default_ttl_seconds
        )

        seed_id: int | None = None
        if res.sent_ts is not None:
            seed_id = await ctx.db.insert_conversation_seed(
                sent_ts=res.sent_ts,
                channel=res.channel,
                source=eff_source,
                topic=body.topic,
                message=body.message,
                context_ref=body.context_ref,
                ttl_seconds=float(ttl),
            )
            if not res.deduplicated:
                try:
                    await ctx.db.insert_gateway_event(
                        event_kind="conversation_start",
                        source=eff_source,
                        channel=res.channel,
                        summary=f"[conversation:{eff_source}] {body.topic}: {body.message[:240]}",
                        payload={"seed_id": seed_id, "topic": body.topic, "sent_ts": res.sent_ts},
                        caller_type=eff_type,
                        llm=eff_llm,
                        session_id=eff_sid,
                        session_title=eff_title,
                        ttl_seconds=ctx.config.gateway_event_ttl_seconds,
                    )
                except Exception:
                    pass
        return JSONResponse(
            {
                "ok": True,
                "seed_id": seed_id,
                "sent_ts": res.sent_ts,
                "topic": body.topic,
                "deduplicated": res.deduplicated,
            },
            status_code=201,
        )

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

    async def answer_ask(request: Request) -> JSONResponse:
        if ctx.polls is None:
            return JSONResponse({"error": "Ask service not configured"}, status_code=503)
        ask_id = request.path_params["ask_id"]
        try:
            body = AskAnswerRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        res = await ctx.polls.answer_poll(
            ask_id,
            selected_options=body.selected_options,
            answer=body.answer,
            answers=body.answers,
            resolved_by=body.resolved_by,
        )
        if res is None:
            return JSONResponse(
                {"error": f"Ask {ask_id} not found or already resolved"}, status_code=409
            )
        ctx.event_bus.publish("asks", {"request_id": ask_id, "status": res.get("status")})
        return JSONResponse(res)

    async def desktop_dismissed(request: Request) -> JSONResponse:
        if ctx.routing is None:
            return JSONResponse({"error": "Routing engine not configured"}, status_code=503)
        try:
            body = DesktopDismissedRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        return JSONResponse(
            await ctx.routing.handle_desktop_dismissed(request_id=body.request_id, kind=body.kind)
        )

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
        return JSONResponse(
            await ctx.routing.park_pending(reason=reason, request_id=request_id, note=note)
        )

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
        return JSONResponse(await ctx.routing.unpark_all(trigger=trigger))

    async def list_deferred(request: Request) -> JSONResponse:
        if ctx.routing is None:
            return JSONResponse({"deferred": []})
        include_all = request.query_params.get("all", "").lower() in ("1", "true", "yes")
        items = await ctx.routing.list_deferred_notifications(include_delivered=include_all)
        return JSONResponse({"deferred": items})

    return [
        Route("/v1/notifications", create_notification, methods=["POST"]),
        Route("/v1/notifications", list_notifications, methods=["GET"]),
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
        Route("/v1/conversations", list_conversations, methods=["GET"]),
        Route("/v1/conversations/start", start_conversation, methods=["POST"]),
        Route("/v1/presence", get_presence, methods=["GET"]),
        Route("/v1/presence/desktop", update_desktop_presence, methods=["POST"]),
        Route("/v1/presence/dnd", set_dnd, methods=["POST"]),
        Route("/v1/park", park_requests, methods=["POST"]),
        Route("/v1/unpark", unpark_requests, methods=["POST"]),
        Route("/v1/deferred", list_deferred, methods=["GET"]),
    ]
