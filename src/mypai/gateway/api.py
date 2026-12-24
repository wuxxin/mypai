"""Starlette HTTP API assembler for mypai-gateway."""

from __future__ import annotations

import hmac
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from mypai.gateway.approvals import ApprovalService
from mypai.gateway.asks import AskService
from mypai.gateway.attachments import AttachmentStore
from mypai.gateway.backends import ChatController, WorkflowTrigger
from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.config import GatewayConfig
from mypai.gateway.context import GatewayContext
from mypai.gateway.dagu_proxy import DaguReverseProxy
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.decisions import DecisionEngine
from mypai.gateway.events import UiEventBus
from mypai.gateway.inference_bridge import InferenceEventBridge
from mypai.gateway.informs import InformService
from mypai.gateway.lifecycle import LifecycleEngine
from mypai.gateway.media import MediaPipeline
from mypai.gateway.mood import MoodReviewEngine
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.routes import (
    build_auth_routes,
    build_board_routes,
    build_chat_routes,
    build_mood_routes,
    build_principal_io_routes,
    build_session_routes,
    build_system_routes,
    build_telemetry_routes,
    build_ui_routes,
    build_voice_routes,
)
from mypai.gateway.routing import PrincipalRoutingEngine
from mypai.gateway.schemas import resolve_session_meta as _resolve_session_meta
from mypai.gateway.sessions import NamedSessionManager
from mypai.gateway.status_pad import StatusPadController
from mypai.gateway.ui_auth import UiAuthManager

if TYPE_CHECKING:
    from mypai.gateway.board import BoardService
    from mypai.gateway.board_dispatcher import BoardDispatcher

__all__ = ["BearerAuthMiddleware", "_resolve_session_meta", "create_http_app"]

_BRIDGE_ONLY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("POST", re.compile(r"^/v1/approvals/[^/]+/resolve$")),
    ("POST", re.compile(r"^/v1/asks/[^/]+/answer$")),
    ("POST", re.compile(r"^/v1/presence/desktop$")),
    ("POST", re.compile(r"^/v1/presence/mobile$")),
    ("POST", re.compile(r"^/v1/desktop/dismissed$")),
    ("POST", re.compile(r"^/v1/ui/tickets$")),
    ("GET", re.compile(r"^/v1/mood/?$")),
    ("POST", re.compile(r"^/v1/mood/reviews/?$")),
    ("PATCH", re.compile(r"^/v1/mood/reviews/[^/]+/?$")),
    ("POST", re.compile(r"^/v1/mood/reviews/[^/]+/(?:submit|cancel)/?$")),
)

_DUAL_TOKEN_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("GET", re.compile(r"^/v1/attachments/[^/]+$")),
    ("POST", re.compile(r"^/v1/attachments$")),
    ("GET", re.compile(r"^/v1/attention$")),
    ("GET", re.compile(r"^/v1/approvals/[^/]+/plan$")),
    ("POST", re.compile(r"^/v1/board/cards/[^/]+/(?:approve-plan|ship)$")),
    ("GET", re.compile(r"^/v1/presence$")),
    ("POST", re.compile(r"^/v1/presence/dnd$")),
    ("POST", re.compile(r"^/v1/informs/[^/]+/read$")),
    ("POST", re.compile(r"^/v1/informs/[^/]+/react$")),
    ("POST", re.compile(r"^/v1/mood/reviews/trigger/?$")),
)


