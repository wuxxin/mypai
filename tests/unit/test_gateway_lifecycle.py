"""Unit tests for LifecycleEngine, spec §3B timeout/parked-ceiling rules, and sticky presence."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, cast

import pytest

from mypai.gateway.approvals import resolve_approval_timeout_policy
from mypai.gateway.config import GatewayConfig, PresenceConfig, SilentHoursConfig
from mypai.gateway.events import UiEventBus
from mypai.gateway.lifecycle import LifecycleEngine
from mypai.gateway.presence import PrincipalPresenceState


def test_spec_3b_approval_timeout_and_parked_ceiling_policy() -> None:
    cfg = GatewayConfig()

    # Normal approval: default on_timeout="park", max_parked_seconds=86400
    assert resolve_approval_timeout_policy(
        risk="normal", on_timeout=None, max_parked_seconds=None, is_system_op=False, config=cfg
    ) == ("park", 86400)

    # Normal approval with explicit expire -> no parked ceiling
    assert resolve_approval_timeout_policy(
        risk="normal", on_timeout="expire", max_parked_seconds=None, is_system_op=False, config=cfg
    ) == ("expire", None)

    # High-risk approval: default on_timeout="expire"
    assert resolve_approval_timeout_policy(
        risk="high", on_timeout=None, max_parked_seconds=None, is_system_op=False, config=cfg
    ) == ("expire", None)

    # High-risk approval with explicit park -> default max_parked_seconds=3600
    assert resolve_approval_timeout_policy(
        risk="high", on_timeout="park", max_parked_seconds=None, is_system_op=False, config=cfg
    ) == ("park", 3600)

    # system_ops: always expire, HARD-FORBIDS park
    assert resolve_approval_timeout_policy(
        risk="high", on_timeout=None, max_parked_seconds=None, is_system_op=True, config=cfg
    ) == ("expire", None)
    with pytest.raises(ValueError, match="forbid"):
        resolve_approval_timeout_policy(
            risk="high", on_timeout="park", max_parked_seconds=None, is_system_op=True, config=cfg
        )


@pytest.mark.asyncio
async def test_presence_sticky_channel_active_flag_and_auto_flush_callbacks() -> None:
    saved_state: dict[str, Any] = {}

    class _StateDb:
        async def get_state(self, key: str, default: Any = None) -> Any:
            return saved_state.get(key, default)

        async def set_state(self, key: str, value: Any) -> None:
            saved_state[key] = value

    flushes: list[tuple[str, str]] = []

    async def _on_flush(channel: str, reason: str) -> None:
        flushes.append((channel, reason))

    cfg = PresenceConfig(
        desktop_idle_afk_seconds=300,
        desktop_return_debounce_seconds=0.0,
        messenger_sticky_ttl_seconds=1800,
        messenger_silent_hours=SilentHoursConfig(
            enabled=True, timezone="UTC", start="23:00", end="07:00"
        ),
    )
    pres = PrincipalPresenceState(cfg, db=_StateDb(), on_auto_flush=_on_flush)
    t0 = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)

    # Bridge active=False MUST make desktop unavailable even with idle_ms=0!
    pres.update_desktop_state(
        active=False, idle_ms=0, locked=False, dnd=False, connected=True, now=t0
    )
    assert pres.is_desktop_available(t0) is False

    # Bridge active=True makes desktop available
    pres.update_desktop_state(
        active=True, idle_ms=0, locked=False, dnd=False, connected=True, now=t0
    )
    assert pres.is_desktop_available(t0) is True
    assert pres.resolve_inform_target(now=t0) == ("desktop", "desktop_present")

    # Real messenger interaction engages sticky_messenger
    pres.record_interaction("messenger", now=t0)
    await asyncio.sleep(0.01)
    assert saved_state["last_interaction_channel"]["channel"] == "messenger"
    assert pres.preferred_channel(t0) == "messenger"
    assert pres.resolve_inform_target(now=t0) == ("messenger", "sticky_messenger")

    # Passive desktop updates MUST NOT override sticky_messenger
    t_5m = t0 + timedelta(minutes=5)
    pres.update_desktop_state(
        active=True, idle_ms=100, locked=False, dnd=False, connected=True, now=t_5m
    )
    assert pres.preferred_channel(t_5m) == "messenger"
    assert pres.resolve_inform_target(now=t_5m) == ("messenger", "sticky_messenger")

    # After messenger_sticky_ttl_seconds (1800s) of silence while desktop is active -> returns to desktop
    t_31m = t0 + timedelta(minutes=31)
    assert pres.preferred_channel(t_31m) == "desktop"
    assert pres.resolve_inform_target(now=t_31m) == ("desktop", "desktop_present")

    # Nullable TTL disables timer-based return until real desktop interaction occurs
    cfg.messenger_sticky_ttl_seconds = None
    pres.record_interaction("messenger", now=t0)
    assert pres.preferred_channel(t0 + timedelta(hours=5)) == "messenger"
    pres.record_interaction("ui", now=t0 + timedelta(hours=5))
    assert pres.preferred_channel(t0 + timedelta(hours=5)) == "desktop"

    # Explicit target_channel respects DND unless tier="alert"
    pres.update_desktop_state(
        active=True, idle_ms=0, locked=False, dnd=True, connected=True, now=t0
    )
    assert pres.resolve_inform_target(target_channel="desktop", tier="info", now=t0) == (
        "deferred",
        "dnd_deferred",
    )
    assert pres.resolve_inform_target(target_channel="desktop", tier="alert", now=t0) == (
        "desktop",
        "alert_bypass",
    )

    # Lifting Desktop DND fires async auto-flush callback for "desktop"
    flushes.clear()
    pres.update_desktop_state(
        active=True, idle_ms=0, locked=False, dnd=False, connected=True, now=t0
    )
    await asyncio.sleep(0.02)
    assert ("desktop", "desktop_dnd_off") in flushes

    # Manual DND off fires async auto-flush callback
    flushes.clear()
    pres.set_manual_dnd(True, now=t0)
    pres.set_manual_dnd(False, now=t0)
    await asyncio.sleep(0.02)
    assert ("messenger", "manual_dnd_off") in flushes

    # Silent-hours lift detected via check_timers() fires auto-flush for "messenger"
    flushes.clear()
    night = datetime(2026, 12, 17, 23, 30, tzinfo=timezone.utc)
    morning = datetime(2026, 12, 18, 7, 5, tzinfo=timezone.utc)
    pres.check_timers(now=night)
    triggered = pres.check_timers(now=morning)
    await asyncio.sleep(0.02)
    assert ("messenger", "silent_hours_ended") in triggered
    assert ("messenger", "silent_hours_ended") in flushes

    # Persistence reload restores last_interaction_channel
    pres2 = PrincipalPresenceState(cfg, db=_StateDb())
    await pres2.load_persisted_state()
    assert pres2.last_interaction_channel == "desktop"
    await pres.stop()


@pytest.mark.asyncio
async def test_lifecycle_engine_unified_tick_sweeps_all_primitives_and_publishes_sse() -> None:
    cfg = GatewayConfig(lifecycle_reaper_interval_seconds=10.0)
    bus = UiEventBus()

    class _StubApprovals:
        async def reap_overdue(self) -> dict[str, list[dict[str, Any]]]:
            return {"parked": [{"id": "AP-1"}], "expired": [{"id": "AP-2"}]}

    class _StubAsks:
        async def reap_overdue(self) -> dict[str, list[dict[str, Any]]]:
            return {"answered": [], "parked": [{"id": "AK-1"}], "expired": []}

    class _StubInforms:
        async def reap_unread_timeouts(self) -> list[dict[str, Any]]:
            return [{"id": "IN-1", "on_unread_timeout": "escalate_messenger"}]

    class _StubAttachments:
        async def prune_expired(self) -> int:
            return 2

    class _StubPresence:
        def check_timers(self) -> list[tuple[str, str]]:
            return [("messenger", "silent_hours_ended")]

        def snapshot(self) -> dict[str, Any]:
            return {"messenger_silent": False}

    class _StubDb:
        pruned_events = 0
        pruned_sessions = 0

        async def prune_expired_gateway_events(self) -> int:
            self.pruned_events += 1
            return 1

        async def prune_expired_ui_sessions(self) -> int:
            self.pruned_sessions += 1
            return 1

    db = _StubDb()
    engine = LifecycleEngine(
        cfg,
        cast(Any, db),
        approvals=cast(Any, _StubApprovals()),
        asks=cast(Any, _StubAsks()),
        informs=cast(Any, _StubInforms()),
        attachments=cast(Any, _StubAttachments()),
        presence=cast(Any, _StubPresence()),
        event_bus=bus,
    )

    topics: list[str] = []
    async with bus.subscribe() as q:
        summary = await engine.tick(prune_housekeeping=True)
        while not q.empty():
            topics.append((await q.get()).topic)

    assert summary == {
        "approvals_parked": 1,
        "approvals_expired": 1,
        "asks_answered": 0,
        "asks_parked": 1,
        "asks_expired": 0,
        "informs_timed_out": 1,
        "presence_flushes": 1,
        "attachments_pruned": 2,
    }
    assert set(topics) == {"approvals", "asks", "informs", "presence"}
    assert db.pruned_events == 1
    assert db.pruned_sessions == 1
