"""Multi-surface principal-chat HTTP & SSE routes (/v1/chat/* and /ui/chat/*)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any

from pydantic import ValidationError
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from mypai.gateway.chat import PrincipalChatController, resolve_starter_surface
from mypai.gateway.chat_memory import (
    STATE_KEY_FRICTION_CAPTURE,
    append_timeline_fold,
    normalize_source_channel,
    persist_chat_turn,
)
from mypai.gateway.context import GatewayContext
from mypai.gateway.formatting import format_markdown_for_signal
from mypai.gateway.media import StagedAttachment
from mypai.gateway.schemas import (
    ChatSettingsUpdateRequest,
    ChatSourceChannel,
    ChatStarterCreateRequest,
    ChatTurnCreateRequest,
)
from mypai.gateway.slash_commands import (
    SlashCommandEnv,
    execute_slash_command,
    match_slash_command,
    serialize_slash_commands,
)
from mypai.rpc.process import iso_utc

log = logging.getLogger(__name__)


def _serialize_turn_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    created = out.get("created_at")
    if isinstance(created, datetime):
        out["created_at"] = iso_utc(created)
    if not isinstance(out.get("attachments"), list):
        out["attachments"] = []
    if not out.get("kind"):
        out["kind"] = "chat"
    out.setdefault("ref_entity_id", None)
    return out


def _parse_int_param(raw: str | None, *, name: str) -> int | None:
    if raw is None or not raw.strip():
        return None
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Query parameter {name!r} must be an integer") from exc


def _annotate_slash_history(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Annotate persisted gateway slash-command turn pairs with structured metadata on reload."""
    prev_spec_meta: dict[str, Any] | None = None
    prev_channel: str | None = None
    for row in turns:
        role = str(row.get("role") or "")
        sid = str(row.get("session_id") or "")
        ch = str(row.get("source_channel") or "")
        if sid == "gateway" and role == "principal":
            content = str(row.get("content") or "").strip()
            spec = match_slash_command(content)
            if spec is not None:
                parts = content.split(maxsplit=1)
                invoked = parts[0].lower()
                args = parts[1].strip() if len(parts) > 1 else ""
                prev_spec_meta = {
                    "command": spec.name,
                    "invoked_as": invoked,
                    "args": args,
                    "category": spec.category,
                    "ok": True,
                }
                prev_channel = ch
                row["kind"] = "slash_command"
                row["slash_command"] = dict(prev_spec_meta)
                row["meta"] = {"kind": "slash_command", "slash_command": dict(prev_spec_meta)}
                continue
        if (
            sid == "gateway"
            and role == "assistant"
            and prev_spec_meta is not None
            and ch == prev_channel
        ):
            content = str(row.get("content") or "")
            is_ok = not content.lstrip().startswith(("❌", "⚠️"))
            meta_copy = {**prev_spec_meta, "ok": is_ok}
            row["kind"] = "slash_command"
            row["slash_command"] = meta_copy
            row["meta"] = {"kind": "slash_command", "slash_command": meta_copy}
        prev_spec_meta = None
        prev_channel = None
    return turns


