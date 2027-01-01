"""Hermetic unit tests for Phase 19 cookie-only BioFeedbackSnapshotReader & HTTP endpoints."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import pytest
from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.biofeedback import (
    PAIN_LEVEL_LABELS,
    WELLTRACK_BODY_PARTS,
    BioFeedbackSnapshotReader,
    compute_welltrack_day,
    format_pain_level,
)
from mypai.gateway.config import BioFeedbackConfig, GatewayConfig
from mypai.gateway.ui_auth import UiAuthManager


class _StubChannel:
    name = "signal"


class _StubApprovals:
    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return []


class _StubDb:
    def __init__(self) -> None:
        self.ui_sessions: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []

    async def insert_gateway_event(self, **kwargs: Any) -> int:
        self.events.append(kwargs)
        return len(self.events)

    async def create_ui_session(
        self,
        *,
        session_hash: str,
        csrf_token: str,
        pw_fingerprint: str,
        auth_method: str,
        expires_at: Any,
    ) -> None:
        self.ui_sessions[session_hash] = {
            "session_hash": session_hash,
            "csrf_token": csrf_token,
            "pw_fingerprint": pw_fingerprint,
            "auth_method": auth_method,
            "expires_at": expires_at,
        }

    async def get_ui_session(self, session_hash: str) -> dict[str, Any] | None:
        return self.ui_sessions.get(session_hash)

    async def delete_ui_session(self, session_hash: str) -> None:
        self.ui_sessions.pop(session_hash, None)


def test_welltrack_taxonomy_and_english_labels_and_day_boundary() -> None:
    assert len(WELLTRACK_BODY_PARTS) == 43
    assert "front_head" in WELLTRACK_BODY_PARTS
    assert "back_neck" in WELLTRACK_BODY_PARTS
    assert "back_upper_back_middle" in WELLTRACK_BODY_PARTS
    assert "back_lower_back_middle" in WELLTRACK_BODY_PARTS

    assert PAIN_LEVEL_LABELS == {
        0: "Pain-Free",
        1: "Mild",
        2: "Uncomfortable",
        3: "Severe",
        4: "Horrible",
        5: "Excruciating",
    }
    assert format_pain_level(0) == "0 Pain-Free"
    assert format_pain_level(3) == "3 Severe"
    assert format_pain_level(5) == "5 Excruciating"

    # WellTrack 05:00 day boundary: 04:59 belongs to previous day, 05:00 starts current day
    assert (
        compute_welltrack_day(
            datetime(2026, 12, 24, 4, 59, tzinfo=timezone.utc),
            day_start="05:00",
            tz=timezone.utc,
        )
        == "2026-12-23"
    )
    assert (
        compute_welltrack_day(
            datetime(2026, 12, 24, 5, 0, tzinfo=timezone.utc),
            day_start="05:00",
            tz=timezone.utc,
        )
        == "2026-12-24"
    )


def test_biofeedback_reader_parses_mind_body_caches_mtime_and_rejects_symlinks(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "STATE"
    state_dir.mkdir()
    now = datetime(2026, 12, 24, 14, 0, tzinfo=timezone.utc)

    # Write Mind/Mood current.json + log.jsonl (State.ts format)
    (state_dir / "current.json").write_text(
        json.dumps(
            {
                "updated": "2026-12-24T10:00:00Z",
                "dims": {
                    "M": {
                        "value": 2,
                        "ts": "2026-12-24T10:00:00Z",
                        "note": "Good focus this morning",
                        "source": "checkin",
                    },
                    "E": {
                        "value": -1,
                        "ts": "2026-12-20T08:00:00Z",  # > 36h stale
                        "source": "manual",
                    },
                },
                "windows": {
                    "M": {"fresh": 12, "stale": 36},
                    "E": {"fresh": 12, "stale": 36},
                },
            }
        ),
        encoding="utf-8",
    )
    (state_dir / "log.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "ts": "2026-12-24T10:00:00Z",
                        "dim": "M",
                        "value": 2,
                        "scale": "signed",
                        "note": "Good focus this morning",
                        "source": "checkin",
                    }
                ),
                json.dumps(
                    {
                        "ts": "2026-12-23T21:00:00Z",
                        "dim": "SE",
                        "value": 1,
                        "scale": "signed",
                        "source": "evening",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # Write WellTrack Body/Pain body.jsonl + body-current.json
    (state_dir / "body.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "ts": "2026-12-23T09:00:00Z",
                        "day": "2026-12-23",
                        "kind": "pain_free",
                        "entries": [],
                        "note": "Felt great",
                        "source": "checkin",
                    }
                ),
                json.dumps(
                    {
                        "ts": "2026-12-24T09:30:00Z",
                        "day": "2026-12-24",
                        "kind": "pain",
                        "entries": [
                            {"body_part": "back_neck", "label": "HWS", "level": 2},
                            {"body_part": "back_lower_back_middle", "label": "LWS", "level": 3},
                        ],
                        "note": "Stiff after sitting",
                        "source": "checkin",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (state_dir / "body-current.json").write_text(
        json.dumps({"updated": "2026-12-24T09:30:00Z", "current_day": "2026-12-24"}),
        encoding="utf-8",
    )

    reader = BioFeedbackSnapshotReader(
        BioFeedbackConfig(enabled=True, state_dir=state_dir, day_start="05:00"),
        tz=timezone.utc,
    )

    snap = reader.ui_snapshot(now=now)
    assert snap.configured is True
    assert snap.available is True
    assert snap.current_day == "2026-12-24"
    assert snap.stale_dimensions_count == 1  # E is stale, M is fresh
    assert snap.latest_mind_note == "Good focus this morning"
    assert snap.body_pain_free_today is False
    assert snap.body_logged_days_14d == 2
    assert snap.body_pain_free_days_14d == 1
    assert len(snap.body_active_regions) == 2
    assert snap.body_active_regions[0].body_part == "back_neck"
    assert snap.body_active_regions[0].label == "Neck (Back / Cervical Spine)"
    assert snap.body_active_regions[0].level == 2
    assert snap.body_active_regions[0].level_label == "Uncomfortable"
    assert snap.body_active_regions[1].level_label == "Severe"
    assert len(snap.history_14d) == 4  # 2 mind + 2 body

    # Verify (st_mtime_ns, st_size) mtime caching hits on repeated reads
    loads_after_first = reader.load_count
    assert loads_after_first == 4
    _ = reader.ui_snapshot(now=now)
    _ = reader.summary(now=now)
    assert reader.load_count == loads_after_first

    # Appending a new pain_free entry today invalidates ONLY body.jsonl cache
    with (state_dir / "body.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "ts": "2026-12-24T13:30:00Z",
                    "day": "2026-12-24",
                    "kind": "pain_free",
                    "entries": [],
                    "note": "Better after walk",
                    "source": "checkin",
                }
            )
            + "\n"
        )
    st = (state_dir / "body.jsonl").stat()
    os.utime(state_dir / "body.jsonl", ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    snap2 = reader.ui_snapshot(now=now)
    assert reader.load_count == loads_after_first + 1
    assert snap2.body_pain_free_today is True
    assert snap2.body_active_regions == []

    # Strictly non-PII summary contains zero notes/ratings/body_parts
    summary = reader.summary(now=now)
    dumped = summary.model_dump(mode="json")
    assert set(dumped.keys()) == {
        "configured",
        "available",
        "last_mind_at",
        "last_body_at",
        "stale_dimensions_count",
    }
    assert summary.available is True
    assert summary.stale_dimensions_count == 1

    # Symlinked state_dir is rejected fail-closed
    link_dir = tmp_path / "STATE_LINK"
    link_dir.symlink_to(state_dir)
    link_reader = BioFeedbackSnapshotReader(
        BioFeedbackConfig(enabled=True, state_dir=link_dir), tz=timezone.utc
    )
    assert link_reader.ui_snapshot(now=now).available is False


def test_biofeedback_http_routes_cookie_only_and_bearer_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "STATE"
    state_dir.mkdir()
    (state_dir / "current.json").write_text(
        json.dumps(
            {
                "updated": "2026-12-24T10:00:00Z",
                "dims": {
                    "M": {
                        "value": 3,
                        "ts": "2026-12-24T10:00:00Z",
                        "note": "PRIVATE_MOOD_NOTE_SHOULD_NOT_LEAK",
                        "source": "manual",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    cfg = GatewayConfig(token_admin="bf-secret", ui_password="ui-secret-password")
    cfg.biofeedback = BioFeedbackConfig(enabled=True, state_dir=state_dir, day_start="05:00")
    db = _StubDb()
    ui_auth = UiAuthManager(db=cast(Any, db), ui_password=cfg.ui_password)
    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        ui_auth=ui_auth,
        probe_external_overview=False,
    )
    client = TestClient(app)

    # 1. GET /ui/biofeedback MUST reject Bearer token with 401 (strictly cookie-only)
    r_bearer_ui = client.get("/ui/biofeedback", headers={"Authorization": "Bearer bf-secret"})
    assert r_bearer_ui.status_code == 401
    assert "PRIVATE_MOOD_NOTE_SHOULD_NOT_LEAK" not in r_bearer_ui.text

    # 2. POST /ui/biofeedback/checkin MUST reject Bearer token with 401
    assert (
        client.post(
            "/ui/biofeedback/checkin", headers={"Authorization": "Bearer bf-secret"}
        ).status_code
        == 401
    )

    # 3. GET /v1/biofeedback/summary is Bearer-safe and strictly non-PII
    assert client.get("/v1/biofeedback/summary").status_code == 401
    r_v1 = client.get("/v1/biofeedback/summary", headers={"Authorization": "Bearer bf-secret"})
    assert r_v1.status_code == 200
    v1_body = r_v1.json()
    assert v1_body["available"] is True
    assert "PRIVATE_MOOD_NOTE_SHOULD_NOT_LEAK" not in r_v1.text
    assert set(v1_body.keys()) == {
        "configured",
        "available",
        "last_mind_at",
        "last_body_at",
        "stale_dimensions_count",
    }

    # 4. Authenticated UI cookie reads GET /ui/biofeedback and rejects cross-origin with 403
    cookie_val, session = asyncio.run(ui_auth.create_session(auth_method="password"))
    client.cookies.set(cfg.ui.cookie_name, cookie_val)

    r_xorig = client.get(
        "/ui/biofeedback",
        headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
    )
    assert r_xorig.status_code == 403

    r_ok = client.get(
        "/ui/biofeedback",
        headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
    )
    assert r_ok.status_code == 200
    snap = r_ok.json()
    assert snap["available"] is True
    assert snap["latest_mind_note"] == "PRIVATE_MOOD_NOTE_SHOULD_NOT_LEAK"

    # 5. POST /ui/biofeedback/checkin requires CSRF (403 without) and spawns async check-in (202)
    assert (
        client.post(
            "/ui/biofeedback/checkin",
            headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
        ).status_code
        == 403
    )

    spawned: list[dict[str, Any]] = []

    async def _fake_spawn(
        *, source: str = "ui", state_dir: Path | None = None, **_kw: Any
    ) -> tuple[bool, str]:
        spawned.append({"source": source, "state_dir": state_dir})
        return True, "Check-in triggered (pid=4242)"

    monkeypatch.setattr("mypai.gateway.routes.ui_host.spawn_biofeedback_checkin", _fake_spawn)
    r_checkin = client.post(
        "/ui/biofeedback/checkin",
        headers={
            "Origin": "http://testserver",
            "Sec-Fetch-Site": "same-origin",
            "X-CSRF-Token": session.csrf_token,
        },
    )
    assert r_checkin.status_code == 202
    assert r_checkin.json()["ok"] is True
    assert r_checkin.json()["triggered"] is True
    assert spawned == [{"source": "ui", "state_dir": state_dir}]


@pytest.mark.asyncio
async def test_spawn_biofeedback_checkin_single_flight_and_reaping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 regression: concurrent check-in spawn is bounded (single-flight) and child is reaped."""
    from mypai.gateway.biofeedback import (
        reset_biofeedback_checkin_state,
        spawn_biofeedback_checkin,
    )

    reset_biofeedback_checkin_state()
    tools_dir = tmp_path / "lifeos" / "TOOLS"
    tools_dir.mkdir(parents=True)
    (tools_dir / "BioFeedback.ts").write_text("// stub\n", encoding="utf-8")

    release = asyncio.Event()
    waited = asyncio.Event()

    class _FakeProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid
            self.returncode: int | None = None

        async def wait(self) -> int:
            await release.wait()
            self.returncode = 0
            waited.set()
            return 0

    spawned_pids: list[int] = []

    async def _fake_exec(*_args: Any, **_kwargs: Any) -> Any:
        proc = _FakeProc(9000 + len(spawned_pids))
        spawned_pids.append(proc.pid)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    try:
        ok1, msg1 = await spawn_biofeedback_checkin(
            source="ui",
            lifeos_dir=tmp_path / "lifeos",
            bun_bin="/usr/bin/bun",
            cooldown_seconds=0.0,
        )
        assert ok1 is True and "pid=9000" in msg1

        # Second call while first is still running MUST be rejected single-flight
        ok2, msg2 = await spawn_biofeedback_checkin(
            source="ui",
            lifeos_dir=tmp_path / "lifeos",
            bun_bin="/usr/bin/bun",
            cooldown_seconds=0.0,
        )
        assert ok2 is False and "already in progress" in msg2.lower()
        assert len(spawned_pids) == 1

        # Finish first child -> background reaper awaits proc.wait() and unlocks next spawn
        release.set()
        await asyncio.wait_for(waited.wait(), timeout=2.0)
        await asyncio.sleep(0.02)

        ok3, msg3 = await spawn_biofeedback_checkin(
            source="ui",
            lifeos_dir=tmp_path / "lifeos",
            bun_bin="/usr/bin/bun",
            cooldown_seconds=0.0,
        )
        assert ok3 is True and "pid=9001" in msg3
    finally:
        reset_biofeedback_checkin_state()
