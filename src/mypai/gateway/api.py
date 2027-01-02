"""Starlette HTTP API assembler for mypai-gateway."""

from __future__ import annotations

import asyncio
import contextlib
import logging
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
from mypai.gateway.events import UiEvent, UiEventBus
from mypai.gateway.gateway_llm import GatewayLlmRunner
from mypai.gateway.inference_bridge import InferenceEventBridge
from mypai.gateway.informs import InformService
from mypai.gateway.lifecycle import LifecycleEngine
from mypai.gateway.live_calls import LiveCallRegistry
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
    build_pim_routes,
    build_principal_io_routes,
    build_session_routes,
    build_system_routes,
    build_telemetry_routes,
    build_ui_routes,
    build_voice_routes,
    build_workflow_proxy_routes,
)
from mypai.gateway.routes.principal_io import build_attention_queue
from mypai.gateway.routing import PrincipalRoutingEngine
from mypai.gateway.schemas import resolve_session_meta as _resolve_session_meta
from mypai.gateway.sessions import NamedSessionManager
from mypai.gateway.ui_auth import UiAuthManager
from mypai.gateway.watchdog import SessionStallWatchdog

if TYPE_CHECKING:
    from mypai.gateway.board import BoardService
    from mypai.gateway.board_dispatcher import BoardDispatcher

log = logging.getLogger(__name__)

_INDICATOR_TOPICS: frozenset[str] = frozenset(
    {
        "attention",
        "presence",
        "chat",
        "telemetry",
        "sessions",
        "board",
        "approval",
        "ask",
        "inform",
    }
)

__all__ = [
    "RoleBearerAuthMiddleware",
    "_compute_non_pii_indicator_payload",
    "_resolve_session_meta",
    "create_http_app",
]


