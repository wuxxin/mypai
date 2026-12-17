"""Principal presence state: desktop availability, sticky messenger, silent hours, DND & auto-flush."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from zoneinfo import ZoneInfo

from mypai.gateway.config import PresenceConfig
from mypai.gateway.schemas import InformTier, RoutingReason, TargetChannel
from mypai.rpc.process import iso_utc

log = logging.getLogger(__name__)

InformTarget = Literal["desktop", "messenger", "cc_both", "deferred"]
InteractiveTarget = Literal["desktop", "messenger", "cc_both", "parked"]
InteractionChannel = Literal["desktop", "messenger"]
PresenceReturnCallback = Callable[[str], Awaitable[Any]]
PresenceFlushCallback = Callable[[InteractionChannel, str], Awaitable[Any]]

# Snapshot fields that change only when a routing decision input flips.
ROUTING_SIGNATURE_KEYS: tuple[str, ...] = (
    "preferred_channel",
    "last_interaction_channel",
    "desktop_bridge_connected",
    "desktop_active",
    "desktop_available",
    "desktop_locked",
    "desktop_dnd",
    "manual_dnd",
    "burst_dnd",
    "in_silent_hours",
    "messenger_silent",
    "inform_target",
    "interactive_target",
)

STATE_KEY_LAST_INTERACTION = "last_interaction_channel"
STATE_KEY_MANUAL_DND = "manual_dnd"


def _parse_minutes(hhmm: str) -> int:
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def _normalize_interaction_channel(channel: str) -> InteractionChannel:
    clean = channel.strip().lower()
    if clean in ("messenger", "signal"):
        return "messenger"
    return "desktop"


class PrincipalPresenceState:
    """Tracks desktop availability, sticky interaction channel, silent hours, DND, and auto-flush."""

    def __init__(
        self,
        config: PresenceConfig,
        *,
        db: Any = None,
        on_presence_return: PresenceReturnCallback | None = None,
        on_auto_flush: PresenceFlushCallback | None = None,
    ) -> None:
        self._cfg = config
        self._db = db
        self._on_presence_return = on_presence_return
        self._on_auto_flush = on_auto_flush

        self.last_messenger_input_at: datetime | None = None
        self.last_desktop_active_at: datetime | None = None
        self.last_interaction_channel: InteractionChannel = "desktop"
        self.last_interaction_at: datetime | None = None
        self.desktop_bridge_connected: bool = False
        self.desktop_active: bool = False
        self.desktop_idle_ms: int = 0
        self.desktop_locked: bool = False
        self.desktop_dnd: bool = False
        self.manual_dnd: bool = False
        self.manual_dnd_until: datetime | None = None
        self.burst_dnd: bool = False
        self.burst_dnd_until: datetime | None = None
        self._messenger_outbound_ts: deque[datetime] = deque()

        self._desktop_was_available: bool = False
        self._was_in_silent_hours: bool = self.is_in_silent_hours()
        self._return_task: asyncio.Task[None] | None = None
        self._burst_expiry_task: asyncio.Task[None] | None = None
        self._manual_dnd_expiry_task: asyncio.Task[None] | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def set_db(self, db: Any) -> None:
        self._db = db

    def set_return_callback(self, callback: PresenceReturnCallback | None) -> None:
        self._on_presence_return = callback

    def set_flush_callback(self, callback: PresenceFlushCallback | None) -> None:
        self._on_auto_flush = callback

    def _spawn_bg(self, coro: Awaitable[Any], *, name: str) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # Close coroutine cleanly if invoked outside a running loop (sync unit tests)
            close_fn = getattr(coro, "close", None)
            if callable(close_fn):
                close_fn()
            return
        task: asyncio.Task[Any] = asyncio.create_task(self._run_bg(coro, name), name=name)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _run_bg(self, coro: Awaitable[Any], name: str) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            return
        except Exception:
            log.warning("Presence background task %s failed", name, exc_info=True)

    async def load_persisted_state(self) -> None:
        """Restore durable last_interaction_channel and manual_dnd from principal_gateway_state."""
        if self._db is None or not hasattr(self._db, "get_state"):
            return
        try:
            saved_channel = await self._db.get_state(STATE_KEY_LAST_INTERACTION)
            if isinstance(saved_channel, dict):
                ch = saved_channel.get("channel")
                if ch in ("desktop", "messenger"):
                    self.last_interaction_channel = ch
                at_raw = saved_channel.get("at")
                if isinstance(at_raw, str) and at_raw.strip():
                    try:
                        parsed = datetime.fromisoformat(at_raw)
                        if parsed.tzinfo is None:
                            parsed = parsed.replace(tzinfo=timezone.utc)
                        self.last_interaction_at = parsed
                        if self.last_interaction_channel == "messenger":
                            self.last_messenger_input_at = parsed
                    except ValueError:
                        pass
            saved_dnd = await self._db.get_state(STATE_KEY_MANUAL_DND)
            if isinstance(saved_dnd, dict) and isinstance(saved_dnd.get("enabled"), bool):
                until_dt: datetime | None = None
                until_raw = saved_dnd.get("until")
                if isinstance(until_raw, str) and until_raw.strip():
                    try:
                        until_dt = datetime.fromisoformat(until_raw)
                        if until_dt.tzinfo is None:
                            until_dt = until_dt.replace(tzinfo=timezone.utc)
                    except ValueError:
                        until_dt = None
                now = self._now(None)
                if saved_dnd["enabled"] and (until_dt is None or until_dt > now):
                    self.manual_dnd = True
                    self.manual_dnd_until = until_dt
                    if until_dt is not None:
                        self._schedule_manual_dnd_expiry((until_dt - now).total_seconds())
                else:
                    self.manual_dnd = False
                    self.manual_dnd_until = None
        except Exception:
            log.debug("Could not restore persisted presence state", exc_info=True)

    def _persist_state(self, key: str, value: Any) -> None:
        if self._db is None or not hasattr(self._db, "set_state"):
            return

        async def _write() -> None:
            await self._db.set_state(key, value)

        self._spawn_bg(_write(), name=f"presence-persist-{key}")

    def _trigger_flush(self, channel: InteractionChannel, reason: str) -> None:
        if self._on_auto_flush is None:
            return
        cb = self._on_auto_flush
        self._spawn_bg(cb(channel, reason), name=f"presence-flush-{channel}-{reason}")

    async def stop(self) -> None:
        tasks: list[asyncio.Task[Any]] = [
            t
            for t in (self._return_task, self._burst_expiry_task, self._manual_dnd_expiry_task)
            if t is not None and not t.done()
        ]
        tasks.extend(t for t in list(self._bg_tasks) if not t.done())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._return_task = None
        self._burst_expiry_task = None
        self._manual_dnd_expiry_task = None
        self._bg_tasks.clear()

    def _now(self, now: datetime | None) -> datetime:
        if now is None:
            return datetime.now(timezone.utc)
        return now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)

    def _clear_expired_dnd(self, now: datetime) -> tuple[bool, bool]:
        manual_expired = False
        burst_expired = False
        if self.manual_dnd and self.manual_dnd_until is not None and now >= self.manual_dnd_until:
            self.manual_dnd = False
            self.manual_dnd_until = None
            manual_expired = True
            self._persist_state(STATE_KEY_MANUAL_DND, {"enabled": False, "until": None})
        if self.burst_dnd and self.burst_dnd_until is not None and now >= self.burst_dnd_until:
            self.burst_dnd = False
            self.burst_dnd_until = None
            burst_expired = True
        return manual_expired, burst_expired

    def is_in_silent_hours(self, now: datetime | None = None) -> bool:
        sh = self._cfg.messenger_silent_hours
        if not sh.enabled:
            return False
        local_dt = self._now(now).astimezone(ZoneInfo(sh.timezone))
        cur_min = local_dt.hour * 60 + local_dt.minute
        start_min = _parse_minutes(sh.start)
        end_min = _parse_minutes(sh.end)
        if start_min == end_min:
            return False
        if start_min < end_min:
            return start_min <= cur_min < end_min
        # Overnight wrap (e.g. 23:00 -> 07:30)
        return cur_min >= start_min or cur_min < end_min

    def is_messenger_silent(self, now: datetime | None = None) -> bool:
        cur = self._now(now)
        self._clear_expired_dnd(cur)
        return self.manual_dnd or self.burst_dnd or self.is_in_silent_hours(cur)

    def is_desktop_available(self, now: datetime | None = None) -> bool:
        """Honor the bridge ``active`` flag directly alongside lock, DND, and AFK threshold."""
        cur = self._now(now)
        self._clear_expired_dnd(cur)
        if not self.desktop_bridge_connected or not self.desktop_active:
            return False
        if self.desktop_locked or self.desktop_dnd or self.manual_dnd:
            return False
        afk_ms = self._cfg.desktop_idle_afk_seconds * 1000
        return self.desktop_idle_ms < afk_ms

    def _is_messenger_sticky_active(self, now: datetime) -> bool:
        if self.last_interaction_channel != "messenger":
            return False
        ttl = self._cfg.messenger_sticky_ttl_seconds
        if ttl is None:
            return True
        ref = self.last_messenger_input_at or self.last_interaction_at
        if ref is None:
            return False
        return (now - ref).total_seconds() < float(ttl)

    def preferred_channel(self, now: datetime | None = None) -> InteractionChannel:
        """Resolve sticky ``auto`` channel preference (``desktop`` or ``messenger``).

        Passive desktop mouse/idle never overrides ``sticky_messenger``; return to ``desktop``
        happens on real desktop/UI/terminal interaction or after ``messenger_sticky_ttl_seconds``
        of messenger silence while desktop is active.
        """
        cur = self._now(now)
        if not self.is_desktop_available(cur):
            return "messenger"
        if self._is_messenger_sticky_active(cur):
            return "messenger"
        return "desktop"

    def record_interaction(
        self,
        channel: str,
        *,
        now: datetime | None = None,
    ) -> InteractionChannel:
        """Record a real principal interaction (approval, ask, inform read/react, chat, UI)."""
        cur = self._now(now)
        norm = _normalize_interaction_channel(channel)
        self.last_interaction_channel = norm
        self.last_interaction_at = cur
        if norm == "messenger":
            self.last_messenger_input_at = cur
        self._persist_state(
            STATE_KEY_LAST_INTERACTION,
            {"channel": norm, "at": iso_utc(cur)},
        )
        return norm

    def record_messenger_input(self, now: datetime | None = None) -> None:
        self.record_interaction("messenger", now=now)

    def record_messenger_outbound(self, now: datetime | None = None) -> bool:
        """Record an outbound messenger send; engage burst DND if > x messages occur in y min.

        Returns True on the transition that engages (or extends) burst DND.
        """
        cfg = self._cfg.messenger_burst_dnd
        if not cfg.active:
            return False
        assert cfg.max_messages is not None
        assert cfg.window_minutes is not None
        assert cfg.dnd_minutes is not None

        cur = self._now(now)
        self._clear_expired_dnd(cur)
        cutoff = cur - timedelta(minutes=cfg.window_minutes)
        while self._messenger_outbound_ts and self._messenger_outbound_ts[0] < cutoff:
            self._messenger_outbound_ts.popleft()
        self._messenger_outbound_ts.append(cur)

        if len(self._messenger_outbound_ts) > cfg.max_messages:
            self._messenger_outbound_ts.clear()
            until = cur + timedelta(minutes=cfg.dnd_minutes)
            self.burst_dnd = True
            self.burst_dnd_until = (
                max(self.burst_dnd_until, until) if self.burst_dnd_until is not None else until
            )
            self._schedule_burst_dnd_expiry(cfg.dnd_minutes * 60.0)
            log.warning(
                "Messenger burst DND engaged for %.1fm (> %d outbound msgs in %.1fm; until %s)",
                cfg.dnd_minutes,
                cfg.max_messages,
                cfg.window_minutes,
                iso_utc(self.burst_dnd_until),
            )
            return True
        return False

    def _schedule_burst_dnd_expiry(self, delay_seconds: float) -> None:
        if self._on_presence_return is None and self._on_auto_flush is None:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._burst_expiry_task is not None and not self._burst_expiry_task.done():
            self._burst_expiry_task.cancel()

        async def _expire() -> None:
            try:
                if delay_seconds > 0:
                    await asyncio.sleep(delay_seconds)
                cur = self._now(None)
                self._clear_expired_dnd(cur)
                if not self.is_messenger_silent(cur):
                    if self._on_auto_flush is not None:
                        await self._on_auto_flush("messenger", "burst_dnd_expired")
                    if self._on_presence_return is not None:
                        await self._on_presence_return("burst_dnd_expired")
            except asyncio.CancelledError:
                return
            except Exception:
                log.warning("Burst-DND expiry callback failed", exc_info=True)

        self._burst_expiry_task = asyncio.create_task(_expire(), name="presence-burst-dnd-expiry")

    def _schedule_manual_dnd_expiry(self, delay_seconds: float) -> None:
        if self._on_auto_flush is None and self._on_presence_return is None:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._manual_dnd_expiry_task is not None and not self._manual_dnd_expiry_task.done():
            self._manual_dnd_expiry_task.cancel()

        async def _expire() -> None:
            try:
                if delay_seconds > 0:
                    await asyncio.sleep(delay_seconds)
                cur = self._now(None)
                self._clear_expired_dnd(cur)
                if not self.is_messenger_silent(cur) and self._on_auto_flush is not None:
                    await self._on_auto_flush("messenger", "manual_dnd_expired")
                if self.is_desktop_available(cur) and self._on_auto_flush is not None:
                    await self._on_auto_flush("desktop", "manual_dnd_expired")
                if self._on_presence_return is not None:
                    await self._on_presence_return("manual_dnd_expired")
            except asyncio.CancelledError:
                return
            except Exception:
                log.warning("Manual-DND expiry callback failed", exc_info=True)

        self._manual_dnd_expiry_task = asyncio.create_task(
            _expire(), name="presence-manual-dnd-expiry"
        )

    def check_timers(self, now: datetime | None = None) -> list[tuple[InteractionChannel, str]]:
        """Check for expired DND timers or silent-hours lift; trigger async auto-flush callbacks."""
        cur = self._now(now)
        manual_expired, burst_expired = self._clear_expired_dnd(cur)
        in_silent = self.is_in_silent_hours(cur)
        silent_lifted = self._was_in_silent_hours and not in_silent
        self._was_in_silent_hours = in_silent

        triggered: list[tuple[InteractionChannel, str]] = []
        if manual_expired:
            if not self.is_messenger_silent(cur):
                triggered.append(("messenger", "manual_dnd_expired"))
            if self.is_desktop_available(cur):
                triggered.append(("desktop", "manual_dnd_expired"))
        if burst_expired and not self.is_messenger_silent(cur):
            triggered.append(("messenger", "burst_dnd_expired"))
        if silent_lifted and not self.is_messenger_silent(cur):
            triggered.append(("messenger", "silent_hours_ended"))

        for ch, reason in triggered:
            self._trigger_flush(ch, reason)
        return triggered

    def set_manual_dnd(
        self,
        enabled: bool,
        *,
        duration_seconds: float | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        cur = self._now(now)
        was_silent_dnd = self.manual_dnd or self.burst_dnd
        self.manual_dnd = enabled
        if enabled and duration_seconds is not None and duration_seconds > 0:
            self.manual_dnd_until = cur + timedelta(seconds=duration_seconds)
            self._schedule_manual_dnd_expiry(duration_seconds)
        else:
            self.manual_dnd_until = None
            if self._manual_dnd_expiry_task is not None and not self._manual_dnd_expiry_task.done():
                self._manual_dnd_expiry_task.cancel()
                self._manual_dnd_expiry_task = None
        if not enabled:
            # Explicit /dnd off clears burst auto-DND too so the principal always has full override
            self.burst_dnd = False
            self.burst_dnd_until = None
            self._messenger_outbound_ts.clear()
            if self._burst_expiry_task is not None and not self._burst_expiry_task.done():
                self._burst_expiry_task.cancel()
                self._burst_expiry_task = None

        self._persist_state(
            STATE_KEY_MANUAL_DND,
            {"enabled": self.manual_dnd, "until": iso_utc(self.manual_dnd_until)},
        )

        if was_silent_dnd and not enabled:
            if not self.is_messenger_silent(cur):
                self._trigger_flush("messenger", "manual_dnd_off")
            if self.is_desktop_available(cur):
                self._trigger_flush("desktop", "manual_dnd_off")
        return self.snapshot(cur)

    def update_desktop_state(
        self,
        *,
        active: bool,
        idle_ms: int = 0,
        locked: bool = False,
        dnd: bool = False,
        connected: bool = True,
        now: datetime | None = None,
    ) -> bool:
        """Update desktop state from mypai-desktop-bridge. Returns True on AFK -> active flip."""
        cur = self._now(now)
        was_available = self._desktop_was_available
        was_dnd = self.desktop_dnd

        self.desktop_bridge_connected = bool(connected)
        self.desktop_active = bool(active)
        self.desktop_idle_ms = max(0, int(idle_ms))
        self.desktop_locked = bool(locked)
        self.desktop_dnd = bool(dnd)

        now_available = self.is_desktop_available(cur)
        if now_available:
            self.last_desktop_active_at = cur

        self._desktop_was_available = now_available
        dnd_lifted = was_dnd and (not self.desktop_dnd) and now_available
        returned = (not was_available) and now_available

        if dnd_lifted:
            self._trigger_flush("desktop", "desktop_dnd_off")
        if returned:
            self._schedule_presence_return("desktop_active")
        elif not now_available and self._return_task is not None and not self._return_task.done():
            self._return_task.cancel()
            self._return_task = None
        return returned

    def _schedule_presence_return(self, reason: str) -> None:
        if self._on_presence_return is None and self._on_auto_flush is None:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._return_task is not None and not self._return_task.done():
            self._return_task.cancel()
        delay = float(self._cfg.desktop_return_debounce_seconds)

        async def _debounced() -> None:
            try:
                if delay > 0:
                    await asyncio.sleep(delay)
                if self.is_desktop_available():
                    if self._on_presence_return is not None:
                        await self._on_presence_return(reason)
                    elif self._on_auto_flush is not None:
                        await self._on_auto_flush("desktop", reason)
            except asyncio.CancelledError:
                return
            except Exception:
                log.warning("Presence-return callback failed", exc_info=True)

        self._return_task = asyncio.create_task(_debounced(), name="presence-return-debounce")

    def _defer_reason(self, cur: datetime) -> RoutingReason:
        if self.is_in_silent_hours(cur) and not self.manual_dnd and not self.burst_dnd:
            return "silent_hours_deferred"
        return "dnd_deferred"

    def resolve_inform_target(
        self,
        *,
        target_channel: TargetChannel = "auto",
        tier: InformTier = "info",
        now: datetime | None = None,
    ) -> tuple[InformTarget, RoutingReason]:
        """Resolve ``(routing_target, routing_reason)`` for an inform."""
        cur = self._now(now)
        is_alert = tier == "alert"
        desktop_ok = self.is_desktop_available(cur)
        desktop_alert_ok = desktop_ok or (
            is_alert
            and self.desktop_bridge_connected
            and self.desktop_active
            and not self.desktop_locked
        )
        messenger_silent = self.is_messenger_silent(cur)
        messenger_alert_ok = (not messenger_silent) or (
            is_alert and self._cfg.high_risk_bypass_silent_hours
        )

        if target_channel == "desktop":
            if desktop_ok:
                return "desktop", "channel_requested"
            if is_alert and desktop_alert_ok:
                return "desktop", "alert_bypass"
            return "deferred", "dnd_deferred"

        if target_channel == "messenger":
            if not messenger_silent:
                return "messenger", "channel_requested"
            if is_alert and self._cfg.high_risk_bypass_silent_hours:
                return "messenger", "alert_bypass"
            return "deferred", self._defer_reason(cur)

        # target_channel == "auto"
        if is_alert:
            if desktop_alert_ok and messenger_alert_ok:
                return "cc_both", "alert_bypass"
            if messenger_alert_ok:
                return "messenger", "alert_bypass"
            if desktop_alert_ok:
                return "desktop", "alert_bypass"
            return "deferred", self._defer_reason(cur)

        pref = self.preferred_channel(cur)
        if desktop_ok and (pref == "desktop" or messenger_silent):
            return "desktop", "desktop_present"
        if not messenger_silent:
            return "messenger", "sticky_messenger"
        return "deferred", self._defer_reason(cur)

    def resolve_interactive_target_with_reason(
        self,
        *,
        target_channel: TargetChannel = "auto",
        high_risk: bool = False,
        now: datetime | None = None,
    ) -> tuple[InteractiveTarget, RoutingReason]:
        """Resolve ``(routing_target, routing_reason)`` for an interactive ask or approval."""
        cur = self._now(now)
        desktop_ok = self.is_desktop_available(cur)
        desktop_alert_ok = desktop_ok or (
            high_risk
            and self.desktop_bridge_connected
            and self.desktop_active
            and not self.desktop_locked
        )
        messenger_silent = self.is_messenger_silent(cur)
        messenger_alert_ok = (not messenger_silent) or (
            high_risk and self._cfg.high_risk_bypass_silent_hours
        )

        if target_channel == "desktop":
            if desktop_ok:
                return "desktop", "channel_requested"
            if high_risk and desktop_alert_ok:
                return "desktop", "alert_bypass"
            return "parked", "dnd_deferred"

        if target_channel == "messenger":
            if not messenger_silent:
                return "messenger", "channel_requested"
            if high_risk and self._cfg.high_risk_bypass_silent_hours:
                return "messenger", "alert_bypass"
            return "parked", self._defer_reason(cur)

        # target_channel == "auto"
        if high_risk:
            if desktop_alert_ok and messenger_alert_ok:
                return "cc_both", "alert_bypass"
            if messenger_alert_ok:
                return "messenger", "alert_bypass"
            if desktop_alert_ok:
                return "desktop", "alert_bypass"
            return "parked", self._defer_reason(cur)

        pref = self.preferred_channel(cur)
        if desktop_ok and (pref == "desktop" or messenger_silent):
            return "desktop", "desktop_present"
        if not messenger_silent:
            return "messenger", "sticky_messenger"
        return "parked", self._defer_reason(cur)

    def resolve_interactive_target(
        self,
        *,
        target_channel: TargetChannel = "auto",
        high_risk: bool = False,
        now: datetime | None = None,
    ) -> InteractiveTarget:
        target, _reason = self.resolve_interactive_target_with_reason(
            target_channel=target_channel,
            high_risk=high_risk,
            now=now,
        )
        return target

    def snapshot(self, now: datetime | None = None) -> dict[str, Any]:
        cur = self._now(now)
        self._clear_expired_dnd(cur)
        inform_target, inform_reason = self.resolve_inform_target(now=cur)
        interactive_target, interactive_reason = self.resolve_interactive_target_with_reason(
            now=cur
        )
        return {
            "preferred_channel": self.preferred_channel(cur),
            "last_interaction_channel": self.last_interaction_channel,
            "last_interaction_at": iso_utc(self.last_interaction_at),
            "desktop_bridge_connected": self.desktop_bridge_connected,
            "desktop_active": self.desktop_active,
            "desktop_available": self.is_desktop_available(cur),
            "desktop_idle_ms": self.desktop_idle_ms,
            "desktop_locked": self.desktop_locked,
            "desktop_dnd": self.desktop_dnd,
            "last_desktop_active_at": iso_utc(self.last_desktop_active_at),
            "last_messenger_input_at": iso_utc(self.last_messenger_input_at),
            "manual_dnd": self.manual_dnd,
            "manual_dnd_until": iso_utc(self.manual_dnd_until),
            "burst_dnd": self.burst_dnd,
            "burst_dnd_until": iso_utc(self.burst_dnd_until),
            "in_silent_hours": self.is_in_silent_hours(cur),
            "messenger_silent": self.is_messenger_silent(cur),
            "messenger_silent_hours": self._cfg.messenger_silent_hours.model_dump(),
            "messenger_burst_dnd": {
                **self._cfg.messenger_burst_dnd.model_dump(),
                "active": self._cfg.messenger_burst_dnd.active,
            },
            "messenger_sticky_ttl_seconds": self._cfg.messenger_sticky_ttl_seconds,
            "high_risk_bypass_silent_hours": self._cfg.high_risk_bypass_silent_hours,
            "status_pad_enabled": self._cfg.status_pad_enabled,
            "inform_target": inform_target,
            "inform_reason": inform_reason,
            "interactive_target": interactive_target,
            "interactive_reason": interactive_reason,
        }

    def routing_signature(self, now: datetime | None = None) -> dict[str, Any]:
        """Routing-relevant subset of `snapshot()`; stable across unchanged desktop reports."""
        snap = self.snapshot(now)
        return {key: snap[key] for key in ROUTING_SIGNATURE_KEYS}
