"""Starlette HTTP API assembler for mypai-gateway."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from starlette.applications import Starlette
from starlette.middleware import Middleware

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
from mypai.gateway.mesh_client import GatewayMeshHub
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.pulse_proxy import PulseReverseProxy
from mypai.gateway.role_auth import RoleBearerAuthMiddleware, RoleTokenRegistry
from mypai.gateway.routes import (
    build_auth_routes,
    build_board_routes,
    build_chat_routes,
    build_mcp_bridge_routes,
    build_principal_io_routes,
    build_session_routes,
    build_system_routes,
    build_telemetry_routes,
    build_ui_routes,
    build_voice_routes,
    build_workflow_proxy_routes,
)
from mypai.gateway.routing import PrincipalRoutingEngine
from mypai.gateway.schemas import resolve_session_meta as _resolve_session_meta
from mypai.gateway.sessions import NamedSessionManager
from mypai.gateway.ui_auth import UiAuthManager
from mypai.gateway.watchdog import SessionStallWatchdog

if TYPE_CHECKING:
    from mypai.gateway.board import BoardService
    from mypai.gateway.board_dispatcher import BoardDispatcher

__all__ = ["RoleBearerAuthMiddleware", "_resolve_session_meta", "create_http_app"]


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
    decision_engine: DecisionEngine | None = None,
    hitl_bridge: Any | None = None,
    board: BoardService | None = None,
    board_dispatcher: BoardDispatcher | None = None,
    inference_bridge: InferenceEventBridge | None = None,
    pim: Any = None,
    ui_auth: UiAuthManager | None = None,
    role_tokens: RoleTokenRegistry | None = None,
    dagu_proxy_transport: Any = None,
    dagu_mcp_transport: Any = None,
    pulse_proxy: PulseReverseProxy | None = None,
    pulse_proxy_transport: Any = None,
    pulse_ws_connect: Any = None,
    mesh_hub: GatewayMeshHub | None = None,
    media_client: Any = None,
    desktop_bridge: Any = None,
    watchdog: SessionStallWatchdog | None = None,
    probe_external_overview: bool = True,
    lifespan: Any = None,
) -> Starlette:
    """Build the Starlette ASGI app wired to all gateway control-plane components."""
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
    eff_role_tokens = (
        role_tokens if role_tokens is not None else config.build_role_token_registry(db=db)
    )
    dagu_proxy = DaguReverseProxy(config, auth_mgr, transport=dagu_proxy_transport)
    eff_pulse_proxy = pulse_proxy or PulseReverseProxy(
        config,
        auth_mgr,
        transport=pulse_proxy_transport,
        ws_connect=pulse_ws_connect,
    )
    eff_desktop_bridge = desktop_bridge or (
        getattr(routing, "desktop_bridge", None) if routing is not None else None
    )
    eff_watchdog = watchdog or (
        getattr(sessions, "watchdog", None) if sessions is not None else None
    )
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
        decision_engine=eff_decision_engine,
        hitl_bridge=hitl_bridge,
        board=board,
        board_dispatcher=board_dispatcher,
        inference_bridge=inference_bridge,
        pim=pim,
        pulse_proxy=eff_pulse_proxy,
        role_tokens=eff_role_tokens,
        mesh_hub=mesh_hub,
        desktop_bridge=eff_desktop_bridge,
        watchdog=eff_watchdog,
        probe_external_overview=probe_external_overview,
    )
    routes = [
        *build_system_routes(ctx),
        *build_auth_routes(ctx),
        *build_ui_routes(ctx),
        *build_chat_routes(ctx),
        *build_principal_io_routes(ctx),
        *build_session_routes(ctx),
        *build_telemetry_routes(ctx),
        *build_board_routes(ctx),
        *build_voice_routes(ctx),
        *build_workflow_proxy_routes(
            ctx,
            pulse_proxy=eff_pulse_proxy,
            dagu_mcp_transport=dagu_mcp_transport,
        ),
        *build_mcp_bridge_routes(
            ctx,
            mesh_hub=mesh_hub,
            media_client=media_client,
            desktop_bridge=eff_desktop_bridge,
        ),
    ]
    middleware = [
        Middleware(
            RoleBearerAuthMiddleware,
            registry=eff_role_tokens,
            db=db,
        )
    ]
    app = Starlette(routes=routes, middleware=middleware, lifespan=lifespan)
    app.state.event_bus = bus
    app.state.ui_auth = auth_mgr
    app.state.role_tokens = eff_role_tokens
    app.state.pulse_proxy = eff_pulse_proxy
    app.state.mesh_hub = mesh_hub
    app.state.watchdog = eff_watchdog
    app.state.inference_bridge = inference_bridge
    app.state.decision_engine = eff_decision_engine
    app.state.hitl_bridge = hitl_bridge
    return app
