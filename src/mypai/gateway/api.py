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
from mypai.gateway.formatting import format_markdown_for_signal, format_structured_card


class NotifyRequest(BaseModel):
    text: str = ""
    mode: Literal["text", "markdown", "structured"] = "text"
    title: str | None = None
    description: str = ""
    icon: str = ""
    fields: dict[str, str] = Field(default_factory=dict)
    footer: str = ""
    markdown: bool = False
    attachments: list[str] = Field(default_factory=list)
    idempotency_key: str | None = None
    source: str = "api"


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
    context_ref: dict[str, Any] = Field(default_factory=dict)
    ttl_seconds: int | None = Field(default=None, ge=60, le=604800)
    idempotency_key: str | None = None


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
                "chat": chat.status(),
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
                render_markdown=body.markdown,
            )
            text_mode = "styled"
        elif effective_mode == "markdown":
            if not body.text.strip():
                return JSONResponse(
                    {"error": "text is required when mode='markdown'"}, status_code=422
                )
            rendered = format_markdown_for_signal(body.text)
            text_mode = "styled"
        else:
            if not body.text.strip():
                return JSONResponse({"error": "text is required"}, status_code=422)
            rendered = body.text
            text_mode = "normal"

        idem = body.idempotency_key or request.headers.get("idempotency-key")
        res = await channel.send_message(
            rendered,
            attachments=body.attachments,
            idempotency_key=idem,
            text_mode=text_mode,
        )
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

    async def start_conversation(request: Request) -> JSONResponse:
        try:
            body = ConversationStartRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        idem = body.idempotency_key or request.headers.get("idempotency-key")
        res = await channel.send_message(body.message, idempotency_key=idem)
        ttl = body.ttl_seconds if body.ttl_seconds is not None else config.seed_default_ttl_seconds

        seed_id: int | None = None
        if res.sent_ts is not None:
            seed_id = await db.pool.fetchval(
                """
                INSERT INTO principal_conversation_seeds
                    (sent_ts, channel, source, topic, message, context_ref, expires_at)
                VALUES ($1, $2, $3, $4, $5, $6, now() + make_interval(secs => $7))
                ON CONFLICT (sent_ts) DO NOTHING
                RETURNING id
                """,
                res.sent_ts,
                res.channel,
                body.source,
                body.topic,
                body.message,
                body.context_ref,
                float(ttl),
            )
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

    async def chat_status(_request: Request) -> JSONResponse:
        return JSONResponse(chat.status())

    async def chat_close(_request: Request) -> JSONResponse:
        res = await chat.close_session(reason="api")
        return JSONResponse(res)

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/v1/notify", notify, methods=["POST"]),
        Route("/v1/approvals", create_approval, methods=["POST"]),
        Route("/v1/approvals", list_approvals, methods=["GET"]),
        Route("/v1/approvals/{approval_id}", get_approval, methods=["GET"]),
        Route("/v1/approvals/{approval_id}/resolve", resolve_approval, methods=["POST"]),
        Route("/v1/approvals/{approval_id}", cancel_approval, methods=["DELETE"]),
        Route("/v1/conversations/start", start_conversation, methods=["POST"]),
        Route("/v1/chat/status", chat_status, methods=["GET"]),
        Route("/v1/chat/close", chat_close, methods=["POST"]),
    ]
    middleware = [Middleware(BearerAuthMiddleware, token=config.bearer_token)]
    return Starlette(routes=routes, middleware=middleware, lifespan=lifespan)