def build_chat_routes(ctx: GatewayContext) -> list[Route]:
    """Build Bearer (/v1/chat/*) and WebUI (/ui/chat/*) chat history, commands, turn, upload, and SSE routes."""

    def _commands_payload() -> JSONResponse:
        return JSONResponse(
            {"commands": serialize_slash_commands()},
            headers={"Cache-Control": "no-store"},
        )

    async def _list_turns_payload(request: Request) -> JSONResponse:
        try:
            limit_raw = _parse_int_param(request.query_params.get("limit"), name="limit")
            before_id = _parse_int_param(request.query_params.get("before_id"), name="before_id")
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        limit = max(1, min(limit_raw if limit_raw is not None else 50, 200))
        session_id = request.query_params.get("session_id", "").strip() or None
        query = request.query_params.get("q", "").strip() or None

        if ctx.db is None or not hasattr(ctx.db, "list_chat_turns"):
            return JSONResponse(
                {"turns": [], "has_more": False, "next_before_id": None},
                headers={"Cache-Control": "no-store"},
            )

        fetch_limit = min(limit + 1, 200)
        rows = await ctx.db.list_chat_turns(
            limit=fetch_limit,
            before_id=before_id,
            session_id=session_id,
            query=query,
        )
        has_more = len(rows) > limit
        if has_more:
            rows = rows[1:]
        serialized = _annotate_slash_history([_serialize_turn_row(r) for r in rows])
        next_before_id = int(serialized[0]["id"]) if (has_more and serialized) else None
        return JSONResponse(
            {
                "turns": serialized,
                "has_more": has_more,
                "next_before_id": next_before_id,
            },
            headers={"Cache-Control": "no-store"},
        )

    async def _dispatch_turn(
        request: Request,
        *,
        force_source_channel: ChatSourceChannel | None = None,
        principal_verified: bool = False,
    ) -> JSONResponse:
        try:
            raw_body = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=422)
        if not isinstance(raw_body, dict):
            return JSONResponse({"error": "Request body must be a JSON object"}, status_code=422)

        if force_source_channel is not None:
            requested_ch = str(raw_body.get("source_channel") or "").strip().lower()
            if force_source_channel == "webui" and requested_ch == "gnome-webview":
                raw_body = {**raw_body, "source_channel": "gnome-webview"}
            else:
                raw_body = {**raw_body, "source_channel": force_source_channel}

        try:
            body = ChatTurnCreateRequest.model_validate(raw_body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        # Priority-0 emergency stop on webui/API (`xxx`)
        if principal_verified and body.text.strip().lower() == "xxx":
            if ctx.chat is not None:
                await ctx.chat.abort()
            purge_fn = getattr(ctx.channel, "purge_queue", None)
            if callable(purge_fn):
                purge_fn()
            stop_reply = "ok, stopped, cleared pending sends too, waiting for you."
            return JSONResponse(
                {
                    "ok": True,
                    "kind": "slash_command",
                    "reply": stop_reply,
                    "source_channel": normalize_source_channel(body.source_channel),
                    "aborted": True,
                },
                headers={"Cache-Control": "no-store"},
            )

        # Deterministic 0-LLM execution for known leading `/` commands across all dispatch modes
        # (WebUI/Console composers default to mode='steer', which must still execute slash commands).
        if not body.inform_id and match_slash_command(body.text) is not None:
            norm_src = normalize_source_channel(body.source_channel)
            surface = "ui" if force_source_channel in ("webui", "gnome-webview") else "tty"
            staged_atts: list[StagedAttachment] = []
            if body.attachment_ids and ctx.attachments is not None:
                try:
                    recs = await ctx.attachments.resolve_attachments(
                        list(body.attachment_ids),
                        owner_kind="chat_turn",
                        owner_id=None,
                        source_channel=norm_src,
                    )
                    staged_atts = [
                        StagedAttachment(
                            id=rec.id,
                            channel=norm_src,
                            envelope_ts=0,
                            file_path=ctx.attachments.file_path(rec),
                            mime_type=rec.mime_type,
                            size_bytes=rec.size_bytes,
                        )
                        for rec in recs
                    ]
                except ValueError as exc:
                    return JSONResponse({"error": str(exc)}, status_code=422)

            env = SlashCommandEnv.from_gateway_context(
                ctx,
                surface=surface,
                source_channel=norm_src,
                principal_verified=principal_verified,
            )
            slash_res = await execute_slash_command(
                env,
                body.text,
                attachments=staged_atts,
                allow_unknown=False,
            )
            if slash_res is not None:
                if slash_res.forbidden:
                    log.warning(
                        "Rejected unverified slash command %s on %s (principal_verified=False)",
                        slash_res.command,
                        surface,
                    )
                    slash_meta = slash_res.to_meta_dict()
                    return JSONResponse(
                        {
                            "ok": False,
                            "error": slash_res.reply,
                            "kind": "slash_command",
                            "slash_command": slash_meta,
                            "meta": {"kind": "slash_command", "slash_command": slash_meta},
                        },
                        status_code=403,
                        headers={"Cache-Control": "no-store"},
                    )
                if slash_res.deferred_to_chat:
                    body = body.model_copy(update={"text": slash_res.deferred_text or ""})
                else:
                    if ctx.presence is not None:
                        ctx.presence.record_interaction(norm_src)
                    clean_cmd_text = body.text.strip()
                    principal_turn_id: int | None = None
                    assistant_turn_id: int | None = None
                    if ctx.db is not None and hasattr(ctx.db, "insert_chat_turn"):
                        try:
                            principal_turn_id = await persist_chat_turn(
                                ctx.db,
                                session_id="gateway",
                                source_channel=norm_src,
                                role="principal",
                                content=clean_cmd_text,
                                attachments=[],
                                kind="slash_command",
                            )
                            assistant_turn_id = await persist_chat_turn(
                                ctx.db,
                                session_id="gateway",
                                source_channel=norm_src,
                                role="assistant",
                                content=slash_res.reply,
                                attachments=[],
                                kind="slash_command",
                            )
                        except Exception:
                            log.debug("Could not persist slash-command turn", exc_info=True)

                    slash_meta = slash_res.to_meta_dict()
                    meta_envelope = {"kind": "slash_command", "slash_command": slash_meta}
                    now_iso = iso_utc(datetime.now(timezone.utc))
                    ctx.event_bus.publish(
                        "chat",
                        {
                            "type": "chat_turn_start",
                            "turn_id": principal_turn_id,
                            "session_id": "gateway",
                            "source_channel": norm_src,
                            "text": clean_cmd_text,
                            "attachments": [],
                            "inform_id": None,
                            "kind": "slash_command",
                            "slash_command": slash_meta,
                            "meta": meta_envelope,
                            "ts": now_iso,
                        },
                    )
                    ctx.event_bus.publish(
                        "chat",
                        {
                            "type": "chat_turn_done",
                            "turn_id": assistant_turn_id,
                            "session_id": "gateway",
                            "source_channel": norm_src,
                            "reply": slash_res.reply,
                            "attachments": [],
                            "kind": "slash_command",
                            "slash_command": slash_meta,
                            "meta": meta_envelope,
                            "ts": now_iso,
                        },
                    )
                    return JSONResponse(
                        {
                            "ok": slash_res.ok,
                            "kind": "slash_command",
                            "slash_command": slash_meta,
                            "meta": meta_envelope,
                            "turn_id": principal_turn_id,
                            "assistant_turn_id": assistant_turn_id,
                            "reply": slash_res.reply,
                            "session_id": "gateway",
                            "source_channel": norm_src,
                            "attachments": [],
                        },
                        headers={"Cache-Control": "no-store"},
                    )

        if ctx.chat is None:
            return JSONResponse(
                {"error": "Primary chat session is not configured"},
                status_code=503,
            )

        try:
            if isinstance(ctx.chat, PrincipalChatController) or hasattr(
                ctx.chat, "submit_surface_turn"
            ):
                submit_fn = getattr(ctx.chat, "submit_surface_turn")
                res = await submit_fn(
                    text=body.text,
                    source_channel=body.source_channel,
                    attachment_ids=body.attachment_ids,
                    inform_id=body.inform_id,
                    mode=body.mode,
                )
                if getattr(ctx.chat, "_event_bus", None) is not ctx.event_bus:
                    ctx.event_bus.publish(
                        "chat",
                        {
                            "action": "turn_complete",
                            "source_channel": body.source_channel,
                            "turn_id": res.get("turn_id") if isinstance(res, dict) else None,
                        },
                    )
            else:
                from mypai.gateway.backends import ChatTurnInput

                reply = await ctx.chat.handle_turn(
                    ChatTurnInput(
                        text=body.text,
                        source_channel=body.source_channel,
                        inform_id=body.inform_id,
                    )
                )
                res = {
                    "ok": True,
                    "turn_id": None,
                    "assistant_turn_id": None,
                    "reply": reply or "",
                    "session_id": ctx.chat.status().get("session_id"),
                    "source_channel": body.source_channel,
                }
                ctx.event_bus.publish(
                    "chat",
                    {
                        "action": "turn_complete",
                        "source_channel": body.source_channel,
                        "session_id": res["session_id"],
                    },
                )
            return JSONResponse(res, headers={"Cache-Control": "no-store"})
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        except (RuntimeError, TimeoutError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def v1_list_commands(_request: Request) -> Response:
        return _commands_payload()

    async def v1_list_turns(request: Request) -> Response:
        return await _list_turns_payload(request)

    async def v1_create_turn(request: Request) -> Response:
        principal_verified = bool(getattr(request.state, "principal_verified", False))
        return await _dispatch_turn(request, principal_verified=principal_verified)

    async def v1_chat_stream(request: Request) -> Response:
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
                        if evt.topic == "chat":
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

    async def ui_list_commands(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        return _commands_payload()

    async def ui_list_turns(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        return await _list_turns_payload(request)

    async def ui_create_turn(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        return await _dispatch_turn(request, force_source_channel="webui", principal_verified=True)

    async def ui_upload_attachment(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        if ctx.attachments is None:
            return JSONResponse({"error": "Attachment store not configured"}, status_code=503)

        try:
            form = await request.form()
        except Exception as exc:
            return JSONResponse({"error": f"Invalid multipart upload: {exc}"}, status_code=422)

        upload: UploadFile | None = None
        candidate = form.get("file")
        if isinstance(candidate, UploadFile):
            upload = candidate
        else:
            for val in form.values():
                if isinstance(val, UploadFile):
                    upload = val
                    break

        if upload is None:
            return JSONResponse(
                {"error": "Multipart form field 'file' is required"},
                status_code=422,
            )

        data = await upload.read()
        if not data:
            return JSONResponse({"error": "Uploaded file is empty"}, status_code=422)
        if len(data) > ctx.config.max_attachment_bytes:
            return JSONResponse(
                {
                    "error": (
                        f"Attachment exceeds max size ({len(data)} > {ctx.config.max_attachment_bytes} bytes)"
                    )
                },
                status_code=413,
            )

        try:
            rec = await ctx.attachments.store_bytes(
                data,
                owner_kind="upload",
                owner_id=None,
                source_channel="ui",
                filename=upload.filename,
                mime_type=upload.content_type,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        return JSONResponse(
            {"ok": True, "attachment": rec.to_dict()},
            status_code=201,
            headers={"Cache-Control": "no-store"},
        )

    async def v1_create_starter(request: Request) -> Response:
        try:
            raw_body = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=422)
        if not isinstance(raw_body, dict):
            return JSONResponse({"error": "Request body must be a JSON object"}, status_code=422)
        try:
            body = ChatStarterCreateRequest.model_validate(raw_body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        if ctx.chat is not None and hasattr(ctx.chat, "execute_conversation_starter"):
            try:
                res = await getattr(ctx.chat, "execute_conversation_starter")(
                    topic=body.topic,
                    precomputed_context=body.precomputed_context,
                    opening_message=body.opening_message,
                    preferred_if_unsure=body.preferred_if_unsure,
                    inactivity_threshold_seconds=body.inactivity_threshold_seconds,
                    urgency=body.urgency,
                    source=body.source,
                )
                return JSONResponse(res, headers={"Cache-Control": "no-store"})
            except (RuntimeError, TimeoutError) as exc:
                return JSONResponse({"error": str(exc)}, status_code=502)

        # Fallback when primary chat controller is absent/stubbed and opening_message is provided
        opening = (body.opening_message or "").strip()
        if not opening:
            if ctx.chat is None:
                return JSONResponse(
                    {
                        "error": "Primary chat session is not configured and opening_message is empty"
                    },
                    status_code=503,
                )
            from mypai.gateway.backends import ChatTurnInput

            ctx_snippet = (
                body.precomputed_context
                if isinstance(body.precomputed_context, str)
                else json.dumps(body.precomputed_context, ensure_ascii=False)
                if body.precomputed_context
                else ""
            )
            prompt = f"[ConversationStarter: {body.topic}]\n\n{ctx_snippet}".strip()
            opening = (
                await ctx.chat.handle_turn(ChatTurnInput(text=prompt, source_channel="webui"))
                or f"**{body.topic}**"
            )

        surface, routing_reason, notify_allowed = resolve_starter_surface(
            ctx.presence,
            preferred_if_unsure=body.preferred_if_unsure,
            inactivity_threshold_seconds=body.inactivity_threshold_seconds,
            urgency=body.urgency,
        )
        ref_id = f"starter:{body.topic}"
        turn_id = await append_timeline_fold(
            ctx.db,
            ctx.event_bus,
            kind="starter",
            content=opening,
            source_channel=surface,
            ref_entity_id=ref_id,
            role="assistant",
            session_id="gateway",
            meta={
                "topic": body.topic,
                "source": body.source,
                "urgency": body.urgency,
                "routing_reason": routing_reason,
            },
        )
        delivered_signal = False
        delivered_desktop_toast = False
        if notify_allowed:
            if surface == "signal":
                try:
                    send_res = await ctx.channel.send_message(
                        format_markdown_for_signal(opening),
                        text_mode="styled",
                        no_urgent=(body.urgency == "low"),
                    )
                    delivered_signal = send_res.sent_ts is not None or send_res.chunks > 0
                    if (
                        send_res.sent_ts is not None
                        and turn_id is not None
                        and ctx.db is not None
                        and hasattr(ctx.db, "save_message_ref")
                    ):
                        await ctx.db.save_message_ref(
                            channel="messenger",
                            external_id=str(send_res.sent_ts),
                            target_kind="chat_turn",
                            target_id=str(turn_id),
                            is_primary=True,
                        )
                except Exception:
                    log.warning(
                        "Failed to deliver starter %s over Signal", body.topic, exc_info=True
                    )
            else:
                desktop = ctx.desktop_bridge or (
                    getattr(ctx.routing, "desktop_bridge", None)
                    if ctx.routing is not None
                    else None
                )
                if desktop is not None and hasattr(desktop, "send_notification"):
                    try:
                        nid = await desktop.send_notification(
                            title=f"MyPAI · {body.topic}",
                            body=opening[:280],
                            critical=(body.urgency == "urgent"),
                            request_id=ref_id,
                            kind="inform",
                        )
                        delivered_desktop_toast = nid is not None
                    except Exception:
                        pass

        return JSONResponse(
            {
                "ok": True,
                "turn_id": turn_id,
                "kind": "starter",
                "topic": body.topic,
                "opening_message": opening,
                "source_channel": surface,
                "routing_reason": routing_reason,
                "notify_allowed": notify_allowed,
                "delivered_signal": delivered_signal,
                "delivered_desktop_toast": delivered_desktop_toast,
                "synthesized": not bool(body.opening_message),
            },
            headers={"Cache-Control": "no-store"},
        )

    async def ui_get_chat_settings(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        return JSONResponse(
            {
                "ok": True,
                "friction_capture_enabled": bool(ctx.config.chat.friction_capture_enabled),
                "restart_context_hours": int(ctx.config.chat.restart_context_hours),
                "summary_model": str(ctx.config.chat.summary_model),
            },
            headers={"Cache-Control": "no-store"},
        )

    async def ui_update_chat_settings(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        try:
            raw_body = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=422)
        if not isinstance(raw_body, dict):
            return JSONResponse({"error": "Request body must be a JSON object"}, status_code=422)
        try:
            body = ChatSettingsUpdateRequest.model_validate(raw_body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        enabled = bool(body.friction_capture_enabled)
        ctx.config.chat.friction_capture_enabled = enabled
        if ctx.chat is not None and hasattr(ctx.chat, "set_friction_capture_enabled"):
            await getattr(ctx.chat, "set_friction_capture_enabled")(enabled)
        else:
            if ctx.db is not None and hasattr(ctx.db, "set_state"):
                try:
                    await ctx.db.set_state(STATE_KEY_FRICTION_CAPTURE, enabled)
                except Exception:
                    log.debug("Could not persist friction_capture_enabled state", exc_info=True)
            ctx.event_bus.publish(
                "chat",
                {
                    "type": "chat_settings",
                    "friction_capture_enabled": enabled,
                    "ts": iso_utc(datetime.now(timezone.utc)),
                },
            )
        await ctx.log_ui_mutation(
            "chat_settings",
            f"friction_capture_enabled={enabled}",
            {"friction_capture_enabled": enabled},
        )
        return JSONResponse(
            {
                "ok": True,
                "friction_capture_enabled": enabled,
                "restart_context_hours": int(ctx.config.chat.restart_context_hours),
                "summary_model": str(ctx.config.chat.summary_model),
            },
            headers={"Cache-Control": "no-store"},
        )

    return [
        Route("/v1/chat/commands", v1_list_commands, methods=["GET"]),
        Route("/v1/chat/turns", v1_list_turns, methods=["GET"]),
        Route("/v1/chat/turns", v1_create_turn, methods=["POST"]),
        Route("/v1/chat/starters", v1_create_starter, methods=["POST"]),
        Route("/v1/chat/stream", v1_chat_stream, methods=["GET"]),
        Route("/ui/chat/commands", ui_list_commands, methods=["GET"]),
        Route("/ui/chat/turns", ui_list_turns, methods=["GET"]),
        Route("/ui/chat/turns", ui_create_turn, methods=["POST"]),
        Route("/ui/chat/settings", ui_get_chat_settings, methods=["GET"]),
        Route("/ui/chat/settings", ui_update_chat_settings, methods=["POST"]),
        Route("/ui/chat/attachments", ui_upload_attachment, methods=["POST"]),
    ]
