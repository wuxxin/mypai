"""Lifespan supervisor and uvicorn entrypoint for mypai-gateway."""

from __future__ import annotations

import argparse
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from starlette.applications import Starlette

from mypai.gateway.api import create_http_app
from mypai.gateway.approvals import ApprovalService
from mypai.gateway.asks import AskService
from mypai.gateway.attachments import AttachmentStore
from mypai.gateway.biofeedback import BioFeedbackSnapshotReader
from mypai.gateway.board import BoardService
from mypai.gateway.board_dispatcher import BoardDispatcher
from mypai.gateway.call_hold import PulseCallHoldWriter
from mypai.gateway.channels.base import InboundEvent
from mypai.gateway.channels.signal import SignalChannel
from mypai.gateway.config import (
    GatewayConfig,
    NamedSessionConfig,
    load_gateway_file,
    resolve_config_file,
)
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.decisions import DecisionEngine
from mypai.gateway.desktop_client import DesktopBridgeClient
from mypai.gateway.events import UiEventBus
from mypai.gateway.gateway_llm import GatewayLlmRunner
from mypai.gateway.hitl_bridge import HitlBridge
from mypai.gateway.inbound import InboundRouter
from mypai.gateway.inference_bridge import InferenceEventBridge
from mypai.gateway.informs import InformService
from mypai.gateway.lifecycle import LifecycleEngine
from mypai.gateway.live_calls import LiveCallRegistry
from mypai.gateway.media import MediaPipeline
from mypai.gateway.mesh_client import GatewayMeshHub, OmpMeshPusher
from mypai.gateway.pim import PimService
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.routing import PrincipalRoutingEngine
from mypai.gateway.schemas import MobilePresenceUpdateRequest
from mypai.gateway.sessions import NamedSessionManager
from mypai.gateway.telemetry import (
    DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS,
    TurnTelemetryService,
)
from mypai.gateway.voice_notes import VoiceNoteRouter
from mypai.gateway.watchdog import SessionStallWatchdog, WatchdogConfig
from mypai.gateway.workflow import DaguWorkflowTrigger
from mypai.ingest.watcher import InstantDropWatcher

log = logging.getLogger(__name__)


