"""Unit tests for Phase 13 zero-LLM PIM snapshot reader, privacy split, and lifecycle reminders."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import pytest
from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.config import GatewayConfig, PimConfig
from mypai.gateway.lifecycle import STATE_KEY_PIM_REMINDED, LifecycleEngine
from mypai.gateway.overview import build_overview
from mypai.gateway.pim import PimSnapshotReader, event_fingerprint
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.schemas import PimSummaryResponse, PimUiSnapshotResponse
from tests.unit.gateway_stubs import StubChatController


def _write_snapshot(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _sample_snapshot(now: datetime) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "generated_at": (now - timedelta(minutes=10)).isoformat(),
        "configured": True,
        "calendar": {
            "configured": True,
            "days": 7,
            "today": [
                {
                    "title": "Public Holiday All Day",
                    "start-long": "2026-12-21",
                    "end-long": "2026-12-22",
                    "calendar": "holidays",
                    "location": "",
                    "all-day": True,
                    "description": "Secret holiday notes should never leak",
                },
                {
                    "title": "Architecture Sync",
                    "start-long": (now - timedelta(minutes=15)).isoformat(),
                    "end-long": (now + timedelta(minutes=30)).isoformat(),
                    "calendar": "work",
                    "location": "Room 4B",
                    "all-day": False,
                    "description": "Confidential agenda & attendee list: alice@corp.example",
                },
                {
                    "title": "Dentist Appointment",
                    "start-long": (now + timedelta(minutes=12)).isoformat(),
                    "end-long": (now + timedelta(minutes=45)).isoformat(),
                    "calendar": "personal",
                    "location": "Main Street 5",
                    "all-day": False,
                    "description": "Private medical notes: root canal details",
                },
            ],
            "upcoming": [
                {
                    "title": "Dentist Appointment",
                    "start-long": (now + timedelta(minutes=12)).isoformat(),
                    "end-long": (now + timedelta(minutes=45)).isoformat(),
                    "calendar": "personal",
                    "location": "Main Street 5",
                    "all-day": False,
                },
                {
                    "title": "Flight to Munich",
                    "start-long": (now + timedelta(days=2)).isoformat(),
                    "end-long": (now + timedelta(days=2, hours=1)).isoformat(),
                    "calendar": "travel",
                    "location": "VIE",
                    "all-day": False,
                },
            ],
        },
        "mail": {
            "configured": True,
            "unread_count": 2,
            "envelopes": [
                {
                    "id": "101",
                    "subject": "Top Secret Tax Return",
                    "from": {"name": "Accountant Bob", "email": "bob@tax.example"},
                    "date": "2026-12-21T08:15:00Z",
                    "flags": [],
                },
                {
                    "id": "102",
                    "subject": "Quarterly Invoice",
                    "from": [{"name": "Alice", "email": "alice@example.org"}],
                    "date": "2026-12-21T07:00:00Z",
                    "flags": ["Seen"],
                },
            ],
        },
        "contacts": {"configured": True, "count": 42},
        "errors": {},
    }


def test_pim_reader_mtime_cache_in_meeting_and_stale_detection(tmp_path: Path) -> None:
    snap_path = tmp_path / "PIM" / "state" / "latest.json"
    now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    reader = PimSnapshotReader(
        PimConfig(enabled=True, snapshot_path=snap_path, stale_after_minutes=90),
        tz=timezone.utc,
    )

    # Missing file -> graceful unconfigured
    unconf = reader.summary(now=now)
    assert unconf.configured is False
    assert unconf.in_meeting is False
    assert unconf.today_event_count == 0
    assert reader.load_count == 0

    # Write snapshot -> parsed once, cached across repeated reads
    _write_snapshot(snap_path, _sample_snapshot(now))
    s1 = reader.summary(now=now)
    s2 = reader.summary(now=now)
    ui = reader.ui_snapshot(now=now)
    assert reader.load_count == 1
    assert s1 == s2
    assert s1.configured is True
    assert s1.stale is False
    assert s1.in_meeting is True
    assert s1.today_event_count == 3
    assert s1.upcoming_event_count == 2
    assert s1.unread_count == 2
    assert s1.contacts_count == 42
    assert s1.next_event_in_minutes == 12

    assert ui.configured is True
    assert ui.active_event is not None
    assert ui.active_event["title"] == "Architecture Sync"
    assert ui.next_event is not None
    assert ui.next_event["title"] == "Dentist Appointment"
    assert ui.mail["envelopes"][0]["subject"] == "Top Secret Tax Return"
    assert ui.mail["envelopes"][0]["from"] == "Accountant Bob"

    # Stale detection after > stale_after_minutes
    s_stale = reader.summary(now=now + timedelta(minutes=120))
    assert s_stale.stale is True

    # Modifying file invalidates mtime cache
    all_day_only = _sample_snapshot(now)
    all_day_only["calendar"]["today"] = [all_day_only["calendar"]["today"][0]]
    _write_snapshot(snap_path, all_day_only)
    # Bump mtime explicitly in case filesystem tick is coarse
    st = snap_path.stat()
    os.utime(snap_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    s_after = reader.summary(now=now)
    assert reader.load_count == 2
    # All-day event MUST NOT set in_meeting=True
    assert s_after.in_meeting is False

    # Deleting file clears cache cleanly
    snap_path.unlink()
    assert reader.summary(now=now).configured is False


@pytest.mark.asyncio
async def test_pim_privacy_split_routes_and_overview(tmp_path: Path) -> None:
    snap_path = tmp_path / "latest.json"
    now = datetime.now(timezone.utc)
    _write_snapshot(snap_path, _sample_snapshot(now))

    pim = PimSnapshotReader(PimConfig(enabled=True, snapshot_path=snap_path), tz=timezone.utc)
    cfg = GatewayConfig(token_admin="bearer-secret", ui_password="ui-password")

    class _FakeDb:
        async def ping(self) -> bool:
            return True

    class _FakeCh:
        name = "signal"
        sse_connected = True

    class _FakeApprovals:
        async def list_open_approvals(self) -> list[dict[str, Any]]:
            return []

        async def list_approvals(self) -> list[dict[str, Any]]:
            return []

    # Verify build_overview includes strictly non-PII pim summary
    ov = await build_overview(
        config=cfg,
        db=cast(Any, _FakeDb()),
        channel=cast(Any, _FakeCh()),
        approvals=cast(Any, _FakeApprovals()),
        pim=pim,
        started_at=now,
        probe_external=False,
    )
    assert "pim" in ov
    ov_pim_json = json.dumps(ov["pim"])
    for pii_leak in (
        "Architecture Sync",
        "Dentist Appointment",
        "Top Secret Tax Return",
        "Accountant Bob",
        "Room 4B",
        "Main Street 5",
    ):
        assert pii_leak not in ov_pim_json
    parsed_ov_pim = PimSummaryResponse.model_validate(ov["pim"])
    assert parsed_ov_pim.configured is True
    assert parsed_ov_pim.in_meeting is True
    assert parsed_ov_pim.unread_count == 2

    # HTTP route split: /v1/pim/summary (Bearer) vs /ui/pim (UI cookie ONLY)
    app = create_http_app(
        config=cfg,
        db=cast(Any, _FakeDb()),
        channel=cast(Any, _FakeCh()),
        approvals=cast(Any, _FakeApprovals()),
        chat=StubChatController(),
        pim=pim,
        probe_external_overview=False,
    )
    client = TestClient(app)

    # Bearer route requires Bearer token and returns strictly non-PII summary
    assert client.get("/v1/pim/summary").status_code == 401
    r_bearer = client.get("/v1/pim/summary", headers={"Authorization": "Bearer bearer-secret"})
    assert r_bearer.status_code == 200
    assert r_bearer.headers.get("cache-control") == "no-store"
    bearer_text = r_bearer.text
    for pii_leak in (
        "Architecture Sync",
        "Dentist Appointment",
        "Top Secret Tax Return",
        "Accountant Bob",
        "Room 4B",
    ):
        assert pii_leak not in bearer_text
    assert set(r_bearer.json().keys()) == set(PimSummaryResponse.model_fields.keys())

    # /ui/pim rejects unauthenticated AND Bearer token callers (UI cookie ONLY)
    assert client.get("/ui/pim").status_code == 401
    assert (
        client.get("/ui/pim", headers={"Authorization": "Bearer bearer-secret"}).status_code == 401
    )

    # Authenticated UI cookie receives full read-only Agenda + Inbox
    r_login = client.post("/ui/login", json={"username": "mypai", "password": "ui-password"})
    assert r_login.status_code == 200
    r_ui_pim = client.get("/ui/pim")
    assert r_ui_pim.status_code == 200
    assert r_ui_pim.headers.get("cache-control") == "no-store"
    ui_snap = PimUiSnapshotResponse.model_validate(r_ui_pim.json())
    assert ui_snap.configured is True
    assert ui_snap.in_meeting is True
    assert ui_snap.active_event is not None
    assert ui_snap.active_event["title"] == "Architecture Sync"
    assert ui_snap.mail["envelopes"][0]["subject"] == "Top Secret Tax Return"


@pytest.mark.asyncio
async def test_lifecycle_pim_reminders_dedup_pruning_and_in_meeting_sync(tmp_path: Path) -> None:
    snap_path = tmp_path / "latest.json"
    now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    _write_snapshot(snap_path, _sample_snapshot(now))

    cfg = GatewayConfig(
        pim=PimConfig(
            enabled=True,
            snapshot_path=snap_path,
            reminder_enabled=True,
            reminder_lead_minutes=15,
            in_meeting_quiet_presence=True,
        )
    )
    pim = PimSnapshotReader(cfg.pim, tz=timezone.utc)
    presence = PrincipalPresenceState(cfg.presence, in_meeting_quiet_presence=True)

    state_store: dict[str, Any] = {
        STATE_KEY_PIM_REMINDED: {
            "stale_old_fp_000000000000": (now - timedelta(hours=50)).isoformat(),
            "fresh_recent_fp_00000000": (now - timedelta(hours=10)).isoformat(),
        }
    }

    class _FakeStateDb:
        async def get_state(self, key: str, default: Any = None) -> Any:
            return state_store.get(key, default)

        async def set_state(self, key: str, value: Any) -> None:
            state_store[key] = value

    emitted_informs: list[dict[str, Any]] = []

    class _FakeInforms:
        async def reap_unread_timeouts(self) -> list[Any]:
            return []

        async def create_inform(self, **kwargs: Any) -> dict[str, Any]:
            emitted_informs.append(kwargs)
            return {"id": f"IN-{len(emitted_informs)}", **kwargs}

    published: list[tuple[str, dict[str, Any]]] = []

    class _FakeBus:
        def publish(self, topic: str, data: dict[str, Any]) -> None:
            published.append((topic, data))

    engine = LifecycleEngine(
        cfg,
        cast(Any, _FakeStateDb()),
        informs=cast(Any, _FakeInforms()),
        presence=presence,
        event_bus=cast(Any, _FakeBus()),
        pim=pim,
    )

    # Tick 1: updates in_meeting=True, emits exactly 1 reminder (Dentist in 12m), prunes >48h entry
    res1 = await engine.tick(now=now)
    assert res1["pim_reminders_sent"] == 1
    assert presence.in_meeting is True
    assert any(topic == "presence" and data.get("in_meeting") is True for topic, data in published)

    assert len(emitted_informs) == 1
    inf = emitted_informs[0]
    assert inf["source"] == "pim-calendar"
    assert inf["urgency"] == "normal"
    assert inf["tier"] == "info"
    assert inf["title"] == "Upcoming in 12m: Dentist Appointment"
    assert "personal" in inf["body"]
    assert "Main Street 5" in inf["body"]
    # NEVER leak raw descriptions or attendee lists
    assert "root canal" not in inf["body"]
    assert "Confidential agenda" not in inf["body"]

    expected_fp = event_fingerprint(
        "personal",
        (now + timedelta(minutes=12)).isoformat(),
        "Dentist Appointment",
    )
    assert inf["metadata"]["pim_event_fingerprint"] == expected_fp
    assert expected_fp in state_store[STATE_KEY_PIM_REMINDED]
    assert "stale_old_fp_000000000000" not in state_store[STATE_KEY_PIM_REMINDED]
    assert "fresh_recent_fp_00000000" in state_store[STATE_KEY_PIM_REMINDED]

    # Tick 2: durable dedup prevents duplicate reminder
    res2 = await engine.tick(now=now + timedelta(minutes=1))
    assert res2["pim_reminders_sent"] == 0
    assert len(emitted_informs) == 1


def test_pim_reader_surfaces_degraded_errors_without_leaking_pii_on_summary(
    tmp_path: Path,
) -> None:
    """Phase 20 T4-d: degraded/corrupt PIM never disguises itself as healthy 0 unread / 0 events."""
    snap_path = tmp_path / "PIM" / "state" / "latest.json"
    now = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)
    reader = PimSnapshotReader(
        PimConfig(enabled=True, snapshot_path=snap_path, stale_after_minutes=90),
        tz=timezone.utc,
    )

    # 1. Partial error snapshot (mail + untrusted custom key with PII in value)
    broken = _sample_snapshot(now)
    broken["mail"]["envelopes"] = []
    broken["mail"]["unread_count"] = 0
    broken["errors"] = {
        "mail": "IMAP auth failed for alice@private.example (secret-host.internal)",
        "sync": "Missing credential(s): PIM_CALDAV_PASSWORD",
        "alice@private.example": "Should never leak as error_sources token",
    }
    _write_snapshot(snap_path, broken)

    summary = reader.summary(now=now)
    assert summary.configured is True
    assert summary.degraded is True
    assert summary.error_sources == ["mail", "other", "sync"]
    summary_json = summary.model_dump_json()
    for sensitive in (
        "alice@private.example",
        "secret-host.internal",
        "IMAP auth failed",
        "PIM_CALDAV_PASSWORD",
    ):
        assert sensitive not in summary_json

    ui_snap = reader.ui_snapshot(now=now)
    assert ui_snap.degraded is True
    assert "IMAP auth failed" in ui_snap.errors["mail"]
    assert "PIM_CALDAV_PASSWORD" in ui_snap.errors["sync"]

    # 2. Corrupt JSON snapshot file -> configured=True, stale=True, degraded=True, error_sources=["snapshot"]
    snap_path.write_text("{not valid json", encoding="utf-8")
    st = snap_path.stat()
    os.utime(snap_path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000))

    corrupt_summary = reader.summary(now=now)
    assert corrupt_summary.configured is True
    assert corrupt_summary.stale is True
    assert corrupt_summary.degraded is True
    assert corrupt_summary.error_sources == ["snapshot"]
    assert corrupt_summary.in_meeting is False

    corrupt_ui = reader.ui_snapshot(now=now)
    assert corrupt_ui.degraded is True
    assert "snapshot" in corrupt_ui.errors
    assert reader.due_reminders(now=now) == []


@pytest.mark.asyncio
async def test_lifecycle_pim_handles_stale_calendar_error_and_mail_only_degraded_cleanly(
    tmp_path: Path,
) -> None:
    """Phase 20 T4-e: stale/calendar errors clear in_meeting & pause reminders; mail-only errors do not."""
    snap_path = tmp_path / "latest.json"
    now = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)

    cfg = GatewayConfig(
        pim=PimConfig(
            enabled=True,
            snapshot_path=snap_path,
            reminder_enabled=True,
            reminder_lead_minutes=15,
            in_meeting_quiet_presence=True,
            stale_after_minutes=90,
        )
    )
    pim = PimSnapshotReader(cfg.pim, tz=timezone.utc)
    presence = PrincipalPresenceState(cfg.presence, in_meeting_quiet_presence=True)
    presence.update_desktop_state(
        active=True, idle_ms=0, locked=False, dnd=False, connected=True, now=now
    )

    emitted_informs: list[dict[str, Any]] = []

    class _FakeInforms:
        async def reap_unread_timeouts(self) -> list[Any]:
            return []

        async def create_inform(self, **kwargs: Any) -> dict[str, Any]:
            emitted_informs.append(kwargs)
            return {"id": f"IN-{len(emitted_informs)}", **kwargs}

    published: list[tuple[str, dict[str, Any]]] = []

    class _FakeBus:
        def publish(self, topic: str, data: dict[str, Any]) -> None:
            published.append((topic, data))

    engine = LifecycleEngine(
        cfg,
        None,
        informs=cast(Any, _FakeInforms()),
        presence=presence,
        event_bus=cast(Any, _FakeBus()),
        pim=pim,
    )

    # 1. Mail-only degraded snapshot -> calendar is still fresh & healthy, so in_meeting + reminders still work
    mail_degraded = _sample_snapshot(now)
    mail_degraded["errors"] = {"mail": "IMAP auth failed"}
    _write_snapshot(snap_path, mail_degraded)

    res_mail_err = await engine.tick(now=now)
    assert res_mail_err["pim_reminders_sent"] == 1
    assert presence.in_meeting is True
    # Soft quiet presence defers normal desktop notifications while in_meeting=True
    assert presence.resolve_inform_target(target_channel="desktop", urgency="normal", now=now) == (
        "attention_queue",
        "in_meeting_deferred",
    )

    # 2. Stale snapshot (>90m old) -> clears in_meeting=False cleanly and fires zero reminders
    res_stale = await engine.tick(now=now + timedelta(minutes=120))
    assert res_stale["pim_reminders_sent"] == 0
    assert presence.in_meeting is False
    assert published[-1][0] == "presence"
    assert published[-1][1]["in_meeting"] is False

    # 3. Re-enter meeting, then calendar error -> clears in_meeting=False and fires zero reminders
    _write_snapshot(snap_path, _sample_snapshot(now))
    st = snap_path.stat()
    os.utime(snap_path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000))
    await engine.tick(now=now)
    assert presence.in_meeting is True

    cal_broken = _sample_snapshot(now)
    cal_broken["errors"] = {"calendar": "khal today failed"}
    _write_snapshot(snap_path, cal_broken)
    st2 = snap_path.stat()
    os.utime(snap_path, ns=(st2.st_atime_ns, st2.st_mtime_ns + 4_000_000))
    res_cal_err = await engine.tick(now=now)
    assert res_cal_err["pim_reminders_sent"] == 0
    assert presence.in_meeting is False

    # 4. Midnight rollover: event only in upcoming starting right now (0m) -> "Starting now:" title
    rollover = _sample_snapshot(now)
    rollover["calendar"]["today"] = []
    rollover["calendar"]["upcoming"] = [
        {
            "title": "Midnight Deploy",
            "start-long": now.isoformat(),
            "end-long": (now + timedelta(minutes=30)).isoformat(),
            "calendar": "ops",
            "location": "",
            "all-day": False,
        }
    ]
    _write_snapshot(snap_path, rollover)
    st3 = snap_path.stat()
    os.utime(snap_path, ns=(st3.st_atime_ns, st3.st_mtime_ns + 6_000_000))
    res_rollover = await engine.tick(now=now)
    assert res_rollover["pim_reminders_sent"] == 1
    assert presence.in_meeting is True
    assert emitted_informs[-1]["title"] == "Starting now: Midnight Deploy"


def test_pim_build_ritual_context_and_free_cancelled_events_and_canonical_dedup(
    tmp_path: Path,
) -> None:
    """Unlocked #6: cancelled/free events skipped, Z/+00:00 deduped, ritual context built cleanly."""
    from mypai.gateway.pim import build_ritual_pim_context

    snap_path = tmp_path / "latest.json"
    now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    payload = _sample_snapshot(now)
    # Add cancelled and transparent/free active events that MUST NOT trigger in_meeting or reminders
    payload["calendar"]["today"].extend(
        [
            {
                "title": "Cancelled Standup",
                "start-long": (now - timedelta(minutes=5)).isoformat(),
                "end-long": (now + timedelta(minutes=25)).isoformat(),
                "calendar": "work",
                "status": "CANCELLED",
                "all-day": False,
            },
            {
                "title": "Optional Focus Block",
                "start-long": (now + timedelta(minutes=10)).isoformat(),
                "end-long": (now + timedelta(minutes=40)).isoformat(),
                "calendar": "work",
                "transparency": "TRANSPARENT",
                "all-day": False,
            },
        ]
    )
    # Add Z-formatted duplicate of Dentist Appointment + a tomorrow event in upcoming
    payload["calendar"]["upcoming"].extend(
        [
            {
                "title": "Dentist Appointment",
                "start-long": (now + timedelta(minutes=12)).isoformat().replace("+00:00", "Z"),
                "end-long": (now + timedelta(minutes=45)).isoformat().replace("+00:00", "Z"),
                "calendar": "personal",
                "location": "Main Street 5",
                "all-day": False,
            },
            {
                "title": "Quarterly Planning",
                "start-long": (now + timedelta(days=1, hours=1)).isoformat(),
                "end-long": (now + timedelta(days=1, hours=2)).isoformat(),
                "calendar": "work",
                "location": "HQ",
                "all-day": False,
                "description": "Secret quarterly figures should never appear in ritual markdown",
            },
        ]
    )
    _write_snapshot(snap_path, payload)

    reader = PimSnapshotReader(
        PimConfig(enabled=True, snapshot_path=snap_path, reminder_lead_minutes=15),
        tz=timezone.utc,
    )

    # Canonical dedup: Z vs +00:00 yields exactly 1 Dentist reminder; transparent block skipped
    due = reader.due_reminders(now=now)
    assert [c.title for c in due] == ["Dentist Appointment"]

    # Morning ritual context: leads with Today's Agenda, includes Tomorrow Preview + Unread Mail, zero description leaks
    morning = build_ritual_pim_context(reader, ritual="morning", now=now)
    assert morning["configured"] is True
    assert morning["ritual"] == "morning"
    assert morning["in_meeting"] is True
    assert any(ev["title"] == "Architecture Sync" for ev in morning["today_events"])
    assert all(ev["title"] != "Cancelled Standup" for ev in morning["today_events"])
    assert [ev["title"] for ev in morning["tomorrow_events"]] == ["Quarterly Planning"]
    assert morning["mail"]["unread_count"] == 2
    assert len(morning["mail"]["unread_items"]) == 1
    assert morning["mail"]["unread_items"][0]["subject"] == "Top Secret Tax Return"
    assert "#### Today's Agenda" in morning["markdown"]
    assert "#### Tomorrow Preview" in morning["markdown"]
    assert "#### Unread Mail (2)" in morning["markdown"]
    assert "Secret quarterly figures" not in morning["markdown"]
    assert "root canal" not in morning["markdown"]

    # Evening ritual context: leads with Tomorrow's Agenda
    evening = reader.ritual_context(ritual="evening", now=now)
    assert evening["ritual"] == "evening"
    assert evening["markdown"].index("#### Tomorrow's Agenda") < evening["markdown"].index(
        "#### Today's Events"
    )

    # Only cancelled/free events active -> in_meeting MUST be False
    only_free = _sample_snapshot(now)
    only_free["calendar"]["today"] = [
        {
            "title": "Cancelled Sync",
            "start-long": (now - timedelta(minutes=5)).isoformat(),
            "end-long": (now + timedelta(minutes=20)).isoformat(),
            "calendar": "work",
            "status": "DECLINED",
            "all-day": False,
        },
        {
            "title": "Free Reminder",
            "start-long": (now - timedelta(minutes=5)).isoformat(),
            "end-long": (now + timedelta(minutes=20)).isoformat(),
            "calendar": "personal",
            "free": True,
            "all-day": False,
        },
    ]
    _write_snapshot(snap_path, only_free)
    st = snap_path.stat()
    os.utime(snap_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
    assert reader.summary(now=now).in_meeting is False


def test_pim_open_loops_mtime_cache_ritual_wiring_and_non_pii_summary(tmp_path: Path) -> None:
    """M22 W1-D: open_loops.py wired into pim.py with mtime cache, ritual surfacing, zero summary PII."""
    snap_path = tmp_path / "PIM" / "state" / "latest.json"
    loops_path = tmp_path / "USER" / "STATE" / "open-loops.json"
    now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    _write_snapshot(snap_path, _sample_snapshot(now))

    reader = PimSnapshotReader(
        PimConfig(enabled=True, snapshot_path=snap_path),
        tz=timezone.utc,
    )

    # Absent open-loops file fails soft cleanly
    empty_ctx = reader.open_loops_context()
    assert empty_ctx["available"] is False
    assert empty_ctx["count"] == 0
    assert reader.open_loops_load_count == 0

    # Write open-loops.json under inferred $LIFEOS_CWD/USER/STATE
    loops_path.parent.mkdir(parents=True, exist_ok=True)
    loops_path.write_text(
        json.dumps(
            {
                "updated": "2026-12-21T08:00:00Z",
                "loops": [
                    {
                        "id": "mail:vendor-1",
                        "kind": "mail",
                        "title": "Confirm confidential vendor contract",
                        "who": "Vendor Alice",
                        "age_days": 6,
                    },
                    {
                        "id": "followup:clinic",
                        "kind": "followup",
                        "title": "Call clinic about blood test",
                        "age_days": 11,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    # Repeated reads hit mtime cache (1 disk read)
    ol1 = reader.open_loops()
    ol2 = reader.open_loops()
    assert reader.open_loops_load_count == 1
    assert ol1 == ol2
    assert ol1.available is True
    assert ol1.count == 2
    assert ol1.oldest_age_days == 11

    # Ritual context surfaces open_loops dict + Markdown section
    morning = reader.ritual_context(ritual="morning", now=now)
    assert morning["open_loops"]["available"] is True
    assert morning["open_loops"]["count"] == 2
    assert "#### Open Loops (2, oldest 11d)" in morning["markdown"]
    assert "Confirm confidential vendor contract" in morning["markdown"]
    assert "Call clinic about blood test" in morning["markdown"]

    # Combined UI state helper exposes open_loops alongside agenda/mail
    combined = reader.state_with_open_loops(now=now)
    assert combined["open_loops"]["count"] == 2
    assert combined["mail"]["unread_count"] == 2

    # Non-PII Bearer summary MUST NEVER leak open-loop titles or details
    summary_json = reader.summary(now=now).model_dump_json()
    assert "Confirm confidential vendor contract" not in summary_json
    assert "Call clinic about blood test" not in summary_json
    assert "Vendor Alice" not in summary_json

    # Updating open-loops.json invalidates mtime cache cleanly
    loops_path.write_text(
        json.dumps(
            {
                "updated": "2026-12-21T09:00:00Z",
                "loops": [
                    {
                        "id": "invoice:inv-9",
                        "kind": "invoice",
                        "title": "Pay utility invoice",
                        "age_days": 2,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    st = loops_path.stat()
    os.utime(loops_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
    ol_after = reader.open_loops()
    assert reader.open_loops_load_count == 2
    assert ol_after.count == 1
    assert ol_after.loops[0].id == "invoice:inv-9"
