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

from mypai.gateway.chat import PrincipalChatController
from mypai.gateway.context import GatewayContext
from mypai.gateway.schemas import ChatSourceChannel, ChatTurnCreateRequest
from mypai.rpc.process import iso_utc

log = logging.getLogger(__name__)


def _serialize_turn_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    created = out.get("created_at")
    if isinstance(created, datetime):
        out["created_at"] = iso_utc(created)
    if not isinstance(out.get("attachments"), list):
        out["attachments"] = []
    return out


def _parse_int_param(raw: str | None, *, name: str) -> int | None:
    if raw is None or not raw.strip():
        return None
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Query parameter {name!r} must be an integer") from exc


def build_chat_routes(ctx: GatewayContext) -> list[Route]:
    """Build Bearer (/v1/chat/*) and WebUI (/ui/chat/*) chat history, turn, upload, and SSE routes."""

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
        serialized = [_serialize_turn_row(r) for r in rows]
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
    ) -> JSONResponse:
        if ctx.chat is None:
            return JSONResponse(
                {"error": "Primary chat session is not configured"},
                status_code=503,
            )
        try:
            raw_body = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=422)
        if not isinstance(raw_body, dict):
            return JSONResponse({"error": "Request body must be a JSON object"}, status_code=422)

        if force_source_channel is not None:
            raw_body = {**raw_body, "source_channel": force_source_channel}

        try:
            body = ChatTurnCreateRequest.model_validate(raw_body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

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

    async def v1_list_turns(request: Request) -> Response:
        return await _list_turns_payload(request)

    async def v1_create_turn(request: Request) -> Response:
        return await _dispatch_turn(request)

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

    async def ui_list_turns(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        return await _list_turns_payload(request)

    async def ui_create_turn(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        return await _dispatch_turn(request, force_source_channel="ui")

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

    return [
        Route("/v1/chat/turns", v1_list_turns, methods=["GET"]),
        Route("/v1/chat/turns", v1_create_turn, methods=["POST"]),
        Route("/v1/chat/stream", v1_chat_stream, methods=["GET"]),
        Route("/ui/chat/turns", ui_list_turns, methods=["GET"]),
        Route("/ui/chat/turns", ui_create_turn, methods=["POST"]),
        Route("/ui/chat/attachments", ui_upload_attachment, methods=["POST"]),
    ]