def build_app(
    config: GatewayConfig | None = None,
    *,
    sessions: list[NamedSessionConfig] | None = None,
) -> Starlette:
    """Assemble the complete gateway ASGI application with managed lifespan."""
    cfg = config or GatewayConfig()
    if sessions is not None:
        session_specs = list(sessions)
    else:
        resolved_cfg = resolve_config_file(cfg.config_file)
        file_cfg = load_gateway_file(resolved_cfg)
        cfg.apply_file_config(file_cfg)
        session_specs = file_cfg.sessions

    db = GatewayDatabase(cfg.postgres_dsn)
    event_bus = UiEventBus()
    live_calls = LiveCallRegistry(event_bus=event_bus)
    gateway_llm = GatewayLlmRunner(cfg, db=db, live_calls=live_calls, event_bus=event_bus)
    inference_bridge = InferenceEventBridge(
        router_base_url=cfg.router_base_url,
        event_bus=event_bus,
    )
    attachments = AttachmentStore(cfg, db)
    media = MediaPipeline(cfg, db, attachments=attachments)
    workflows = DaguWorkflowTrigger(cfg)
    call_hold_writer = PulseCallHoldWriter()
    presence = PrincipalPresenceState(
        cfg.presence,
        db=db,
        attention=cfg.attention,
        call_hold_writer=call_hold_writer,
    )
    pim = PimService(cfg.pim, db=db, event_bus=event_bus)
    biofeedback = BioFeedbackSnapshotReader(cfg.biofeedback)
    desktop_bridge = DesktopBridgeClient(cfg.presence.desktop_bridge_socket)
    role_tokens = cfg.build_role_token_registry(db=db)
    mesh_hub = GatewayMeshHub(cfg.omp_daemon_dir, pulse_url=cfg.ui.pulse_url)
    mesh_pusher = OmpMeshPusher(cfg.omp_daemon_dir, mesh_hub=mesh_hub)
    watchdog = SessionStallWatchdog(
        WatchdogConfig(
            default_turn_timeout_seconds=cfg.watchdog.default_turn_timeout_seconds,
            hard_abort_ceiling_seconds=cfg.watchdog.hard_abort_ceiling_seconds,
            workflow_idle_stall_seconds=cfg.watchdog.workflow_idle_stall_seconds,
            alert_cooldown_seconds=cfg.watchdog.alert_cooldown_seconds,
        ),
        event_bus=event_bus,
    )

    router_holder: list[InboundRouter] = []

    async def _dispatch_event(event: InboundEvent) -> None:
        if router_holder:
            await router_holder[0].handle_event(event)

    channel = SignalChannel(cfg, db, _dispatch_event)

    async def _on_messenger_outbound() -> None:
        triggered = presence.record_messenger_outbound()
        if triggered:
            event_bus.publish("presence", presence.snapshot())
            bcfg = cfg.presence.messenger_burst_dnd
            try:
                await db.insert_gateway_event(
                    event_kind="burst_dnd",
                    source="presence",
                    channel="messenger",
                    summary=(
                        f"[presence] Messenger burst auto-DND engaged for {bcfg.dnd_minutes}m "
                        f"(>{bcfg.max_messages} msgs in {bcfg.window_minutes}m)"
                    ),
                    payload=presence.snapshot(),
                    ttl_seconds=cfg.gateway_event_ttl_seconds,
                )
            except Exception:
                log.debug("Could not log burst_dnd gateway event", exc_info=True)

    channel.set_on_outbound_sent(_on_messenger_outbound)
    session_mgr = NamedSessionManager(
        cfg,
        db,
        channel,
        session_specs,
        event_bus=event_bus,
        attachments=attachments,
        presence=presence,
        watchdog=watchdog,
        gateway_llm=gateway_llm,
    )
    chat = session_mgr.primary_chat
    approvals = ApprovalService(cfg, db, channel, workflows=workflows, event_bus=event_bus)
    asks = AskService(cfg, db, channel, event_bus=event_bus)
    informs = InformService(
        cfg,
        db,
        channel,
        attachments,
        presence,
        desktop_bridge=desktop_bridge,
        sessions=session_mgr,
        workflows=workflows,
        media=media,
        event_bus=event_bus,
        mesh_pusher=mesh_pusher,
    )
    watchdog.attach_services(
        informs=informs,
        approvals=approvals,
        asks=asks,
        event_bus=event_bus,
    )
    decision_engine = DecisionEngine(cfg, db=db, gateway_llm=gateway_llm)
    board = BoardService(
        cfg,
        db,
        informs=informs,
        channel=channel,
        workflows=workflows,
        event_bus=event_bus,
        decision_engine=decision_engine,
    )
    board_dispatcher = BoardDispatcher(
        cfg,
        db,
        board,
        workflows,
        event_bus=event_bus,
    )
    board.set_wake_dispatcher(board_dispatcher.wake)
    routing = PrincipalRoutingEngine(
        cfg,
        db,
        channel,
        approvals,
        asks,
        presence,
        informs=informs,
        sessions=session_mgr,
        desktop_bridge=desktop_bridge,
        decision_engine=decision_engine,
        mesh_pusher=mesh_pusher,
    )
    hitl_bridge = HitlBridge(
        cfg,
        workflows=workflows,
        approvals=approvals,
        routing=routing,
        decision_engine=decision_engine,
        presence=presence,
        event_bus=event_bus,
    )
    lifecycle = LifecycleEngine(
        cfg,
        db,
        approvals=approvals,
        asks=asks,
        informs=informs,
        attachments=attachments,
        presence=presence,
        event_bus=event_bus,
        pim=pim,
    )
    routing_setter = getattr(chat, "set_routing_engine", None)
    if callable(routing_setter):
        routing_setter(routing)
    informs_setter = getattr(chat, "set_informs", None)
    if callable(informs_setter):
        informs_setter(informs)
    board_setter = getattr(chat, "set_board", None)
    if callable(board_setter):
        board_setter(board)
    desktop_setter = getattr(chat, "set_desktop_bridge", None)
    if callable(desktop_setter):
        desktop_setter(desktop_bridge)
    event_bus_setter = getattr(chat, "set_event_bus", None)
    if callable(event_bus_setter):
        event_bus_setter(event_bus)

    async def _handle_syncthing_storm(paths: list[Path]) -> None:
        sample = ", ".join(p.name for p in paths[:5])
        suffix = f" (+{len(paths) - 5} more)" if len(paths) > 5 else ""
        notice = (
            f"📁 **Syncthing inbox burst** · {len(paths)} files synced in `{cfg.syncthing.inbox_dir}` "
            f"({sample}{suffix}).\n"
            "Skipped auto-ingest to avoid flooding chat — ask me if you want them processed."
        )
        await informs.create_inform(
            title=f"Syncthing inbox burst ({len(paths)} files)",
            body=notice,
            tier="info",
            source="syncthing",
        )
        try:
            await db.insert_gateway_event(
                event_kind="syncthing_storm",
                source="syncthing",
                channel="syncthing",
                summary=f"[syncthing] Burst of {len(paths)} files suppressed ({sample}{suffix})",
                payload={"count": len(paths), "sample": [p.name for p in paths[:10]]},
                ttl_seconds=cfg.gateway_event_ttl_seconds,
            )
        except Exception:
            log.debug("Could not log syncthing_storm event", exc_info=True)

    voice_notes = VoiceNoteRouter(
        cfg,
        board=board,
        informs=informs,
        sessions=session_mgr,
        chat=chat,
        attachments=attachments,
        db=db,
        event_bus=event_bus,
        gateway_llm=gateway_llm,
        desktop_bridge=desktop_bridge,
        biofeedback=biofeedback,
        channel=channel,
    )

    async def _handle_instant_drop_digest(digest: str) -> None:
        await informs.create_inform(
            title="Instant drop batch",
            body=digest,
            tier="info",
            urgency="low",
            source="ingest",
        )

    instant_drop_watcher = InstantDropWatcher(
        cfg,
        db,
        _dispatch_event,
        voice_notes=voice_notes,
        on_storm=_handle_syncthing_storm,
        on_batch_digest=_handle_instant_drop_digest,
    )

    def _on_gateway_bus_event(ev: object) -> None:
        topic = getattr(ev, "topic", "")
        data = getattr(ev, "data", None)
        if (
            topic == "informs"
            and isinstance(data, dict)
            and data.get("reacted_emoji")
            and data.get("inform_id")
        ):
            board.schedule_inform_reaction(
                str(data["inform_id"]),
                str(data["reacted_emoji"]),
                channel=str(data.get("channel") or "ui"),
            )

    event_bus.add_listener(_on_gateway_bus_event)

    router = InboundRouter(
        cfg,
        db,
        channel,
        approvals,
        media,
        workflows,
        chat,
        asks=asks,
        informs=informs,
        sessions=session_mgr,
        presence=presence,
        routing=routing,
        voice_notes=voice_notes,
        board=board,
        event_bus=event_bus,
    )
    router_holder.append(router)

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncGenerator[None]:
        log.info(
            "Starting mypai-gateway on %s:%d (%d named session(s): %s)",
            cfg.host,
            cfg.port,
            len(session_mgr.names),
            ", ".join(session_mgr.names) or "none",
        )
        await db.connect()
        try:
            synced = await role_tokens.sync_to_db(db)
            log.info("Synced %d role-bound Gateway token(s) to principal_role_tokens", synced)
        except Exception:
            log.warning("Could not sync role-bound Gateway tokens to DB on startup", exc_info=True)
        await presence.load_persisted_state()
        try:
            desktop_snap = await routing.desktop_bridge.get_presence()
            if isinstance(desktop_snap, dict):
                presence.update_desktop_state(
                    active=bool(desktop_snap.get("active", False)),
                    idle_ms=int(desktop_snap.get("idle_ms", 0)),
                    locked=bool(desktop_snap.get("locked", False)),
                    dnd=bool(desktop_snap.get("dnd", False)),
                    connected=bool(desktop_snap.get("connected", True)),
                    desktop_music=desktop_snap.get("desktop_music")
                    if isinstance(desktop_snap.get("desktop_music"), dict)
                    else None,
                    mic_recording=desktop_snap.get("mic_recording")
                    if isinstance(desktop_snap.get("mic_recording"), dict)
                    else None,
                )
        except Exception:
            log.debug("Initial desktop-bridge presence pull skipped", exc_info=True)
        try:
            mobile_snap = await routing.desktop_bridge.get_mobile_presence()
            if isinstance(mobile_snap, dict):
                presence.update_mobile_state(
                    MobilePresenceUpdateRequest.model_validate(mobile_snap)
                )
        except Exception:
            log.debug("Initial desktop-bridge mobile presence pull skipped", exc_info=True)
        await informs.load_state()
        try:
            await db.prune_expired_gateway_events()
            await db.prune_expired_ui_sessions()
            await attachments.prune_expired()
        except Exception:
            log.debug("Initial gateway pruning skipped", exc_info=True)
        try:
            reaped_turns = await db.reap_stale_running_turn_telemetry(
                max_age_seconds=DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS,
            )
            if reaped_turns > 0:
                log.info("Reaped %d stale running turn telemetry row(s) on startup", reaped_turns)
        except Exception:
            log.debug("Initial stale turn telemetry reaping skipped", exc_info=True)
        try:
            telemetry_svc = TurnTelemetryService(
                db,
                event_bus=event_bus,
                retention_days=cfg.telemetry.retention_days,
            )
            await telemetry_svc.refresh_weekly_rollups()
        except Exception:
            log.debug("Initial weekly telemetry rollup refresh skipped", exc_info=True)
        await mesh_hub.start()
        await channel.start()
        await instant_drop_watcher.start()
        await lifecycle.start()
        await session_mgr.start()
        await board_dispatcher.start()
        await hitl_bridge.start()
        await inference_bridge.start()
        try:
            yield
        finally:
            log.info("Stopping mypai-gateway")
            for name, fn in (
                ("inference_bridge", inference_bridge.stop),
                ("hitl_bridge", hitl_bridge.stop),
                ("board_dispatcher", board_dispatcher.stop),
                ("board", board.stop),
                ("instant_drop", instant_drop_watcher.stop),
                ("voice_notes", voice_notes.stop),
                ("router", router.stop),
                ("lifecycle", lifecycle.stop),
                ("presence", presence.stop),
                ("sessions", session_mgr.stop),
                ("mesh_hub", mesh_hub.stop),
                ("informs", informs.stop),
                ("approvals", approvals.stop),
                ("channel", channel.stop),
                ("workflows", workflows.close),
                ("media", media.close),
                ("db", db.close),
            ):
                try:
                    await fn()
                except Exception:
                    log.warning("Error stopping gateway component %s", name, exc_info=True)

    app = create_http_app(
        config=cfg,
        db=db,
        channel=channel,
        approvals=approvals,
        asks=asks,
        informs=informs,
        attachments=attachments,
        lifecycle=lifecycle,
        chat=chat,
        sessions=session_mgr,
        presence=presence,
        routing=routing,
        workflows=workflows,
        media=media,
        event_bus=event_bus,
        decision_engine=decision_engine,
        hitl_bridge=hitl_bridge,
        board=board,
        board_dispatcher=board_dispatcher,
        inference_bridge=inference_bridge,
        pim=pim,
        role_tokens=role_tokens,
        mesh_hub=mesh_hub,
        desktop_bridge=desktop_bridge,
        watchdog=watchdog,
        live_calls=live_calls,
        gateway_llm=gateway_llm,
        lifespan=lifespan,
    )
    app.state.biofeedback = biofeedback
    app.state.voice_notes = voice_notes
    return app


def configure_gateway_logging(log_level_name: str = "info") -> int:
    """Configure gateway root logging and silence noisy idle HTTP client loggers at INFO."""
    level = getattr(logging, log_level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if level >= logging.INFO:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
    else:
        logging.getLogger("httpx").setLevel(level)
        logging.getLogger("httpcore").setLevel(level)
    return level


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run mypai-gateway")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument(
        "--config",
        default=None,
        help="Path to gateway.yml (default: ~/.config/mypai/gateway.yml).",
    )
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args(argv)

    configure_gateway_logging(args.log_level)
    cfg = GatewayConfig()
    if args.host:
        cfg.host = args.host
    if args.port:
        cfg.port = args.port
    resolved_cfg = resolve_config_file(Path(args.config) if args.config else cfg.config_file)
    if resolved_cfg is not None:
        cfg.config_file = resolved_cfg

    app = build_app(cfg)
    uvicorn.run(
        app,
        host=cfg.host,
        port=cfg.port,
        log_level=args.log_level,
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main()
