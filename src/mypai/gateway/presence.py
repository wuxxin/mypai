"""Track 2 PrincipalPresenceState: desktop/mobile recency, silent hours, DND, and debounced return."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from zoneinfo import ZoneInfo

from mypai.gateway.config import PresenceConfig
from mypai.rpc.process import iso_utc

log = logging.getLogger(__name__)

NotificationTarget = Literal["desktop", "signal", "cc_both", "deferred"]
InteractiveTarget = Literal["desktop", "signal", "cc_both", "parked"]
PresenceReturnCallback = Callable[[str], Awaitable[Any]]


def _parse_minutes(hhmm: str) -> int:
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


class PrincipalPresenceState:
    """Tracks desktop availability, mobile recency, silent hours, manual /dnd, and AFK->active return."""

    def __init__(
        self,
        config: PresenceConfig,
        *,
        on_presence_return: PresenceReturnCallback | None = None,
    ) -> None:
        self._cfg = config
        self._on_presence_return = on_presence_return

        self.last_mobile_input_at: datetime | None = None
        self.last_desktop_active_at: datetime | None = None
        self.desktop_bridge_connected: bool = False
        self.desktop_idle_ms: int = 0
        self.desktop_locked: bool = False
        self.desktop_dnd: bool = False
        self.manual_dnd: bool = False
        self.manual_dnd_until: datetime | None = None

        self._desktop_was_available: bool = False
        self._return_task: asyncio.Task[None] | None = None

    def set_return_callback(self, callback: PresenceReturnCallback | None) -> None:
        self._on_presence_return = callback

    async def stop(self) -> None:
        if self._return_task is not None and not self._return_task.done():
            self._return_task.cancel()
            try:
                await self._return_task
            except asyncio.CancelledError:
                pass
        self._return_task = None

    def _now(self, now: datetime | None) -> datetime:
        if now is None:
            return datetime.now(timezone.utc)
        return now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)

    def _clear_expired_manual_dnd(self, now: datetime) -> None:
        if self.manual_dnd and self.manual_dnd_until is not None and now >= self.manual_dnd_until:
            self.manual_dnd = False
            self.manual_dnd_until = None

    def is_in_silent_hours(self, now: datetime | None = None) -> bool:
        sh = self._cfg.mobile_silent_hours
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

    def is_mobile_silent(self, now: datetime | None = None) -> bool:
        cur = self._now(now)
        self._clear_expired_manual_dnd(cur)
        return self.manual_dnd or self.is_in_silent_hours(cur)

    def is_desktop_available(self, now: datetime | None = None) -> bool:
        cur = self._now(now)
        self._clear_expired_manual_dnd(cur)
        if not self.desktop_bridge_connected:
            return False
        if self.desktop_locked or self.desktop_dnd or self.manual_dnd:
            return False
        afk_ms = self._cfg.desktop_idle_afk_seconds * 1000
        return self.desktop_idle_ms < afk_ms

    def preferred_channel(self, now: datetime | None = None) -> Literal["desktop", "mobile"]:
        """Compare last_desktop_active_at vs last_mobile_input_at to pick active preference."""
        if self.is_desktop_available(now):
            if self.last_mobile_input_at is None:
                return "desktop"
            if (
                self.last_desktop_active_at is not None
                and self.last_desktop_active_at >= self.last_mobile_input_at
            ):
                return "desktop"
            return "mobile"
        return "mobile"

    def record_mobile_input(self, now: datetime | None = None) -> None:
        self.last_mobile_input_at = self._now(now)

    def set_manual_dnd(
        self,
        enabled: bool,
        *,
        duration_seconds: float | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        cur = self._now(now)
        self.manual_dnd = enabled
        if enabled and duration_seconds is not None and duration_seconds > 0:
            self.manual_dnd_until = cur + timedelta(seconds=duration_seconds)
        else:
            self.manual_dnd_until = None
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

        self.desktop_bridge_connected = connected
        self.desktop_idle_ms = max(0, int(idle_ms))
        self.desktop_locked = bool(locked)
        self.desktop_dnd = bool(dnd)

        now_available = (
            connected
            and active
            and not locked
            and not dnd
            and (self.desktop_idle_ms < self._cfg.desktop_idle_afk_seconds * 1000)
        )
        if now_available:
            self.last_desktop_active_at = cur

        self._desktop_was_available = now_available
        returned = (not was_available) and now_available
        if returned:
            self._schedule_presence_return("desktop_active")
        elif not now_available and self._return_task is not None and not self._return_task.done():
            self._return_task.cancel()
            self._return_task = None
        return returned

    def _schedule_presence_return(self, reason: str) -> None:
        if self._on_presence_return is None:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._return_task is not None and not self._return_task.done():
            self._return_task.cancel()
        delay = float(self._cfg.desktop_return_debounce_seconds)
        cb = self._on_presence_return

        async def _debounced() -> None:
            try:
                if delay > 0:
                    await asyncio.sleep(delay)
                if self.is_desktop_available():
                    await cb(reason)
            except asyncio.CancelledError:
                return
            except Exception:
                log.warning("Presence-return callback failed", exc_info=True)

        self._return_task = asyncio.create_task(_debounced(), name="presence-return-debounce")

    def resolve_notification_target(
        self,
        *,
        high_risk: bool = False,
        now: datetime | None = None,
    ) -> NotificationTarget:
        cur = self._now(now)
        desktop_ok = self.is_desktop_available(cur)
        mobile_silent = self.is_mobile_silent(cur)

        if high_risk:
            if desktop_ok and (not mobile_silent or self._cfg.high_risk_bypass_silent_hours):
                return "cc_both"
            if not mobile_silent or self._cfg.high_risk_bypass_silent_hours:
                return "signal"
            return "desktop" if desktop_ok else "deferred"

        if desktop_ok and (self.preferred_channel(cur) == "desktop" or mobile_silent):
            return "desktop"
        if not mobile_silent:
            return "signal"
        return "deferred"

    def resolve_interactive_target(
        self,
        *,
        high_risk: bool = False,
        now: datetime | None = None,
    ) -> InteractiveTarget:
        cur = self._now(now)
        desktop_ok = self.is_desktop_available(cur)
        mobile_silent = self.is_mobile_silent(cur)

        if high_risk:
            if desktop_ok and (not mobile_silent or self._cfg.high_risk_bypass_silent_hours):
                return "cc_both"
            if not mobile_silent or self._cfg.high_risk_bypass_silent_hours:
                return "signal"
            return "desktop" if desktop_ok else "parked"

        if desktop_ok and (self.preferred_channel(cur) == "desktop" or mobile_silent):
            return "desktop"
        if not mobile_silent:
            return "signal"
        return "parked"

    def snapshot(self, now: datetime | None = None) -> dict[str, Any]:
        cur = self._now(now)
        self._clear_expired_manual_dnd(cur)
        return {
            "preferred_channel": self.preferred_channel(cur),
            "desktop_bridge_connected": self.desktop_bridge_connected,
            "desktop_available": self.is_desktop_available(cur),
            "desktop_idle_ms": self.desktop_idle_ms,
            "desktop_locked": self.desktop_locked,
            "desktop_dnd": self.desktop_dnd,
            "last_desktop_active_at": iso_utc(self.last_desktop_active_at),
            "last_mobile_input_at": iso_utc(self.last_mobile_input_at),
            "manual_dnd": self.manual_dnd,
            "manual_dnd_until": iso_utc(self.manual_dnd_until),
            "in_silent_hours": self.is_in_silent_hours(cur),
            "mobile_silent": self.is_mobile_silent(cur),
            "silent_hours": self._cfg.mobile_silent_hours.model_dump(),
            "high_risk_bypass_silent_hours": self._cfg.high_risk_bypass_silent_hours,
            "notification_target": self.resolve_notification_target(now=cur),
            "interactive_target": self.resolve_interactive_target(now=cur),
        }
