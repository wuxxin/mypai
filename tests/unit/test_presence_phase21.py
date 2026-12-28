"""Unit tests for Phase 21 extended PresenceSnapshot, surface canonicalization, silent hours, music & mic."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

import pytest

from mypai.gateway.config import PresenceConfig, SilentHoursConfig
from mypai.gateway.presence import (
    DesktopMusicState,
    MicRecordingState,
    PresenceSnapshot,
    PrincipalPresenceState,
    normalize_surface_channel,
)


def test_surface_channel_canonicalization_and_record_interaction() -> None:
    assert normalize_surface_channel("webui") == "webui"
    assert normalize_surface_channel("ui") == "webui"
    assert normalize_surface_channel("terminal") == "webui"
    assert normalize_surface_channel("desktop") == "webui"
    assert normalize_surface_channel("gnome-webview") == "gnome-webview"
    assert normalize_surface_channel("dropdown") == "gnome-webview"
    assert normalize_surface_channel("signal") == "signal"
    assert normalize_surface_channel("messenger") == "signal"

    t0 = datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 12, 28, 10, 5, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 28, 10, 10, tzinfo=timezone.utc)

    pres = PrincipalPresenceState(PresenceConfig(), now=t0)
    snap0 = pres.snapshot(t0)
    assert snap0["last_interaction_at"] is None
    assert snap0["last_interaction_surface"] is None

    assert pres.record_interaction("ui", now=t0) == "webui"
    assert pres.last_interaction_surface == "webui"
    assert pres.last_interaction_channel == "desktop"
    assert pres.snapshot(t0)["last_interaction_at"] == "2026-12-28T10:00:00Z"
    assert pres.snapshot(t0)["last_interaction_surface"] == "webui"

    assert pres.record_interaction("gnome-webview", now=t1) == "gnome-webview"
    assert pres.last_interaction_surface == "gnome-webview"
    assert pres.last_interaction_channel == "desktop"

    assert pres.record_interaction("messenger", now=t2) == "signal"
    assert pres.last_interaction_surface == "signal"
    assert pres.last_interaction_channel == "messenger"
    assert pres.snapshot(t2)["last_interaction_surface"] == "signal"
    assert pres.snapshot(t2)["last_interaction_at"] == "2026-12-28T10:10:00Z"


@pytest.mark.asyncio
async def test_last_interaction_surface_persists_and_migrates_legacy_state() -> None:
    saved: dict[str, Any] = {}

    class _MemDb:
        async def get_state(self, key: str, default: Any = None) -> Any:
            return saved.get(key, default)

        async def set_state(self, key: str, value: Any) -> None:
            saved[key] = value

    t0 = datetime(2026, 12, 28, 11, 30, tzinfo=timezone.utc)
    pres = PrincipalPresenceState(PresenceConfig(), db=_MemDb(), now=t0)
    pres.record_interaction("gnome-webview", now=t0)
    await asyncio.sleep(0.02)
    assert saved["last_interaction_channel"]["surface"] == "gnome-webview"
    assert saved["last_interaction_channel"]["channel"] == "desktop"

    reloaded = PrincipalPresenceState(PresenceConfig(), db=_MemDb(), now=t0)
    await reloaded.load_persisted_state()
    assert reloaded.last_interaction_surface == "gnome-webview"
    assert reloaded.last_interaction_channel == "desktop"
    assert reloaded.snapshot(t0)["last_interaction_at"] == "2026-12-28T11:30:00Z"

    # Legacy DB state without 'surface' key migrates cleanly
    saved["last_interaction_channel"] = {"channel": "messenger", "at": "2026-12-28T09:00:00Z"}
    legacy_reloaded = PrincipalPresenceState(PresenceConfig(), db=_MemDb(), now=t0)
    await legacy_reloaded.load_persisted_state()
    assert legacy_reloaded.last_interaction_channel == "messenger"
    assert legacy_reloaded.last_interaction_surface == "signal"
    await pres.stop()


def test_silent_hours_status_active_and_next_change_at() -> None:
    # Disabled -> active=False, next_change_at=None
    pres_off = PrincipalPresenceState(
        PresenceConfig(
            messenger_silent_hours=SilentHoursConfig(
                enabled=False, start="23:00", end="07:30", timezone="Europe/Berlin"
            )
        )
    )
    sh_off = pres_off.snapshot(datetime(2026, 12, 28, 23, 30, tzinfo=timezone.utc))[
        "messenger_silent_hours"
    ]
    assert sh_off == {
        "enabled": False,
        "start": "23:00",
        "end": "07:30",
        "timezone": "Europe/Berlin",
        "active": False,
        "next_change_at": None,
    }

    # Overnight wrap in Europe/Berlin (UTC+1 in December): 23:00 -> 07:30 local = 22:00Z -> 06:30Z
    pres_berlin = PrincipalPresenceState(
        PresenceConfig(
            messenger_silent_hours=SilentHoursConfig(
                enabled=True, start="23:00", end="07:30", timezone="Europe/Berlin"
            )
        )
    )
    # 21:00Z = 22:00 Berlin -> inactive; next change at 23:00 Berlin = 22:00Z same day
    sh_before = pres_berlin.snapshot(datetime(2026, 12, 28, 21, 0, tzinfo=timezone.utc))[
        "messenger_silent_hours"
    ]
    assert sh_before["active"] is False
    assert sh_before["next_change_at"] == "2026-12-28T22:00:00Z"

    # 22:30Z = 23:30 Berlin -> active; next change at 07:30 Berlin next day = 06:30Z next day
    sh_during = pres_berlin.snapshot(datetime(2026, 12, 28, 22, 30, tzinfo=timezone.utc))[
        "messenger_silent_hours"
    ]
    assert sh_during["active"] is True
    assert sh_during["next_change_at"] == "2026-12-29T06:30:00Z"

    # 02:00Z = 03:00 Berlin -> active; next change at 07:30 Berlin same day = 06:30Z same day
    sh_early = pres_berlin.snapshot(datetime(2026, 12, 29, 2, 0, tzinfo=timezone.utc))[
        "messenger_silent_hours"
    ]
    assert sh_early["active"] is True
    assert sh_early["next_change_at"] == "2026-12-29T06:30:00Z"

    # Same-day window in UTC (12:00 -> 14:00)
    pres_day = PrincipalPresenceState(
        PresenceConfig(
            messenger_silent_hours=SilentHoursConfig(
                enabled=True, start="12:00", end="14:00", timezone="UTC"
            )
        )
    )
    assert (
        pres_day.snapshot(datetime(2026, 12, 28, 13, 0, tzinfo=timezone.utc))[
            "messenger_silent_hours"
        ]["next_change_at"]
        == "2026-12-28T14:00:00Z"
    )
    assert (
        pres_day.snapshot(datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc))[
            "messenger_silent_hours"
        ]["next_change_at"]
        == "2026-12-29T12:00:00Z"
    )


def test_desktop_music_mic_recording_and_typed_presence_snapshot() -> None:
    t0 = datetime(2026, 12, 28, 14, 0, tzinfo=timezone.utc)
    pres = PrincipalPresenceState(PresenceConfig(), now=t0)

    # Defaults
    snap = pres.typed_snapshot(t0)
    assert isinstance(snap, PresenceSnapshot)
    assert snap.desktop_music == DesktopMusicState(status="stopped", player="", title="", artist="")
    assert snap.mic_recording == MicRecordingState(active=False, mode="idle")

    # Update via update_desktop_state bridge payload
    pres.update_desktop_state(
        active=True,
        idle_ms=0,
        locked=False,
        dnd=False,
        connected=True,
        desktop_music={
            "status": "playing",
            "player": "spotify",
            "title": "Midnight City",
            "artist": "M83",
        },
        mic_recording={"active": True, "mode": "voice_note"},
        now=t0,
    )
    raw = pres.snapshot(t0)
    validated = PresenceSnapshot.model_validate(raw)
    assert validated.desktop_music.status == "playing"
    assert validated.desktop_music.player == "spotify"
    assert validated.desktop_music.title == "Midnight City"
    assert validated.desktop_music.artist == "M83"
    assert validated.mic_recording.active is True
    assert validated.mic_recording.mode == "voice_note"

    # All 5 mic modes + inactive normalization
    for mode in ("dictation", "voice_note", "live_voice", "passive_coach"):
        assert pres.update_mic_recording({"active": True, "mode": mode}) in (True, False)
        assert pres.mic_recording.active is True
        assert pres.mic_recording.mode == mode

    assert pres.update_mic_recording({"active": False, "mode": "dictation"}) is True
    assert pres.mic_recording.active is False
    assert pres.mic_recording.mode == "idle"
