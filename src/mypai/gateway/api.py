"""Starlette HTTP API for mypai-principal-gateway (127.0.0.1:22085)."""

from __future__ import annotations

import hmac
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from mypai.gateway.approvals import ApprovalService
from mypai.gateway.backends import ChatController
from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.formatting import (
    format_markdown_for_signal,
    format_spoiler_block,
    format_structured_card,
)
from mypai.gateway.polls import PollService
from mypai.gateway.sessions import NamedSessionManager, SessionDisabledError


class NotifyRequest(BaseModel):
    text: str = ""
    mode: Literal["text", "markdown", "structured"] = "text"
    title: str | None = None
    description: str = ""
    icon: str = ""
    fields: dict[str, str] = Field(default_factory=dict)
    footer: str = ""
    spoiler: str = ""
    markdown: bool = False
    attachments: list[str] = Field(default_factory=list)
    idempotency_key: str | None = None
    source: str = "api"


class PollCreateRequest(BaseModel):
    source: str = "api"
    question: str = Field(min_length=1)
    options: list[str] = Field(min_length=2)
    allow_multiple: bool = False
    default_option: str | None = None
    mode: Literal["wait", "async"] = "wait"
    ttl_seconds: int | None = Field(default=None, ge=5, le=86400)
    idempotency_key: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ApprovalCreateRequest(BaseModel):
    source: str = "api"
    title: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    risk: Literal["normal", "high"] = "normal"
    mode: Literal["wait", "async"] = "wait"
    ttl_seconds: int | None = Field(default=None, ge=5, le=86400)
    callback_url: str | None = None
    action_hash: str | None = None
    idempotency_key: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ApprovalResolveRequest(BaseModel):
    decision: Literal["approved", "denied", "cancelled"]
    resolved_by: str = "api"
    note: str | None = None


class ConversationStartRequest(BaseModel):
    source: str = "lifeos"
    topic: str = Field(min_length=1)
    message: str = Field(min_length=1)
    markdown: bool = True
    context_ref: dict[str, Any] = Field(default_factory=dict)
    ttl_seconds: int | None = Field(default=None, ge=60, le=604800)
    idempotency_key: str | None = None


class ReactionRequest(BaseModel):
    emoji: str = Field(min_length=1)
    target_ts: int | None = None


class SessionSendRequest(BaseModel):
    message: str = Field(min_length=1)
    mode: Literal["prompt", "steer", "follow_up"] = "prompt"
    wait_reply: bool = True
    timeout_s: int = Field(default=120, ge=5, le=1800)


