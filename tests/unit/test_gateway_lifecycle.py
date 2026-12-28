"""Unit tests for LifecycleEngine, Phase 12 urgency resolution, and sticky presence."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, cast

import pytest

from mypai.gateway.config import GatewayConfig, PresenceConfig, SilentHoursConfig
from mypai.gateway.events import UiEventBus
from mypai.gateway.lifecycle import LifecycleEngine
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.schemas import (
    resolve_approval_urgency,
    resolve_ask_urgency,
    resolve_inform_urgency,
)


def test_phase12_urgency_resolution_defaults_and_high_risk_enforcement() -> None:
    assert resolve_inform_urgency("work_complete", None) == "low"
    assert resolve_inform_urgency("info", None) == "low"
    assert resolve_inform_urgency("alert", None) == "urgent"
    assert resolve_inform_urgency("info", "normal") == "normal"

    assert resolve_ask_urgency(None) == "normal"
    assert resolve_ask_urgency("urgent") == "urgent"

    assert resolve_approval_urgency("normal", None) == "normal"
    assert resolve_approval_urgency("normal", "low") == "low"
    assert resolve_approval_urgency("high", None) == "urgent"
    assert resolve_approval_urgency("high", "low") == "urgent"
    assert resolve_approval_urgency("high", "normal") == "urgent"


@pytest.mark.asyncio
async def test_presence_sticky_channel_active_flag_and_zero_auto_flush() -> None:
    saved_state: dict[str, Any] = {}

    class _StateDb:
        async def get_state(self, key: str, default: Any = None) -> Any:
            return saved_state.get(key, default)

        async def set_state(self, key: str, value: Any) -> None:
            saved_state[key] = value

    cfg = PresenceConfig(
        desktop_idle_afk_seconds=300,
        messenger_sticky_ttl_seconds=1800,
        messenger_silent_hours=SilentHoursConfig(
            enabled=True, timezone="UTC", start="23:00", end="07:00"
        ),
    )
    t0 = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
    pres = PrincipalPresenceState(cfg, db=_StateDb(), now=t0)

    # Bridge active=False MUST make desktop unavailable even with idle_ms=0
    pres.update_desktop_state(
        active=False, idle_ms=0, locked=False, dnd=False, connected=True, now=t0
    )
    assert pres.is_desktop_available(t0) is False

    # Bridge active=True makes desktop available
    pres.update_desktop_state(
        active=True, idle_ms=0, locked=False, dnd=False, connected=True, now=t0
    )
    assert pres.is_desktop_available(t0) is True
    assert pres.resolve_inform_target(urgency="normal", now=t0) == ("desktop", "desktop_present")
    # Default low urgency stays quiet in Attention Queue
    assert pres.resolve_inform_target(now=t0) == ("attention_queue", "low_urgency_quiet")

    # Real messenger interaction engages sticky_messenger
    pres.record_interaction("messenger", now=t0)
    await asyncio.sleep(0.01)
    assert saved_state["last_interaction_channel"]["channel"] == "messenger"
    assert pres.preferred_channel(t0) == "messenger"
    assert pres.resolve_inform_target(urgency="normal", now=t0) == (
        "messenger",
        "sticky_messenger",
    )

    # Passive desktop updates MUST NOT override sticky_messenger
    t_5m = t0 + timedelta(minutes=5)
    pres.update_desktop_state(
        active=True, idle_ms=100, locked=False, dnd=False, connected=True, now=t_5m
    )
    assert pres.preferred_channel(t_5m) == "messenger"
    assert pres.resolve_inform_target(urgency="normal", now=t_5m) == (
        "messenger",
        "sticky_messenger",
    )

    # After messenger_sticky_ttl_seconds (1800s) of silence while desktop is active -> returns to desktop
    t_31m = t0 + timedelta(minutes=31)
    assert pres.preferred_channel(t_31m) == "desktop"
    assert pres.resolve_inform_target(urgency="normal", now=t_31m) == (
        "desktop",
        "desktop_present",
    )

    # Nullable TTL disables timer-based return until real desktop interaction occurs
    cfg.messenger_sticky_ttl_seconds = None
    pres.record_interaction("messenger", now=t0)
    assert pres.preferred_channel(t0 + timedelta(hours=5)) == "messenger"
    pres.record_interaction("ui", now=t0 + timedelta(hours=5))
    assert pres.preferred_channel(t0 + timedelta(hours=5)) == "desktop"

    # Explicit target_channel respects DND unless urgent/alert
    pres.update_desktop_state(
        active=True, idle_ms=0, locked=False, dnd=True, connected=True, now=t0
    )
    assert pres.resolve_inform_target(
        target_channel="desktop", tier="info", urgency="normal", now=t0
    ) == (
        "attention_queue",
        "dnd_deferred",
    )
    assert pres.resolve_inform_target(target_channel="desktop", tier="alert", now=t0) == (
        "desktop",
        "alert_bypass",
    )

    # Manual DND timer expiry clears cleanly via check_timers() with zero auto-flush
    pres.set_manual_dnd(True, duration_seconds=60, now=t0)
    assert pres.check_timers(now=t0 + timedelta(seconds=30)) == []
    cleared = pres.check_timers(now=t0 + timedelta(seconds=120))
    assert "manual_dnd_expired" in cleared
    assert pres.manual_dnd is False

    # Persistence reload restores last_interaction_channel
    await asyncio.sleep(0.02)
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
            return {"expired": [{"id": "AP-2"}]}

    class _StubAsks:
        async def reap_overdue(self) -> dict[str, list[dict[str, Any]]]:
            return {"answered": [{"id": "AK-1"}], "expired": []}

    class _StubInforms:
        async def reap_unread_timeouts(self) -> list[dict[str, Any]]:
            return [{"id": "IN-1", "on_unread_timeout": "escalate_messenger"}]

    class _StubAttachments:
        async def prune_expired(self) -> int:
            return 2

    class _StubPresence:
        def check_timers(self) -> list[str]:
            return ["manual_dnd_expired"]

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
        "approvals_expired": 1,
        "asks_answered": 1,
        "asks_expired": 0,
        "informs_timed_out": 1,
        "presence_timers_cleared": 1,
        "attachments_pruned": 2,
    }
    assert set(topics) == {"approvals", "asks", "informs", "presence"}
    assert db.pruned_events == 1
    assert db.pruned_sessions == 1


@pytest.mark.asyncio
async def test_lifecycle_pim_quiet_presence_toggle_and_degraded_clear() -> None:
    """Verify LifecycleEngine propagates in_meeting_quiet_presence and clears on snapshot errors."""
    from types import SimpleNamespace

    from mypai.gateway.config import PimConfig

    t0 = datetime(2026, 12, 25, 11, 0, tzinfo=timezone.utc)
    cfg = GatewayConfig(pim=PimConfig(enabled=True, in_meeting_quiet_presence=False))
    presence = PrincipalPresenceState(cfg.presence, in_meeting_quiet_presence=True, now=t0)
    presence.update_desktop_state(
        active=True, idle_ms=0, locked=False, dnd=False, connected=True, now=t0
    )

    class _StubPim:
        def __init__(self, summary_obj: Any) -> None:
            self.summary_obj = summary_obj

        def summary(self, *, now: datetime | None = None) -> Any:
            return self.summary_obj

        def due_reminders(self, **_kwargs: Any) -> list[Any]:
            return []

    stub_pim = _StubPim(
        SimpleNamespace(
            configured=True, stale=False, degraded=False, error_sources=[], in_meeting=True
        )
    )
    engine = LifecycleEngine(cfg, None, presence=presence, pim=stub_pim)

    await engine.tick(now=t0)
    assert presence.in_meeting is True
    # Because in_meeting_quiet_presence=False, normal desktop notifications are NOT deferred
    assert presence.resolve_inform_target(target_channel="desktop", urgency="normal", now=t0) == (
        "desktop",
        "channel_requested",
    )

    # Snapshot error clears in_meeting cleanly
    stub_pim.summary_obj = SimpleNamespace(
        configured=True, stale=True, degraded=True, error_sources=["snapshot"], in_meeting=True
    )
    await engine.tick(now=t0 + timedelta(minutes=1))
    assert presence.in_meeting is False


@pytest.mark.asyncio
async def test_lifecycle_pim_exception_clears_meeting_and_exposes_ritual_context() -> None:
    """Unlocked #6: summary exception clears stuck in_meeting=True and exposes ritual context helper."""
    from types import SimpleNamespace

    from mypai.gateway.config import PimConfig

    t0 = datetime(2026, 12, 25, 11, 0, tzinfo=timezone.utc)
    cfg = GatewayConfig(pim=PimConfig(enabled=True, in_meeting_quiet_presence=True))
    presence = PrincipalPresenceState(cfg.presence, in_meeting_quiet_presence=True, now=t0)
    published: list[tuple[str, dict[str, Any]]] = []

    class _Bus:
        def publish(self, topic: str, data: dict[str, Any]) -> None:
            published.append((topic, data))

    class _FlakyPim:
        fail = False

        def summary(self, *, now: datetime | None = None) -> Any:
            if self.fail:
                raise RuntimeError("snapshot IO error")
            return SimpleNamespace(
                configured=True, stale=False, degraded=False, error_sources=[], in_meeting=True
            )

        def due_reminders(self, **_kwargs: Any) -> list[Any]:
            return []

        def ritual_context(self, **kwargs: Any) -> dict[str, Any]:
            return {"ritual": kwargs.get("ritual", "morning"), "configured": True}

    pim = _FlakyPim()
    engine = LifecycleEngine(cfg, None, presence=presence, event_bus=cast(Any, _Bus()), pim=pim)

    await engine.tick(now=t0)
    assert presence.in_meeting is True

    pim.fail = True
    await engine.tick(now=t0 + timedelta(minutes=1))
    assert presence.in_meeting is False
    assert published[-1][0] == "presence"
    assert published[-1][1]["in_meeting"] is False

    ritual_ctx = engine.build_ritual_pim_context(ritual="evening", now=t0)
    assert ritual_ctx == {"ritual": "evening", "configured": True}
