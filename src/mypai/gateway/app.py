"""Lifespan supervisor and uvicorn entrypoint for mypai-principal-gateway."""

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
from mypai.gateway.channels.base import InboundEvent
from mypai.gateway.channels.signal import SignalChannel
from mypai.gateway.config import (
    GatewayConfig,
    NamedSessionConfig,
    load_gateway_file,
    resolve_config_file,
)
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.media import MediaPipeline
from mypai.gateway.polls import PollService
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.router import InboundRouter
from mypai.gateway.routing import PrincipalRoutingEngine
from mypai.gateway.sessions import NamedSessionManager
from mypai.gateway.workflow import DaguWorkflowTrigger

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
    media = MediaPipeline(cfg, db)
    workflows = DaguWorkflowTrigger(cfg)
    presence = PrincipalPresenceState(cfg.presence)

    router_holder: list[InboundRouter] = []

    async def _dispatch_event(event: InboundEvent) -> None:
        if router_holder:
            await router_holder[0].handle_event(event)

    channel = SignalChannel(cfg, db, _dispatch_event)
    session_mgr = NamedSessionManager(cfg, db, channel, session_specs)
    chat = session_mgr.primary_chat
    approvals = ApprovalService(cfg, db, channel, workflows=workflows)
    polls = PollService(cfg, db, channel)
    routing = PrincipalRoutingEngine(
        cfg,
        db,
        channel,
        approvals,
        polls,
        presence,
        sessions=session_mgr,
    )
    setter = getattr(chat, "set_deferred_consumer", None)
    if callable(setter):
        setter(routing.consume_deferred_digest)

    router = InboundRouter(
        cfg,
        db,
        channel,
        approvals,
        media,
        workflows,
        chat,
        polls=polls,
        sessions=session_mgr,
        presence=presence,
        routing=routing,
    )
    router_holder.append(router)

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncGenerator[None]:
        log.info(
            "Starting mypai-principal-gateway on %s:%d (%d named session(s): %s)",
            cfg.host,
            cfg.port,
            len(session_mgr.names),
            ", ".join(session_mgr.names) or "none",
        )
        await db.connect()
        try:
            await db.prune_expired_gateway_events()
        except Exception:
            log.debug("Initial gateway event pruning skipped", exc_info=True)
        await channel.start()
        await approvals.start()
        await polls.start()
        await session_mgr.start()
        try:
            yield
        finally:
            log.info("Stopping mypai-principal-gateway")
            for name, fn in (
                ("router", router.stop),
                ("presence", presence.stop),
                ("sessions", session_mgr.stop),
                ("polls", polls.stop),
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

    return create_http_app(
        config=cfg,
        db=db,
        channel=channel,
        approvals=approvals,
        polls=polls,
        chat=chat,
        sessions=session_mgr,
        presence=presence,
        routing=routing,
        workflows=workflows,
        lifespan=lifespan,
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run mypai-principal-gateway (:22085)")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument(
        "--config",
        default=None,
        help="Path to gateway.yml (default: ~/.config/mypai/gateway.yml or repo config/gateway.yml).",
    )
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg = GatewayConfig()
    if args.host:
        cfg.host = args.host
    if args.port:
        cfg.port = args.port
    resolved_cfg = resolve_config_file(Path(args.config) if args.config else cfg.config_file)
    if resolved_cfg is not None:
        cfg.config_file = resolved_cfg

    app = build_app(cfg)
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level=args.log_level)


if __name__ == "__main__":
    main()
