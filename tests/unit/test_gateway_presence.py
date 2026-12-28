"""Unit tests for Phase 13 PrincipalPresenceState in_meeting soft quiet presence."""

from __future__ import annotations

from datetime import datetime, timezone

from mypai.gateway.config import PresenceConfig, SilentHoursConfig
from mypai.gateway.presence import ROUTING_SIGNATURE_KEYS, PrincipalPresenceState
from mypai.gateway.schemas import MobilePresenceUpdateRequest


class _RecordingCallHoldWriter:
    def __init__(self) -> None:
        self.calls: list[tuple[bool, str | None]] = []

    def set_call_active(self, active: bool, *, call_id: str | None = None) -> bool:
        self.calls.append((active, call_id))
        return True


def test_in_meeting_in_snapshot_and_routing_signature_and_never_writes_call_hold() -> None:
    writer = _RecordingCallHoldWriter()
    pres = PrincipalPresenceState(
        PresenceConfig(),
        call_hold_writer=writer,
        in_meeting_quiet_presence=True,
    )
    assert "in_meeting" in ROUTING_SIGNATURE_KEYS
    assert pres.in_meeting is False
    assert pres.snapshot()["in_meeting"] is False

    sig_before = pres.routing_signature()
    changed = pres.update_meeting_state(True)
    assert changed is True
    assert pres.in_meeting is True
    assert pres.snapshot()["in_meeting"] is True
    assert pres.routing_signature() != sig_before
    assert pres.routing_signature()["in_meeting"] is True

    # Calling again with same value returns False
    assert pres.update_meeting_state(True) is False
    assert pres.update_meeting_state(False) is True
    assert pres.in_meeting is False

    # Hard security/UX invariant: in_meeting MUST NEVER touch Pulse's phoneCallFlagPath
    assert writer.calls == []

    # Contrast: active phone call DOES write Pulse call-hold flag
    pres.update_mobile_state(
        MobilePresenceUpdateRequest(phone_call_active=True, call_state="talking", call_id="c1")
    )
    assert writer.calls == [(True, "c1")]


def test_in_meeting_soft_quiet_presence_suppresses_normal_keeps_urgent_visual() -> None:
    cfg = PresenceConfig(
        messenger_silent_hours=SilentHoursConfig(
            enabled=True, timezone="UTC", start="23:00", end="07:00"
        ),
        high_risk_bypass_silent_hours=True,
    )
    pres = PrincipalPresenceState(cfg, in_meeting_quiet_presence=True)
    day = datetime(2026, 12, 21, 14, 0, tzinfo=timezone.utc)
    night = datetime(2026, 12, 21, 23, 30, tzinfo=timezone.utc)
    pres.update_desktop_state(
        active=True, idle_ms=0, locked=False, dnd=False, connected=True, now=day
    )

    # Before meeting: normal desktop routes to desktop
    assert pres.resolve_interactive_target_with_reason(
        target_channel="desktop", urgency="normal", now=day
    ) == ("desktop", "channel_requested")
    assert pres.resolve_inform_target(
        target_channel="auto", tier="info", urgency="normal", now=day
    ) == ("desktop", "desktop_present")

    # During meeting with quiet presence enabled:
    pres.update_meeting_state(True, quiet_presence=True)

    # 1. Explicit desktop normal -> deferred quietly to attention_queue with in_meeting_deferred
    assert pres.resolve_interactive_target_with_reason(
        target_channel="desktop", urgency="normal", now=day
    ) == ("attention_queue", "in_meeting_deferred")
    assert pres.resolve_inform_target(
        target_channel="desktop", tier="info", urgency="normal", now=day
    ) == ("attention_queue", "in_meeting_deferred")

    # 2. Auto normal during silent hours (when messenger is silent) -> attention_queue (in_meeting_deferred)
    assert pres.resolve_interactive_target_with_reason(
        target_channel="auto", urgency="normal", now=night
    ) == ("attention_queue", "in_meeting_deferred")

    # 3. Urgent alerts stay visual-only / NEVER blocked during meeting
    assert pres.resolve_interactive_target_with_reason(
        target_channel="desktop", urgency="urgent", now=day
    ) == ("desktop", "channel_requested")
    assert pres.resolve_interactive_target_with_reason(
        target_channel="auto", urgency="urgent", now=day
    ) == ("cc_both", "alert_bypass")
    assert pres.resolve_inform_target(
        target_channel="desktop", tier="alert", urgency="urgent", now=day
    ) == ("desktop", "channel_requested")

    # 4. Disabling in_meeting_quiet_presence restores normal desktop delivery
    pres.set_in_meeting_quiet_presence(False)
    assert pres.resolve_interactive_target_with_reason(
        target_channel="desktop", urgency="normal", now=day
    ) == ("desktop", "channel_requested")

    # 5. Enriched Phase 21 PresenceSnapshot fields coexist cleanly on snapshot()
    snap = pres.snapshot(day)
    assert "last_interaction_surface" in snap
    assert snap["messenger_silent_hours"]["active"] is False
    assert snap["messenger_silent_hours"]["next_change_at"] == "2026-12-21T23:00:00Z"
    assert snap["desktop_music"]["status"] == "stopped"
    assert snap["mic_recording"] == {"active": False, "mode": "idle"}
