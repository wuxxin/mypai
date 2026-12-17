"""Unified lifecycle engine: shared reaper & Postgres LISTEN/NOTIFY coordinator."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from mypai.gateway.approvals import ApprovalService
from mypai.gateway.asks import AskService
from mypai.gateway.attachments import AttachmentStore
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.informs import InformService
from mypai.gateway.presence import PrincipalPresenceState

if TYPE_CHECKING:
    from mypai.gateway.events import UiEventBus

log = logging.getLogger(__name__)


class LifecycleEngine:
    """Single shared lifecycle reaper & LISTEN/NOTIFY hub for approvals, asks, and informs."""

    def __init__(
        self,
        config: GatewayConfig,
        db: GatewayDatabase | None,
        *,
        approvals: ApprovalService | None = None,
        asks: AskService | None = None,
        informs: InformService | None = None,
        attachments: AttachmentStore | None = None,
        presence: PrincipalPresenceState | None = None,
        event_bus: UiEventBus | None = None,
    ) -> None:
        self._cfg = config
        self._db = db
        self._approvals = approvals
        self._asks = asks
        self._informs = informs
        self._attachments = attachments
        self._presence = presence
        self._event_bus = event_bus
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._tick_count: int = 0

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if self.running:
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._reaper_loop(), name="gateway-lifecycle-reaper")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def register_waiter(self, kind: str, item_id: str) -> asyncio.Event:
        if self._db is None:
            return asyncio.Event()
        return self._db.register_request_waiter(kind, item_id)

    def unregister_waiter(self, kind: str, item_id: str, event: asyncio.Event) -> None:
        if self._db is not None:
            self._db.unregister_request_waiter(kind, item_id, event)

    async def notify_resolved(self, kind: str, item_id: str) -> None:
        if self._db is not None:
            await self._db.notify_request_resolved(kind, item_id)

    def _publish(self, topic: str, data: dict[str, Any]) -> None:
        if self._event_bus is not None:
            try:
                self._event_bus.publish(topic, data)
            except Exception:
                pass

    async def tick(self, *, prune_housekeeping: bool = False) -> dict[str, int]:
        """Run one unified lifecycle sweep across approvals, asks, informs, and timers."""
        self._tick_count += 1
        summary: dict[str, int] = {
            "approvals_parked": 0,
            "approvals_expired": 0,
            "asks_answered": 0,
            "asks_parked": 0,
            "asks_expired": 0,
            "informs_timed_out": 0,
            "presence_flushes": 0,
            "attachments_pruned": 0,
        }

        if self._approvals is not None:
            try:
                ap_res = await self._approvals.reap_overdue()
                summary["approvals_parked"] = len(ap_res.get("parked", []))
                summary["approvals_expired"] = len(ap_res.get("expired", []))
                if summary["approvals_parked"] or summary["approvals_expired"]:
                    self._publish(
                        "approvals",
                        {
                            "action": "lifecycle_reap",
                            "parked": summary["approvals_parked"],
                            "expired": summary["approvals_expired"],
                        },
                    )
            except Exception:
                log.warning("Lifecycle approval sweep failed", exc_info=True)

        if self._asks is not None:
            try:
                ask_res = await self._asks.reap_overdue()
                summary["asks_answered"] = len(ask_res.get("answered", []))
                summary["asks_parked"] = len(ask_res.get("parked", []))
                summary["asks_expired"] = len(ask_res.get("expired", []))
                if summary["asks_answered"] or summary["asks_parked"] or summary["asks_expired"]:
                    self._publish(
                        "asks",
                        {
                            "action": "lifecycle_reap",
                            "answered": summary["asks_answered"],
                            "parked": summary["asks_parked"],
                            "expired": summary["asks_expired"],
                        },
                    )
            except Exception:
                log.warning("Lifecycle ask sweep failed", exc_info=True)

        if self._informs is not None:
            try:
                fired = await self._informs.reap_unread_timeouts()
                summary["informs_timed_out"] = len(fired)
                if summary["informs_timed_out"]:
                    self._publish(
                        "informs",
                        {"action": "unread_timeout", "count": summary["informs_timed_out"]},
                    )
            except Exception:
                log.warning("Lifecycle inform unread-timeout sweep failed", exc_info=True)

        if self._presence is not None:
            try:
                triggered = self._presence.check_timers()
                summary["presence_flushes"] = len(triggered)
                if triggered:
                    self._publish("presence", self._presence.snapshot())
            except Exception:
                log.warning("Lifecycle presence timer check failed", exc_info=True)

        if prune_housekeeping or (self._tick_count % 30 == 0):
            if self._attachments is not None:
                try:
                    summary["attachments_pruned"] = await self._attachments.prune_expired()
                except Exception:
                    log.debug("Attachment expiry pruning skipped", exc_info=True)
            if self._db is not None:
                try:
                    await self._db.prune_expired_gateway_events()
                    await self._db.prune_expired_ui_sessions()
                except Exception:
                    log.debug("Gateway event/session pruning skipped", exc_info=True)

        ticks_per_hour = max(
            1, round(3600.0 / max(1.0, float(self._cfg.lifecycle_reaper_interval_seconds)))
        )
        if prune_housekeeping or (self._tick_count % ticks_per_hour == 0):
            if self._db is not None and hasattr(self._db, "prune_expired_turn_telemetry"):
                try:
                    await self._db.prune_expired_turn_telemetry()
                except Exception:
                    log.debug("Turn telemetry expiry pruning skipped", exc_info=True)

        return summary

    async def _reaper_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.tick()
            except Exception:
                log.warning("Lifecycle reaper iteration failed", exc_info=True)
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self._cfg.lifecycle_reaper_interval_seconds,
                )
            except TimeoutError:
                continue