class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Require Authorization: Bearer <token> on /v1/* and /internal/board/* routes; bridge callbacks enforce bridge token."""

    def __init__(
        self,
        app: Any,
        *,
        token: str,
        bridge_callback_token: str | None = None,
        bridge_callback_token_path: Path | None = None,
    ) -> None:
        super().__init__(app)
        self._token = token
        self._bridge_token_override = (bridge_callback_token or "").strip()
        self._bridge_token_path = bridge_callback_token_path
        self._cached_bridge_mtime: tuple[int, int] | None = None
        self._cached_bridge_token: str = ""

    def _current_bridge_token(self) -> str:
        if self._bridge_token_override:
            return self._bridge_token_override
        if self._bridge_token_path is None:
            return ""
        try:
            st = self._bridge_token_path.stat()
            sig = (st.st_mtime_ns, st.st_size)
            if sig != self._cached_bridge_mtime:
                self._cached_bridge_token = self._bridge_token_path.read_text(
                    encoding="utf-8"
                ).strip()
                self._cached_bridge_mtime = sig
            return self._cached_bridge_token
        except OSError:
            self._cached_bridge_mtime = None
            self._cached_bridge_token = ""
            return ""

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        path = request.url.path
        if (
            path == "/health"
            or path == "/ui"
            or path.startswith("/ui/")
            or path == "/dagu"
            or path.startswith("/dagu/")
        ):
            return await call_next(request)

        # Starlette automatically serves HEAD for GET routes; normalize so HEAD
        # cannot bypass method-scoped bridge-only or dual-token rules.
        effective_method = "GET" if request.method == "HEAD" else request.method

        is_bridge_only = any(
            effective_method == method and pat.match(path) for method, pat in _BRIDGE_ONLY_RULES
        )
        if is_bridge_only:
            bridge_tok = self._current_bridge_token()
            if not bridge_tok:
                return JSONResponse(
                    {"error": "Desktop bridge callback token is not configured (fail closed)"},
                    status_code=503,
                )
            auth = request.headers.get("authorization", "")
            prefix = "Bearer "
            if not auth.startswith(prefix):
                return JSONResponse({"error": "Missing Bearer token"}, status_code=401)
            supplied = auth[len(prefix) :].strip()
            if not hmac.compare_digest(supplied, bridge_tok):
                return JSONResponse(
                    {"error": "Bridge callback route requires desktop-bridge token"},
                    status_code=403,
                )
            return await call_next(request)

        is_dual = any(
            effective_method == method and pat.match(path) for method, pat in _DUAL_TOKEN_RULES
        )
        bridge_tok = self._current_bridge_token() if is_dual else ""
        if not self._token and not bridge_tok:
            return JSONResponse(
                {"error": "Gateway bearer token is not configured (fail closed)"},
                status_code=503,
            )
        auth = request.headers.get("authorization", "")
        prefix = "Bearer "
        if not auth.startswith(prefix):
            return JSONResponse({"error": "Missing Bearer token"}, status_code=401)
        supplied = auth[len(prefix) :].strip()
        if self._token and hmac.compare_digest(supplied, self._token):
            return await call_next(request)
        if is_dual and bridge_tok and hmac.compare_digest(supplied, bridge_tok):
            return await call_next(request)
        return JSONResponse({"error": "Invalid Bearer token"}, status_code=403)


def create_http_app(
    *,
    config: GatewayConfig,
    db: GatewayDatabase,
    channel: ChannelAdapter,
    approvals: ApprovalService,
    chat: ChatController | None = None,
    asks: AskService | None = None,
    informs: InformService | None = None,
    attachments: AttachmentStore | None = None,
    lifecycle: LifecycleEngine | None = None,
    sessions: NamedSessionManager | None = None,
    presence: PrincipalPresenceState | None = None,
    routing: PrincipalRoutingEngine | None = None,
    workflows: WorkflowTrigger | None = None,
    media: MediaPipeline | None = None,
    event_bus: UiEventBus | None = None,
    status_pad: StatusPadController | None = None,
    decision_engine: DecisionEngine | None = None,
    hitl_bridge: Any | None = None,
    board: BoardService | None = None,
    board_dispatcher: BoardDispatcher | None = None,
    inference_bridge: InferenceEventBridge | None = None,
    pim: Any = None,
    mood: MoodReviewEngine | None = None,
    ui_auth: UiAuthManager | None = None,
    dagu_proxy_transport: Any = None,
    probe_external_overview: bool = True,
    bridge_callback_token: str | None = None,
    bridge_callback_token_path: Path | None = None,
    lifespan: Any = None,
) -> Starlette:
    """Build the Starlette ASGI app wired to gateway components."""
    bus = event_bus or UiEventBus()
    att_store = attachments or AttachmentStore(config, db)
    auth_mgr = ui_auth or UiAuthManager(
        db=db,
        ui_password=config.ui_password,
        username=config.ui.username,
        session_ttl_seconds=config.ui.session_ttl_seconds,
        ticket_ttl_seconds=config.ui.ticket_ttl_seconds,
        cookie_name=config.ui.cookie_name,
    )
    dagu_proxy = DaguReverseProxy(config, auth_mgr, transport=dagu_proxy_transport)
    if db is not None and hasattr(db, "set_on_gateway_event"):
        db.set_on_gateway_event(lambda topic, data: bus.publish(topic, data))
    if isinstance(approvals, ApprovalService) and getattr(approvals, "_event_bus", None) is None:
        approvals._event_bus = bus
    if isinstance(asks, AskService) and getattr(asks, "_event_bus", None) is None:
        asks._event_bus = bus
    if isinstance(informs, InformService) and getattr(informs, "_event_bus", None) is None:
        informs._event_bus = bus
    if (
        board is not None
        and hasattr(board, "_event_bus")
        and getattr(board, "_event_bus", None) is None
    ):
        board._event_bus = bus
    if isinstance(mood, MoodReviewEngine) and getattr(mood, "_event_bus", None) is None:
        mood.set_event_bus(bus)
    if chat is not None and getattr(chat, "_event_bus", None) is None:
        setter = getattr(chat, "set_event_bus", None)
        if callable(setter):
            setter(bus)

    eff_decision_engine = decision_engine or (
        routing.decision_engine
        if routing is not None and hasattr(routing, "decision_engine")
        else None
    )

    ctx = GatewayContext(
        config=config,
        db=db,
        channel=channel,
        approvals=approvals,
        chat=chat,
        asks=asks,
        informs=informs,
        attachments=att_store,
        lifecycle=lifecycle,
        sessions=sessions,
        presence=presence,
        routing=routing,
        workflows=workflows,
        media=media,
        event_bus=bus,
        ui_auth=auth_mgr,
        dagu_proxy=dagu_proxy,
        started_at=datetime.now(timezone.utc),
        status_pad=status_pad,
        decision_engine=eff_decision_engine,
        hitl_bridge=hitl_bridge,
        board=board,
        board_dispatcher=board_dispatcher,
        inference_bridge=inference_bridge,
        pim=pim,
        mood=mood,
        probe_external_overview=probe_external_overview,
    )
    routes = [
        *build_system_routes(ctx),
        *build_auth_routes(ctx),
        *build_ui_routes(ctx),
        *build_mood_routes(ctx),
        *build_chat_routes(ctx),
        *build_principal_io_routes(ctx),
        *build_session_routes(ctx),
        *build_telemetry_routes(ctx),
        *build_board_routes(ctx),
        *build_voice_routes(ctx),
    ]
    effective_bridge_token_path = (
        bridge_callback_token_path
        if bridge_callback_token_path is not None
        else (config.presence.desktop_bridge_socket.parent / "callback.token")
    )
    middleware = [
        Middleware(
            BearerAuthMiddleware,
            token=config.bearer_token,
            bridge_callback_token=bridge_callback_token,
            bridge_callback_token_path=effective_bridge_token_path,
        )
    ]
    app = Starlette(routes=routes, middleware=middleware, lifespan=lifespan)
    app.state.event_bus = bus
    app.state.ui_auth = auth_mgr
    app.state.inference_bridge = inference_bridge
    app.state.mood = mood
    app.state.decision_engine = eff_decision_engine
    app.state.hitl_bridge = hitl_bridge
    return app