class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Require Authorization: Bearer <token> on all routes except /health."""

    def __init__(self, app: Any, *, token: str) -> None:
        super().__init__(app)
        self._token = token

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        if request.url.path == "/health":
            return await call_next(request)
        if not self._token:
            return JSONResponse(
                {"error": "Gateway bearer token is not configured (fail closed)"},
                status_code=503,
            )
        auth = request.headers.get("authorization", "")
        prefix = "Bearer "
        if not auth.startswith(prefix):
            return JSONResponse({"error": "Missing Bearer token"}, status_code=401)
        supplied = auth[len(prefix) :].strip()
        if not hmac.compare_digest(supplied, self._token):
            return JSONResponse({"error": "Invalid Bearer token"}, status_code=403)
        return await call_next(request)


def create_http_app(
    *,
    config: GatewayConfig,
    db: GatewayDatabase,
    channel: ChannelAdapter,
    approvals: ApprovalService,
    chat: ChatController,
    polls: PollService | None = None,
    sessions: NamedSessionManager | None = None,
    lifespan: Any = None,
) -> Starlette:
    """Build the Starlette ASGI app wired to gateway components."""

    async def health(_request: Request) -> JSONResponse:
        db_ok = await db.ping()
        sse_ok = bool(getattr(channel, "sse_connected", True))
        return JSONResponse(
            {
                "ok": db_ok,
                "db": db_ok,
                "channel": channel.name,
                "sse_connected": sse_ok,
                "chat_state": chat.state.lower(),
            },
            status_code=200 if db_ok else 503,
        )

    async def notify(request: Request) -> JSONResponse:
        try:
            body = NotifyRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        effective_mode = body.mode
        if effective_mode == "text" and body.title:
            effective_mode = "structured"
        elif effective_mode == "text" and body.markdown:
            effective_mode = "markdown"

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
                render_markdown=body.markdown,
            )
            text_mode = "styled"
        elif effective_mode == "markdown":
            if not body.text.strip():
                return JSONResponse(
                    {"error": "text is required when mode='markdown'"}, status_code=422
                )
            rendered = format_markdown_for_signal(body.text)
            spoiler_block = format_spoiler_block(body.spoiler)
            if spoiler_block:
                rendered = f"{rendered}\n\n{spoiler_block}"
            text_mode = "styled"
        else:
            if not body.text.strip():
                return JSONResponse({"error": "text is required"}, status_code=422)
            rendered = body.text
            spoiler_block = format_spoiler_block(body.spoiler)
            if spoiler_block:
                rendered = f"{rendered}\n\n{spoiler_block}"
                text_mode = "styled"
            else:
                text_mode = "normal"

        idem = body.idempotency_key or request.headers.get("idempotency-key")
        res = await channel.send_message(
            rendered,
            attachments=body.attachments,
            idempotency_key=idem,
            text_mode=text_mode,
        )
        attributed = chat.is_busy and chat.note_outbound_reply(rendered, source=body.source)
        if not attributed and db is not None:
            try:
                await db.insert_gateway_event(
                    event_kind="notify",
                    source=body.source,
                    channel=channel.name,
                    summary=f"[notify:{body.source}] {rendered[:400]}",
                    payload={"mode": effective_mode, "sent_ts": res.sent_ts},
                    ttl_seconds=config.gateway_event_ttl_seconds,
                )
            except Exception:
                pass
        return JSONResponse(
            {
                "ok": True,
                "mode": effective_mode,
                "channel": res.channel,
                "sent_ts": res.sent_ts,
                "chunks": res.chunks,
                "deduplicated": res.deduplicated,
            }
        )

    async def send_reaction(request: Request) -> JSONResponse:
        try:
            body = ReactionRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        target_ts = body.target_ts
        if target_ts is None:
            target_ts = chat.last_inbound_envelope_ts
        if target_ts is None:
            return JSONResponse(
                {"error": "target_ts is required when no recent inbound message exists"},
                status_code=400,
            )
        await channel.send_reaction(body.emoji, int(target_ts))
        return JSONResponse({"ok": True, "emoji": body.emoji, "target_ts": int(target_ts)})

    async def create_approval(request: Request) -> JSONResponse:
        try:
            body = ApprovalCreateRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        idem = body.idempotency_key or request.headers.get("idempotency-key")
        approval = await approvals.create_approval(
            source=body.source,
            title=body.title,
            summary=body.summary,
            risk=body.risk,
            mode=body.mode,
            ttl_seconds=body.ttl_seconds,
            callback_url=body.callback_url,
            action_hash=body.action_hash,
            idempotency_key=idem,
            metadata=body.metadata,
        )
        if db is not None:
            try:
                await db.insert_gateway_event(
                    event_kind="approval",
                    source=body.source,
                    channel=channel.name,
                    summary=(
                        f"[approval:{approval['id']} pending] {body.title} "
                        f"(source={body.source}, risk={body.risk})"
                    ),
                    payload={"approval_id": approval["id"], "risk": body.risk, "status": "pending"},
                    ttl_seconds=config.gateway_event_ttl_seconds,
                )
            except Exception:
                pass
        if body.mode == "wait":
            ttl = (
                body.ttl_seconds
                if body.ttl_seconds is not None
                else config.approval_default_ttl_seconds
            )
            final = await approvals.wait_for_resolution(
                approval["id"],
                timeout_seconds=float(ttl) + 2.0,
            )
            return JSONResponse(final, status_code=200)
        return JSONResponse(approval, status_code=202)

    async def list_approvals(request: Request) -> JSONResponse:
        status = request.query_params.get("status")
        items = await approvals.list_approvals(status=status)
        return JSONResponse({"approvals": items})

    async def get_approval(request: Request) -> JSONResponse:
        approval_id = request.path_params["approval_id"]
        item = await approvals.get_approval(approval_id)
        if item is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        return JSONResponse(item)

    async def resolve_approval(request: Request) -> JSONResponse:
        approval_id = request.path_params["approval_id"]
        try:
            body = ApprovalResolveRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        resolved = await approvals.resolve_approval(
            approval_id,
            decision=body.decision,
            resolved_by=body.resolved_by,
            note=body.note,
        )
        if resolved is None:
            existing = await approvals.get_approval(approval_id)
            if existing is None:
                return JSONResponse({"error": "Not found"}, status_code=404)
            return JSONResponse(
                {"error": "Approval already finalized", "approval": existing},
                status_code=409,
            )
        return JSONResponse(resolved)

    async def cancel_approval(request: Request) -> JSONResponse:
        approval_id = request.path_params["approval_id"]
        resolved = await approvals.resolve_approval(
            approval_id,
            decision="cancelled",
            resolved_by="api:cancel",
        )
        if resolved is None:
            existing = await approvals.get_approval(approval_id)
            if existing is None:
                return JSONResponse({"error": "Not found"}, status_code=404)
            return JSONResponse(
                {"error": "Approval already finalized", "approval": existing},
                status_code=409,
            )
        return JSONResponse(resolved)

    async def create_poll(request: Request) -> JSONResponse:
        if polls is None:
            return JSONResponse({"error": "Polls service not configured"}, status_code=503)
        try:
            body = PollCreateRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        idem = body.idempotency_key or request.headers.get("idempotency-key")
        try:
            poll = await polls.create_poll(
                source=body.source,
                question=body.question,
                options=body.options,
                allow_multiple=body.allow_multiple,
                default_option=body.default_option,
                ttl_seconds=body.ttl_seconds,
                idempotency_key=idem,
                metadata=body.metadata,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        attributed = chat.is_busy and chat.note_outbound_reply(
            f"[Poll] {body.question}", source=body.source
        )
        if not attributed and db is not None:
            try:
                await db.insert_gateway_event(
                    event_kind="poll",
                    source=body.source,
                    channel=channel.name,
                    summary=f"[poll:{poll['id']}] {body.question} ({', '.join(body.options)})",
                    payload={"poll_id": poll["id"], "options": body.options},
                    ttl_seconds=config.gateway_event_ttl_seconds,
                )
            except Exception:
                pass

        if body.mode == "wait":
            ttl = (
                body.ttl_seconds
                if body.ttl_seconds is not None
                else config.approval_default_ttl_seconds
            )
            final = await polls.wait_for_resolution(
                poll["id"],
                timeout_seconds=float(ttl) + 2.0,
            )
            return JSONResponse(final, status_code=200)
        return JSONResponse(poll, status_code=202)

    async def list_polls(request: Request) -> JSONResponse:
        if polls is None:
            return JSONResponse({"polls": []})
        status = request.query_params.get("status")
        items = await polls.list_polls(status=status)
        return JSONResponse({"polls": items})

    async def get_poll(request: Request) -> JSONResponse:
        if polls is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        poll_id = request.path_params["poll_id"]
        item = await polls.get_poll(poll_id)
        if item is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        return JSONResponse(item)

    async def cancel_poll(request: Request) -> JSONResponse:
        if polls is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        poll_id = request.path_params["poll_id"]
        closed = await polls.close_poll(poll_id, status="cancelled", resolved_by="api:cancel")
        if closed is None:
            existing = await polls.get_poll(poll_id)
            if existing is None:
                return JSONResponse({"error": "Not found"}, status_code=404)
            return JSONResponse(
                {"error": "Poll already finalized", "poll": existing},
                status_code=409,
            )
        return JSONResponse(closed)

    async def start_conversation(request: Request) -> JSONResponse:
        try:
            body = ConversationStartRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        idem = body.idempotency_key or request.headers.get("idempotency-key")
        rendered_msg = format_markdown_for_signal(body.message) if body.markdown else body.message
        res = await channel.send_message(
            rendered_msg,
            idempotency_key=idem,
            text_mode="styled" if body.markdown else "normal",
        )
        ttl = body.ttl_seconds if body.ttl_seconds is not None else config.seed_default_ttl_seconds

        seed_id: int | None = None
        if res.sent_ts is not None:
            seed_id = await db.insert_conversation_seed(
                sent_ts=res.sent_ts,
                channel=res.channel,
                source=body.source,
                topic=body.topic,
                message=body.message,
                context_ref=body.context_ref,
                ttl_seconds=float(ttl),
            )
            if not res.deduplicated:
                try:
                    await db.insert_gateway_event(
                        event_kind="conversation_start",
                        source=body.source,
                        channel=res.channel,
                        summary=f"[conversation:{body.source}] {body.topic}: {body.message[:240]}",
                        payload={"seed_id": seed_id, "topic": body.topic, "sent_ts": res.sent_ts},
                        ttl_seconds=config.gateway_event_ttl_seconds,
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

    async def list_sessions(_request: Request) -> JSONResponse:
        items = sessions.status() if sessions is not None else [chat.status()]
        return JSONResponse({"sessions": items})

    async def get_session(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        if sessions is None:
            chat_st = chat.status()
            if chat_st.get("name") == name:
                return JSONResponse(chat_st)
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)
        item = sessions.get_status(name)
        if item is None:
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)
        return JSONResponse(item)

    async def start_session(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        if sessions is None:
            return JSONResponse({"error": "Session manager not configured"}, status_code=503)
        try:
            res = await sessions.start_session(name)
            return JSONResponse(res)
        except KeyError:
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)
        except SessionDisabledError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def stop_session(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        if sessions is None:
            return JSONResponse({"error": "Session manager not configured"}, status_code=503)
        try:
            res = await sessions.stop_session(name, reason="api")
            return JSONResponse(res)
        except KeyError:
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)

    async def send_session(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        if sessions is None:
            return JSONResponse({"error": "Session manager not configured"}, status_code=503)
        try:
            body = SessionSendRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        try:
            res = await sessions.send_session(
                name,
                message=body.message,
                mode=body.mode,
                wait_reply=body.wait_reply,
                timeout_s=float(body.timeout_s),
            )
            return JSONResponse(res)
        except KeyError:
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)
        except SessionDisabledError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except (RuntimeError, TimeoutError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def abort_session(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        if sessions is None:
            return JSONResponse({"error": "Session manager not configured"}, status_code=503)
        try:
            res = await sessions.abort_session(name)
            return JSONResponse(res)
        except KeyError:
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/v1/notify", notify, methods=["POST"]),
        Route("/v1/reactions", send_reaction, methods=["POST"]),
        Route("/v1/approvals", create_approval, methods=["POST"]),
        Route("/v1/approvals", list_approvals, methods=["GET"]),
        Route("/v1/approvals/{approval_id}", get_approval, methods=["GET"]),
        Route("/v1/approvals/{approval_id}/resolve", resolve_approval, methods=["POST"]),
        Route("/v1/approvals/{approval_id}", cancel_approval, methods=["DELETE"]),
        Route("/v1/polls", create_poll, methods=["POST"]),
        Route("/v1/polls", list_polls, methods=["GET"]),
        Route("/v1/polls/{poll_id}", get_poll, methods=["GET"]),
        Route("/v1/polls/{poll_id}", cancel_poll, methods=["DELETE"]),
        Route("/v1/conversations/start", start_conversation, methods=["POST"]),
        Route("/v1/sessions", list_sessions, methods=["GET"]),
        Route("/v1/sessions/{name}", get_session, methods=["GET"]),
        Route("/v1/sessions/{name}/start", start_session, methods=["POST"]),
        Route("/v1/sessions/{name}/stop", stop_session, methods=["POST"]),
        Route("/v1/sessions/{name}/send", send_session, methods=["POST"]),
        Route("/v1/sessions/{name}/abort", abort_session, methods=["POST"]),
    ]
    middleware = [Middleware(BearerAuthMiddleware, token=config.bearer_token)]
    return Starlette(routes=routes, middleware=middleware, lifespan=lifespan)
