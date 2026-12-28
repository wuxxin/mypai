"""Unified lifecycle engine: shared reaper & Postgres LISTEN/NOTIFY coordinator."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Literal

from mypai.gateway.approvals import ApprovalService
from mypai.gateway.asks import AskService
from mypai.gateway.attachments import AttachmentStore
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.informs import InformService
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.telemetry import (
    DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS,
    TurnTelemetryService,
)
from mypai.rpc.process import iso_utc

if TYPE_CHECKING:
    from mypai.gateway.events import UiEventBus

log = logging.getLogger(__name__)

STATE_KEY_PIM_REMINDED = "pim_reminded_events"
PIM_REMINDER_DEDUP_RETENTION = timedelta(hours=48)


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
        pim: Any = None,
    ) -> None:
        self._cfg = config
        self._db = db
        self._approvals = approvals
        self._asks = asks
        self._informs = informs
        self._attachments = attachments
        self._presence = presence
        self._event_bus = event_bus
        self._pim = pim
        self._reminded_fallback: dict[str, str] = {}
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._tick_count: int = 0

    def set_pim(self, pim: Any) -> None:
        self._pim = pim

    def build_ritual_pim_context(
        self,
        *,
        ritual: Literal["morning", "evening"] = "morning",
        now: datetime | None = None,
        max_events: int = 10,
        max_unread_mail: int = 8,
    ) -> dict[str, Any] | None:
        """Build structured PIM context for morning/evening ConversationStarter rituals."""
        if self._pim is None or not self._cfg.pim.enabled:
            return None
        from mypai.gateway.pim import PimSnapshotReader, build_ritual_pim_context

        if isinstance(self._pim, PimSnapshotReader):
            return build_ritual_pim_context(
                self._pim,
                ritual=ritual,
                now=now,
                max_events=max_events,
                max_unread_mail=max_unread_mail,
            )
        ritual_fn = getattr(self._pim, "ritual_context", None)
        if callable(ritual_fn):
            res = ritual_fn(
                ritual=ritual,
                now=now,
                max_events=max_events,
                max_unread_mail=max_unread_mail,
            )
            return res if isinstance(res, dict) else None
        return None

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

    @staticmethod
    def _prune_reminded_map(
        raw_map: Any,
        now: datetime,
    ) -> tuple[dict[str, str], bool]:
        if not isinstance(raw_map, dict):
            return {}, False
        cutoff = now - PIM_REMINDER_DEDUP_RETENTION
        kept: dict[str, str] = {}
        pruned = False
        for fp, ts_val in raw_map.items():
            if not isinstance(fp, str) or not isinstance(ts_val, str):
                pruned = True
                continue
            try:
                text = ts_val[:-1] + "+00:00" if ts_val.endswith(("Z", "z")) else ts_val
                parsed = datetime.fromisoformat(text)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                else:
                    parsed = parsed.astimezone(timezone.utc)
            except ValueError:
                pruned = True
                continue
            if parsed < cutoff:
                pruned = True
                continue
            kept[fp] = ts_val
        return kept, pruned

    async def _run_pim_tick(self, *, now: datetime | None = None) -> int:
        """Sync PIM in_meeting presence and emit deterministic upcoming-event reminders."""
        if self._pim is None or not self._cfg.pim.enabled:
            return 0
        cur = now if now is not None else datetime.now(timezone.utc)
        if cur.tzinfo is None:
            cur = cur.replace(tzinfo=timezone.utc)
        else:
            cur = cur.astimezone(timezone.utc)

        # 1. Read PIM summary once and sync soft in_meeting presence (never touches Pulse call-hold)
        calendar_untrusted = False
        pim_summary: Any = None
        if hasattr(self._pim, "summary"):
            try:
                try:
                    pim_summary = self._pim.summary(now=cur)
                except TypeError:
                    pim_summary = self._pim.summary()
                is_configured = bool(getattr(pim_summary, "configured", True))
                is_stale = bool(getattr(pim_summary, "stale", False))
                err_sources = {
                    str(s).strip().lower()
                    for s in (getattr(pim_summary, "error_sources", None) or ())
                    if str(s).strip()
                }
                calendar_untrusted = (
                    (not is_configured)
                    or is_stale
                    or ("calendar" in err_sources)
                    or ("snapshot" in err_sources)
                )
                if self._presence is not None:
                    in_meeting = (
                        False
                        if calendar_untrusted
                        else bool(getattr(pim_summary, "in_meeting", False))
                    )
                    changed = self._presence.update_meeting_state(
                        in_meeting,
                        quiet_presence=self._cfg.pim.in_meeting_quiet_presence,
                    )
                    if changed:
                        self._publish("presence", self._presence.snapshot(cur))
            except Exception:
                log.warning("Lifecycle PIM presence sync failed", exc_info=True)
                calendar_untrusted = True
                if self._presence is not None:
                    changed = self._presence.update_meeting_state(
                        False,
                        quiet_presence=self._cfg.pim.in_meeting_quiet_presence,
                    )
                    if changed:
                        self._publish("presence", self._presence.snapshot(cur))

        # 2. Deterministic calendar reminders (concise title + time + calendar/location only)
        if (
            calendar_untrusted
            or not self._cfg.pim.reminder_enabled
            or self._informs is None
            or not hasattr(self._pim, "due_reminders")
        ):
            return 0

        try:
            candidates = self._pim.due_reminders(
                now=cur,
                lead_minutes=self._cfg.pim.reminder_lead_minutes,
            )
        except Exception:
            log.warning("Lifecycle PIM reminder scan failed", exc_info=True)
            return 0

        use_db = (
            self._db is not None
            and hasattr(self._db, "get_state")
            and hasattr(self._db, "set_state")
        )
        if use_db:
            assert self._db is not None
            try:
                stored = await self._db.get_state(STATE_KEY_PIM_REMINDED, {})
            except Exception:
                log.debug("Could not read pim_reminded_events state", exc_info=True)
                return 0
        else:
            stored = self._reminded_fallback

        reminded_map, dirty = self._prune_reminded_map(stored, cur)
        sent = 0

        for cand in candidates:
            fp = str(cand.fingerprint)
            if fp in reminded_map:
                continue

            time_range = f"{cand.start} – {cand.end}" if cand.end else cand.start
            body_lines = [f"Time: {time_range}"]
            fields: list[tuple[str, str]] = [("Time", time_range)]
            if cand.calendar:
                body_lines.append(f"Calendar: {cand.calendar}")
                fields.append(("Calendar", cand.calendar))
            if cand.location:
                body_lines.append(f"Location: {cand.location}")
                fields.append(("Location", cand.location))

            mins_until = int(cand.minutes_until)
            title = (
                f"Starting now: {cand.title}"
                if mins_until <= 0
                else f"Upcoming in {mins_until}m: {cand.title}"
            )
            try:
                await self._informs.create_inform(
                    body="\n".join(body_lines),
                    title=title,
                    fields=fields,
                    tier="info",
                    urgency="normal",
                    source="pim-calendar",
                    idempotency_key=f"pim-reminder:{fp}",
                    metadata={
                        "pim_event_fingerprint": fp,
                        "minutes_until": mins_until,
                        "reminder_lead_minutes": int(self._cfg.pim.reminder_lead_minutes),
                    },
                )
                reminded_map[fp] = iso_utc(cur) or cur.isoformat()
                dirty = True
                sent += 1
            except Exception:
                log.warning("Failed to emit PIM calendar reminder %s", fp, exc_info=True)

        if dirty:
            if use_db:
                assert self._db is not None
                try:
                    await self._db.set_state(STATE_KEY_PIM_REMINDED, reminded_map)
                except Exception:
                    log.warning("Failed to persist pim_reminded_events state", exc_info=True)
            else:
                self._reminded_fallback = reminded_map

        return sent

    async def tick(
        self,
        *,
        prune_housekeeping: bool = False,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Run one unified lifecycle sweep across approvals, asks, informs, PIM, and timers."""
        self._tick_count += 1
        summary: dict[str, int] = {
            "approvals_expired": 0,
            "asks_answered": 0,
            "asks_expired": 0,
            "informs_timed_out": 0,
            "presence_timers_cleared": 0,
            "attachments_pruned": 0,
        }

        if self._approvals is not None:
            try:
                ap_res = await self._approvals.reap_overdue()
                summary["approvals_expired"] = len(ap_res.get("expired", []))
                if summary["approvals_expired"]:
                    self._publish(
                        "approvals",
                        {
                            "action": "lifecycle_reap",
                            "expired": summary["approvals_expired"],
                        },
                    )
            except Exception:
                log.warning("Lifecycle approval sweep failed", exc_info=True)

        if self._asks is not None:
            try:
                ask_res = await self._asks.reap_overdue()
                summary["asks_answered"] = len(ask_res.get("answered", []))
                summary["asks_expired"] = len(ask_res.get("expired", []))
                if summary["asks_answered"] or summary["asks_expired"]:
                    self._publish(
                        "asks",
                        {
                            "action": "lifecycle_reap",
                            "answered": summary["asks_answered"],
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
                cleared = (
                    self._presence.check_timers(now=now)
                    if now is not None
                    else self._presence.check_timers()
                )
                summary["presence_timers_cleared"] = len(cleared)
                if cleared:
                    snap = (
                        self._presence.snapshot(now)
                        if now is not None
                        else self._presence.snapshot()
                    )
                    self._publish("presence", snap)
            except Exception:
                log.warning("Lifecycle presence timer check failed", exc_info=True)

        if self._pim is not None and self._cfg.pim.enabled:
            summary["pim_reminders_sent"] = 0
            try:
                summary["pim_reminders_sent"] = await self._run_pim_tick(now=now)
            except Exception:
                log.warning("Lifecycle PIM sweep failed", exc_info=True)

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

        if self._db is not None and hasattr(self._db, "reap_stale_running_turn_telemetry"):
            try:
                reaped = await self._db.reap_stale_running_turn_telemetry(
                    max_age_seconds=DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS,
                )
                if reaped > 0:
                    summary["telemetry_reaped"] = reaped
                    log.info("Reaped %d stale running turn telemetry row(s)", reaped)
                    self._publish(
                        "telemetry",
                        {
                            "action": "stale_reap",
                            "reaped": reaped,
                        },
                    )
            except Exception:
                log.debug("Stale running turn telemetry reaping skipped", exc_info=True)

        ticks_per_hour = max(
            1, round(3600.0 / max(1.0, float(self._cfg.lifecycle_reaper_interval_seconds)))
        )
        if prune_housekeeping or (self._tick_count % ticks_per_hour == 0):
            if self._db is not None and hasattr(self._db, "prune_expired_turn_telemetry"):
                try:
                    await self._db.prune_expired_turn_telemetry()
                except Exception:
                    log.debug("Turn telemetry expiry pruning skipped", exc_info=True)
            if self._db is not None and hasattr(self._db, "upsert_weekly_telemetry_rollup"):
                try:
                    telemetry_svc = TurnTelemetryService(
                        self._db,
                        event_bus=self._event_bus,
                        retention_days=self._cfg.telemetry.retention_days,
                    )
                    await telemetry_svc.refresh_weekly_rollups()
                except Exception:
                    log.debug("Periodic weekly telemetry rollup refresh skipped", exc_info=True)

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