async def _compute_non_pii_indicator_payload(ctx: GatewayContext) -> dict[str, Any]:
    """Compute strictly non-PII numeric/enum indicator state for ``mypai-desktop-bridge``."""
    ap_count = 0
    ak_count = 0
    in_count = 0
    urgent_count = 0
    try:
        queue = await build_attention_queue(ctx, include_informs=True)
        for item in queue.items:
            kind = str(item.kind or "").strip().lower()
            if kind in ("approval", "board_plan", "board_review"):
                ap_count += 1
            elif kind == "ask":
                ak_count += 1
            elif kind == "inform":
                in_count += 1
            if str(item.urgency or "").strip().lower() == "urgent":
                urgent_count += 1
    except Exception:
        log.debug("Could not compute attention counts for indicator push", exc_info=True)

    routing_mode = "auto"
    preferred_channel = "desktop"
    if ctx.presence is not None and hasattr(ctx.presence, "snapshot"):
        try:
            snap = ctx.presence.snapshot()
            raw_mode = str(snap.get("routing_mode") or "").strip().lower()
            if raw_mode in ("auto", "desktop", "mobile", "dnd"):
                routing_mode = raw_mode
            elif snap.get("manual_dnd") is True:
                routing_mode = "dnd"
            raw_pref = str(snap.get("preferred_channel") or "").strip().lower()
            if raw_pref:
                preferred_channel = raw_pref
        except Exception:
            pass

    active_agents = 0
    chat_busy = bool(ctx.chat is not None and getattr(ctx.chat, "is_busy", False))
    if chat_busy:
        active_agents += 1

    summary_fn = getattr(ctx.sessions, "status_summary", None) if ctx.sessions is not None else None
    if callable(summary_fn):
        try:
            summary = summary_fn()
            if isinstance(summary, dict):
                for name, info in summary.items():
                    if name == "principal-chat" and chat_busy:
                        continue
                    if isinstance(info, dict) and bool(info.get("busy")):
                        active_agents += 1
        except Exception:
            pass

    if ctx.db is not None and hasattr(ctx.db, "list_turn_telemetry"):
        try:
            turns = await ctx.db.list_turn_telemetry(limit=50)
            running_roots: set[str] = set()
            for row in turns:
                if not isinstance(row, dict):
                    continue
                if str(row.get("status") or "").strip().lower() != "running":
                    continue
                parent = str(row.get("parent_call_id") or "").strip()
                cid = str(row.get("call_id") or "").strip()
                root_key = parent or cid
                if root_key:
                    running_roots.add(root_key)
            active_agents = max(active_agents, len(running_roots))
        except Exception:
            pass

    tok_per_sec = 0.0
    if ctx.inference_bridge is not None:
        raw_tps = getattr(ctx.inference_bridge, "live_tok_per_sec", None)
        if isinstance(raw_tps, (int, float)) and not isinstance(raw_tps, bool) and raw_tps > 0:
            tok_per_sec = round(float(raw_tps), 1)

    return {
        "ap_count": ap_count,
        "ak_count": ak_count,
        "in_count": in_count,
        "attention_count": ap_count + ak_count,
        "urgent_count": urgent_count,
        "active_agents": active_agents,
        "tok_per_sec": tok_per_sec,
        "routing_mode": routing_mode,
        "preferred_channel": preferred_channel,
        "working": bool(chat_busy or active_agents > 0 or tok_per_sec > 0.0),
    }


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
    live_calls: LiveCallRegistry | None = None,
    gateway_llm: GatewayLlmRunner | None = None,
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
    eff_live_calls = live_calls or LiveCallRegistry(event_bus=bus)
    eff_gateway_llm = gateway_llm or GatewayLlmRunner(
        config,
        db=db,
        live_calls=eff_live_calls,
        event_bus=bus,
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
        live_calls=eff_live_calls,
        gateway_llm=eff_gateway_llm,
        probe_external_overview=probe_external_overview,
    )
    routes = [
        *build_system_routes(ctx),
        *build_auth_routes(ctx),
        *build_ui_routes(ctx),
        *build_chat_routes(ctx),
        *build_principal_io_routes(ctx),
        *build_pim_routes(ctx),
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
    push_indicator_fn = getattr(eff_desktop_bridge, "push_indicator", None)
    indicator_debounce_handle: asyncio.TimerHandle | None = None
    indicator_task: asyncio.Task[Any] | None = None
    last_pushed_indicator: dict[str, Any] | None = None
    indicator_closed = False

    async def _flush_indicator(*, force: bool = False) -> None:
        nonlocal last_pushed_indicator
        if indicator_closed or not callable(push_indicator_fn):
            return
        payload = await _compute_non_pii_indicator_payload(ctx)
        if not force and payload == last_pushed_indicator:
            return
        res = await push_indicator_fn(payload)
        if res is not None:
            last_pushed_indicator = payload

    def _schedule_indicator_push(*, force: bool = False) -> None:
        nonlocal indicator_debounce_handle
        if indicator_closed or not callable(push_indicator_fn):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if indicator_debounce_handle is not None:
            if not force:
                return
            indicator_debounce_handle.cancel()

        def _kick() -> None:
            nonlocal indicator_debounce_handle, indicator_task
            indicator_debounce_handle = None
            if indicator_closed:
                return
            if indicator_task is not None and not indicator_task.done():
                indicator_task.cancel()
            indicator_task = loop.create_task(_flush_indicator(force=force))

        indicator_debounce_handle = loop.call_later(0.05 if force else 0.12, _kick)

    if callable(push_indicator_fn):

        def _on_bus_event(ev: UiEvent) -> None:
            if ev.topic in _INDICATOR_TOPICS:
                force_push = ev.topic == "presence"
                _schedule_indicator_push(force=force_push)

        bus.add_listener(_on_bus_event)

    @contextlib.asynccontextmanager
    async def _wrapped_lifespan(starlette_app: Starlette) -> Any:
        nonlocal indicator_closed, indicator_debounce_handle, indicator_task
        if callable(push_indicator_fn):
            _schedule_indicator_push(force=True)
        if lifespan is not None:
            async with lifespan(starlette_app) as state:
                try:
                    yield state
                finally:
                    indicator_closed = True
                    if indicator_debounce_handle is not None:
                        indicator_debounce_handle.cancel()
                        indicator_debounce_handle = None
                    if indicator_task is not None and not indicator_task.done():
                        indicator_task.cancel()
        else:
            try:
                yield
            finally:
                indicator_closed = True
                if indicator_debounce_handle is not None:
                    indicator_debounce_handle.cancel()
                    indicator_debounce_handle = None
                if indicator_task is not None and not indicator_task.done():
                    indicator_task.cancel()

    app = Starlette(routes=routes, middleware=middleware, lifespan=_wrapped_lifespan)
    app.state.event_bus = bus
    app.state.ui_auth = auth_mgr
    app.state.role_tokens = eff_role_tokens
    app.state.pulse_proxy = eff_pulse_proxy
    app.state.mesh_hub = mesh_hub
    app.state.watchdog = eff_watchdog
    app.state.inference_bridge = inference_bridge
    app.state.decision_engine = eff_decision_engine
    app.state.hitl_bridge = hitl_bridge
    app.state.live_calls = eff_live_calls
    app.state.gateway_llm = eff_gateway_llm
    return app
