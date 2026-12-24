"""Principal presence state: desktop & mobile availability, sticky messenger, silent hours, DND & urgency routing."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from zoneinfo import ZoneInfo

from mypai.gateway.config import AttentionPolicyConfig, PresenceConfig, RoutingMode
from mypai.gateway.schemas import (
    AttentionUrgency,
    CallHoldWriter,
    CallState,
    InformTier,
    MobilePresenceUpdateRequest,
    RoutingReason,
    TargetChannel,
    resolve_approval_urgency,
    resolve_inform_urgency,
)
from mypai.rpc.process import iso_utc

log = logging.getLogger(__name__)

InformTarget = Literal["desktop", "messenger", "cc_both", "attention_queue"]
InteractiveTarget = Literal["desktop", "messenger", "cc_both", "attention_queue"]
InteractionChannel = Literal["desktop", "messenger"]

# Snapshot fields that change only when a routing decision input or mobile telemetry flips.
ROUTING_SIGNATURE_KEYS: tuple[str, ...] = (
    "routing_mode",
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
    "lan_reachable",
    "battery_level",
    "battery_charging",
    "phone_call_active",
    "call_state",
    "in_meeting",
    "device_name",
    "inform_target",
    "interactive_target",
)

STATE_KEY_LAST_INTERACTION = "last_interaction_channel"
STATE_KEY_MANUAL_DND = "manual_dnd"
STATE_KEY_ROUTING_MODE = "routing_mode"
_VALID_ROUTING_MODES: frozenset[str] = frozenset({"auto", "desktop", "mobile", "dnd"})


def _parse_minutes(hhmm: str) -> int:
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def _normalize_interaction_channel(channel: str) -> InteractionChannel:
    clean = channel.strip().lower()
    if clean in ("messenger", "signal"):
        return "messenger"
    return "desktop"


class PrincipalPresenceState:
    """Tracks desktop & mobile availability, sticky interaction channel, silent hours, DND, and urgency routing."""

    def __init__(
        self,
        config: PresenceConfig,
        *,
        db: Any = None,
        attention: AttentionPolicyConfig | None = None,
        call_hold_writer: CallHoldWriter | None = None,
        in_meeting_quiet_presence: bool = True,
        now: datetime | None = None,
    ) -> None:
        self._cfg = config
        self._db = db
        self._attention = attention or AttentionPolicyConfig()
        self._call_hold_writer: CallHoldWriter | None = call_hold_writer
        self._in_meeting_quiet_presence: bool = bool(in_meeting_quiet_presence)

        self.last_messenger_input_at: datetime | None = None
        self.last_desktop_active_at: datetime | None = None
        self.last_interaction_channel: InteractionChannel = "desktop"
        self.last_interaction_at: datetime | None = None
        self.desktop_bridge_connected: bool = False
        self.desktop_active: bool = False
        self.desktop_idle_ms: int = 0
        self.desktop_locked: bool = False
        self.desktop_dnd: bool = False
        self.routing_mode: RoutingMode = config.routing_mode
        self.manual_dnd: bool = self.routing_mode == "dnd"
        self.manual_dnd_until: datetime | None = None
        self.burst_dnd: bool = False
        self.burst_dnd_until: datetime | None = None
        self._messenger_outbound_ts: deque[datetime] = deque()

        # GSConnect mobile presence & telephony state
        self.mobile_available: bool = False
        self.mobile_connected_count: int = 0
        self.lan_reachable: bool = False
        self.mobile_device_id: str | None = None
        self.device_name: str | None = None
        self.battery_level: int | None = None
        self.battery_charging: bool | None = None
        self.phone_call_active: bool = False
        self.call_state: CallState = "idle"
        self.call_id: str | None = None
        self.mobile_updated_at: datetime | None = None

        # PIM calendar meeting state (soft quiet presence only; never triggers Pulse call-hold)
        self.in_meeting: bool = False

        self._desktop_was_available: bool = False
        self._was_in_silent_hours: bool = self.is_in_silent_hours(now)
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def set_db(self, db: Any) -> None:
        self._db = db

    def set_attention_policy(self, attention: AttentionPolicyConfig) -> None:
        self._attention = attention

    def set_call_hold_writer(self, writer: CallHoldWriter | None) -> None:
        self._call_hold_writer = writer

    def set_in_meeting_quiet_presence(self, enabled: bool) -> None:
        self._in_meeting_quiet_presence = bool(enabled)

    def update_meeting_state(
        self,
        in_meeting: bool,
        *,
        quiet_presence: bool | None = None,
    ) -> bool:
        """Update PIM calendar meeting state (soft quiet mode; NEVER writes Pulse call-hold).

        Returns True when ``in_meeting`` changed state.
        """
        if quiet_presence is not None:
            self._in_meeting_quiet_presence = bool(quiet_presence)
        next_val = bool(in_meeting)
        changed = next_val != self.in_meeting
        self.in_meeting = next_val
        return changed

    def _spawn_bg(self, coro: Awaitable[Any], *, name: str) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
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
        """Restore durable last_interaction_channel, routing_mode, and manual_dnd from principal_gateway_state."""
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

            now = self._now(None)
            restored_routing_mode = False
            saved_mode = await self._db.get_state(STATE_KEY_ROUTING_MODE)
            if isinstance(saved_mode, str) and saved_mode in _VALID_ROUTING_MODES:
                saved_mode = {"mode": saved_mode, "until": None}
            if isinstance(saved_mode, dict) and saved_mode.get("mode") in _VALID_ROUTING_MODES:
                restored_routing_mode = True
                raw_mode = saved_mode["mode"]
                mode_val: RoutingMode = (
                    "desktop"
                    if raw_mode == "desktop"
                    else "mobile"
                    if raw_mode == "mobile"
                    else "dnd"
                    if raw_mode == "dnd"
                    else "auto"
                )
                until_dt: datetime | None = None
                until_raw = saved_mode.get("until")
                if isinstance(until_raw, str) and until_raw.strip():
                    try:
                        until_dt = datetime.fromisoformat(until_raw)
                        if until_dt.tzinfo is None:
                            until_dt = until_dt.replace(tzinfo=timezone.utc)
                    except ValueError:
                        until_dt = None
                if mode_val == "dnd":
                    if until_dt is None or until_dt > now:
                        self.routing_mode = "dnd"
                        self.manual_dnd = True
                        self.manual_dnd_until = until_dt
                    else:
                        self.routing_mode = "auto"
                        self.manual_dnd = False
                        self.manual_dnd_until = None
                else:
                    self.routing_mode = mode_val
                    self.manual_dnd = False
                    self.manual_dnd_until = None

            if not restored_routing_mode:
                saved_dnd = await self._db.get_state(STATE_KEY_MANUAL_DND)
                if isinstance(saved_dnd, dict) and isinstance(saved_dnd.get("enabled"), bool):
                    until_dt = None
                    until_raw = saved_dnd.get("until")
                    if isinstance(until_raw, str) and until_raw.strip():
                        try:
                            until_dt = datetime.fromisoformat(until_raw)
                            if until_dt.tzinfo is None:
                                until_dt = until_dt.replace(tzinfo=timezone.utc)
                        except ValueError:
                            until_dt = None
                    if saved_dnd["enabled"] and (until_dt is None or until_dt > now):
                        self.routing_mode = "dnd"
                        self.manual_dnd = True
                        self.manual_dnd_until = until_dt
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

    async def stop(self) -> None:
        tasks: list[asyncio.Task[Any]] = [t for t in list(self._bg_tasks) if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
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
            if self.routing_mode == "dnd":
                self.routing_mode = "auto"
                self._persist_state(STATE_KEY_ROUTING_MODE, {"mode": "auto", "until": None})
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
        """Resolve effective channel preference respecting 4-mode routing (auto|desktop|mobile|dnd).

        In ``auto`` mode, passive desktop mouse/idle never overrides ``sticky_messenger``; return to
        ``desktop`` happens on real desktop/UI/terminal interaction or after
        ``messenger_sticky_ttl_seconds`` of messenger silence while desktop is active.
        """
        cur = self._now(now)
        self._clear_expired_dnd(cur)
        if self.routing_mode == "desktop":
            return "desktop"
        if self.routing_mode == "mobile":
            return "messenger"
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
            log.warning(
                "Messenger burst DND engaged for %.1fm (> %d outbound msgs in %.1fm; until %s)",
                cfg.dnd_minutes,
                cfg.max_messages,
                cfg.window_minutes,
                iso_utc(self.burst_dnd_until),
            )
            return True
        return False

    def check_timers(self, now: datetime | None = None) -> list[str]:
        """Clear expired DND timers or track silent-hours transitions (zero auto-flush)."""
        cur = self._now(now)
        manual_expired, burst_expired = self._clear_expired_dnd(cur)
        in_silent = self.is_in_silent_hours(cur)
        silent_lifted = self._was_in_silent_hours and not in_silent
        self._was_in_silent_hours = in_silent

        cleared: list[str] = []
        if manual_expired:
            cleared.append("manual_dnd_expired")
        if burst_expired:
            cleared.append("burst_dnd_expired")
        if silent_lifted:
            cleared.append("silent_hours_ended")
        return cleared

    def set_routing_mode(
        self,
        mode: RoutingMode,
        *,
        duration_seconds: float | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Set explicit 4-mode routing override (``auto | desktop | mobile | dnd``)."""
        if mode not in _VALID_ROUTING_MODES:
            raise ValueError(f"Invalid routing mode: {mode!r}")
        cur = self._now(now)
        self.routing_mode = mode
        if mode == "dnd":
            self.manual_dnd = True
            if duration_seconds is not None and duration_seconds > 0:
                self.manual_dnd_until = cur + timedelta(seconds=duration_seconds)
            else:
                self.manual_dnd_until = None
        else:
            self.manual_dnd = False
            self.manual_dnd_until = None
            # Switching out of DND clears burst auto-DND too so the principal always has full override
            self.burst_dnd = False
            self.burst_dnd_until = None
            self._messenger_outbound_ts.clear()

        until_iso = iso_utc(self.manual_dnd_until)
        self._persist_state(
            STATE_KEY_ROUTING_MODE,
            {"mode": self.routing_mode, "until": until_iso},
        )
        self._persist_state(
            STATE_KEY_MANUAL_DND,
            {"enabled": self.manual_dnd, "until": until_iso},
        )
        return self.snapshot(cur)

    def set_manual_dnd(
        self,
        enabled: bool,
        *,
        duration_seconds: float | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Delegate DND toggle cleanly to ``routing_mode = 'dnd' | 'auto'``."""
        return self.set_routing_mode(
            "dnd" if enabled else "auto",
            duration_seconds=duration_seconds if enabled else None,
            now=now,
        )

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

        self.desktop_bridge_connected = bool(connected)
        self.desktop_active = bool(active)
        self.desktop_idle_ms = max(0, int(idle_ms))
        self.desktop_locked = bool(locked)
        self.desktop_dnd = bool(dnd)

        now_available = self.is_desktop_available(cur)
        if now_available:
            self.last_desktop_active_at = cur

        self._desktop_was_available = now_available
        return (not was_available) and now_available

    def update_mobile_state(
        self,
        payload: MobilePresenceUpdateRequest,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Update GSConnect mobile presence and synchronize Pulse v10 call-hold flag.

        Returns True when ``phone_call_active`` changed state.
        """
        cur = self._now(now)
        prev_call_active = self.phone_call_active
        prev_call_id = self.call_id

        self.mobile_available = bool(payload.available)
        self.mobile_connected_count = max(0, int(payload.connected_count))
        self.lan_reachable = bool(payload.lan_reachable)
        self.mobile_device_id = payload.device_id
        self.device_name = payload.device_name
        self.battery_level = payload.battery_level
        self.battery_charging = payload.battery_charging
        self.phone_call_active = bool(payload.phone_call_active)
        self.call_state = payload.call_state
        self.call_id = payload.call_id if self.phone_call_active else None
        self.mobile_updated_at = cur

        call_changed = self.phone_call_active != prev_call_active
        should_sync_writer = call_changed or (
            self.phone_call_active and self.call_id != prev_call_id
        )
        if should_sync_writer and self._call_hold_writer is not None:
            try:
                self._call_hold_writer.set_call_active(
                    self.phone_call_active,
                    call_id=self.call_id,
                )
            except Exception:
                log.warning("Failed to update Pulse call-hold flag", exc_info=True)
        return call_changed

    def _defer_reason(self, cur: datetime) -> RoutingReason:
        if self.is_in_silent_hours(cur) and not self.manual_dnd and not self.burst_dnd:
            return "silent_hours_deferred"
        return "dnd_deferred"

    def _resolve_attention_target(
        self,
        *,
        target_channel: TargetChannel,
        urgency: AttentionUrgency,
        attention: AttentionPolicyConfig | None = None,
        now: datetime | None = None,
    ) -> tuple[InteractiveTarget, RoutingReason]:
        """Apply the Urgency x Channel Policy Matrix against current desktop/mobile/silent state."""
        cur = self._now(now)
        policy = attention or self._attention
        rule = policy.rule_for(urgency)

        # Low urgency (or rules with both interruptions disabled): quiet Attention Queue only
        if not rule.interrupt_desktop and not rule.interrupt_messenger:
            return "attention_queue", "low_urgency_quiet"

        desktop_raw_ok = self.is_desktop_available(cur)
        desktop_unlocked = (
            self.desktop_bridge_connected and self.desktop_active and not self.desktop_locked
        )
        call_suppresses_normal = (
            self.phone_call_active and self._cfg.call_hold_suppress_desktop_normal
        )
        meeting_suppresses_normal = self.in_meeting and self._in_meeting_quiet_presence
        messenger_silent = self.is_messenger_silent(cur)
        bypass_silent = rule.bypass_dnd_and_silent and self._cfg.high_risk_bypass_silent_hours

        desktop_normal_ok = (
            rule.interrupt_desktop
            and desktop_raw_ok
            and not call_suppresses_normal
            and not meeting_suppresses_normal
        )
        desktop_urgent_ok = rule.interrupt_desktop and (
            desktop_raw_ok or (rule.bypass_dnd_and_silent and desktop_unlocked)
        )
        messenger_normal_ok = rule.interrupt_messenger and not messenger_silent
        messenger_urgent_ok = rule.interrupt_messenger and ((not messenger_silent) or bypass_silent)

        is_urgent_rule = rule.cc_both or rule.bypass_dnd_and_silent

        if target_channel == "desktop":
            if not rule.interrupt_desktop:
                return "attention_queue", "low_urgency_quiet"
            if is_urgent_rule:
                if desktop_urgent_ok:
                    return "desktop", "channel_requested" if desktop_raw_ok else "alert_bypass"
                return "attention_queue", "dnd_deferred"
            if desktop_normal_ok:
                return "desktop", "channel_requested"
            if desktop_raw_ok and call_suppresses_normal:
                return "attention_queue", "call_hold_deferred"
            if desktop_raw_ok and meeting_suppresses_normal:
                return "attention_queue", "in_meeting_deferred"
            return "attention_queue", "dnd_deferred"

        if target_channel == "messenger":
            if not rule.interrupt_messenger:
                return "attention_queue", "low_urgency_quiet"
            if is_urgent_rule:
                if messenger_urgent_ok:
                    return (
                        "messenger",
                        "channel_requested" if not messenger_silent else "alert_bypass",
                    )
                return "attention_queue", self._defer_reason(cur)
            if messenger_normal_ok:
                return "messenger", "channel_requested"
            return "attention_queue", self._defer_reason(cur)

        # target_channel == "auto"
        if self.routing_mode == "desktop":
            if is_urgent_rule:
                if desktop_urgent_ok:
                    return "desktop", "channel_requested" if desktop_raw_ok else "alert_bypass"
                if messenger_urgent_ok:
                    return "messenger", "alert_bypass"
                return "attention_queue", self._defer_reason(cur)
            if not rule.interrupt_desktop:
                return "attention_queue", "low_urgency_quiet"
            desktop_forced_ok = (
                self.desktop_bridge_connected and not self.desktop_dnd and not self.manual_dnd
            )
            if desktop_forced_ok:
                if call_suppresses_normal:
                    return "attention_queue", "call_hold_deferred"
                if meeting_suppresses_normal:
                    return "attention_queue", "in_meeting_deferred"
                return "desktop", "channel_requested"
            return "attention_queue", "dnd_deferred"

        if self.routing_mode == "mobile":
            if is_urgent_rule:
                if rule.cc_both and desktop_urgent_ok and messenger_urgent_ok:
                    return "cc_both", "alert_bypass"
                if messenger_urgent_ok:
                    return (
                        "messenger",
                        "channel_requested" if not messenger_silent else "alert_bypass",
                    )
                if desktop_urgent_ok:
                    return "desktop", "alert_bypass"
                return "attention_queue", self._defer_reason(cur)
            if not rule.interrupt_messenger:
                return "attention_queue", "low_urgency_quiet"
            if messenger_normal_ok:
                return "messenger", "channel_requested"
            return "attention_queue", self._defer_reason(cur)

        if is_urgent_rule:
            if rule.cc_both and desktop_urgent_ok and messenger_urgent_ok:
                return "cc_both", "alert_bypass"
            if messenger_urgent_ok and not desktop_urgent_ok:
                return "messenger", "alert_bypass"
            if desktop_urgent_ok and not messenger_urgent_ok:
                return "desktop", "alert_bypass"
            if desktop_urgent_ok and messenger_urgent_ok:
                pref = self.preferred_channel(cur)
                if pref == "desktop":
                    return "desktop", "desktop_present"
                return "messenger", "sticky_messenger"
            return "attention_queue", self._defer_reason(cur)

        # Normal urgency: single active channel (no cc_both, no later presence auto-flush)
        pref = self.preferred_channel(cur)
        if desktop_normal_ok and (pref == "desktop" or not messenger_normal_ok):
            return "desktop", "desktop_present"
        if messenger_normal_ok:
            return "messenger", "sticky_messenger"
        if desktop_raw_ok and call_suppresses_normal:
            return "attention_queue", "call_hold_deferred"
        if desktop_raw_ok and meeting_suppresses_normal:
            return "attention_queue", "in_meeting_deferred"
        return "attention_queue", self._defer_reason(cur)

    def resolve_inform_target(
        self,
        *,
        target_channel: TargetChannel = "auto",
        tier: InformTier = "info",
        urgency: AttentionUrgency | None = None,
        attention: AttentionPolicyConfig | None = None,
        now: datetime | None = None,
    ) -> tuple[InformTarget, RoutingReason]:
        """Resolve ``(routing_target, routing_reason)`` for an inform via the Urgency x Channel matrix."""
        eff_urgency = resolve_inform_urgency(tier, urgency)
        return self._resolve_attention_target(
            target_channel=target_channel,
            urgency=eff_urgency,
            attention=attention,
            now=now,
        )

    def resolve_interactive_target_with_reason(
        self,
        *,
        target_channel: TargetChannel = "auto",
        high_risk: bool = False,
        urgency: AttentionUrgency | None = None,
        attention: AttentionPolicyConfig | None = None,
        now: datetime | None = None,
    ) -> tuple[InteractiveTarget, RoutingReason]:
        """Resolve ``(routing_target, routing_reason)`` for an interactive ask or approval."""
        eff_urgency = resolve_approval_urgency("high" if high_risk else "normal", urgency)
        return self._resolve_attention_target(
            target_channel=target_channel,
            urgency=eff_urgency,
            attention=attention,
            now=now,
        )

    def resolve_interactive_target(
        self,
        *,
        target_channel: TargetChannel = "auto",
        high_risk: bool = False,
        urgency: AttentionUrgency | None = None,
        attention: AttentionPolicyConfig | None = None,
        now: datetime | None = None,
    ) -> InteractiveTarget:
        target, _reason = self.resolve_interactive_target_with_reason(
            target_channel=target_channel,
            high_risk=high_risk,
            urgency=urgency,
            attention=attention,
            now=now,
        )
        return target

    def mobile_snapshot(self) -> dict[str, Any]:
        """Return structured GSConnect mobile presence telemetry."""
        return {
            "available": self.mobile_available,
            "connected_count": self.mobile_connected_count,
            "lan_reachable": self.lan_reachable,
            "device_id": self.mobile_device_id,
            "device_name": self.device_name,
            "battery_level": self.battery_level,
            "battery_charging": self.battery_charging,
            "phone_call_active": self.phone_call_active,
            "call_state": self.call_state,
            "call_id": self.call_id,
            "updated_at": iso_utc(self.mobile_updated_at),
        }

    def snapshot(self, now: datetime | None = None) -> dict[str, Any]:
        cur = self._now(now)
        self._clear_expired_dnd(cur)
        inform_target, inform_reason = self.resolve_inform_target(
            tier="info", urgency="normal", now=cur
        )
        interactive_target, interactive_reason = self.resolve_interactive_target_with_reason(
            urgency="normal", now=cur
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
            "routing_mode": self.routing_mode,
            "call_hold_suppress_desktop_normal": self._cfg.call_hold_suppress_desktop_normal,
            "in_meeting": self.in_meeting,
            "in_meeting_quiet_presence": self._in_meeting_quiet_presence,
            "mobile_available": self.mobile_available,
            "mobile_connected_count": self.mobile_connected_count,
            "lan_reachable": self.lan_reachable,
            "device_id": self.mobile_device_id,
            "device_name": self.device_name,
            "battery_level": self.battery_level,
            "battery_charging": self.battery_charging,
            "phone_call_active": self.phone_call_active,
            "call_state": self.call_state,
            "call_id": self.call_id,
            "mobile_updated_at": iso_utc(self.mobile_updated_at),
            "inform_target": inform_target,
            "inform_reason": inform_reason,
            "interactive_target": interactive_target,
            "interactive_reason": interactive_reason,
        }

    def routing_signature(self, now: datetime | None = None) -> dict[str, Any]:
        """Routing-relevant subset of `snapshot()`; stable across unchanged desktop/mobile reports."""
        snap = self.snapshot(now)
        return {key: snap[key] for key in ROUTING_SIGNATURE_KEYS}
