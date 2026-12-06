"""Lifespan supervisor and uvicorn entrypoint for mypai-principal-gateway."""

from __future__ import annotations

import argparse
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import uvicorn
from starlette.applications import Starlette

from mypai.gateway.api import create_http_app
from mypai.gateway.approvals import ApprovalService
from mypai.gateway.backends import StubChatController
from mypai.gateway.channels.base import InboundEvent
from mypai.gateway.channels.signal import SignalChannel
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.media import MediaPipeline
from mypai.gateway.polls import PollService
from mypai.gateway.router import InboundRouter
from mypai.gateway.workflow import DaguWorkflowTrigger

log = logging.getLogger(__name__)


def build_app(config: GatewayConfig | None = None) -> Starlette:
    """Assemble the complete gateway ASGI application with managed lifespan."""
    cfg = config or GatewayConfig()
    db = GatewayDatabase(cfg.postgres_dsn)
    media = MediaPipeline(cfg, db)
    workflows = DaguWorkflowTrigger(cfg)
    chat = StubChatController()

    router_holder: list[InboundRouter] = []

    async def _dispatch_event(event: InboundEvent) -> None:
        if router_holder:
            await router_holder[0].handle_event(event)

    channel = SignalChannel(cfg, db, _dispatch_event)
    approvals = ApprovalService(cfg, db, channel, workflows=workflows)
    polls = PollService(cfg, db, channel)
    router = InboundRouter(cfg, db, channel, approvals, media, workflows, chat, polls=polls)
    router_holder.append(router)

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncGenerator[None]:
        log.info("Starting mypai-principal-gateway on %s:%d", cfg.host, cfg.port)
        await db.connect()
        await channel.start()
        await approvals.start()
        await polls.start()
        try:
            yield
        finally:
            log.info("Stopping mypai-principal-gateway")
            await router.stop()
            await polls.stop()
            await approvals.stop()
            await channel.stop()
            await workflows.close()
            await media.close()
            await db.close()

    return create_http_app(
        config=cfg,
        db=db,
        channel=channel,
        approvals=approvals,
        polls=polls,
        chat=chat,
        lifespan=lifespan,
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run mypai-principal-gateway (:22085)")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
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

    app = build_app(cfg)
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level=args.log_level)


if __name__ == "__main__":
    main()
