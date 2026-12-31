"""Unit tests for Phase 14 T2 overview active_runs telemetry and sessions SSE transitions."""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from mypai.gateway.api import create_http_app
from mypai.gateway.config import BoardConfig, GatewayConfig, NamedSessionConfig
from mypai.gateway.events import UiEvent, UiEventBus
from mypai.gateway.overview import (
    build_overview,
    compute_active_runs_summary,
    compute_board_summary,
)
from mypai.gateway.sessions import NamedSessionManager
from mypai.gateway.ui_auth import UiAuthManager


class _FakeChannel:
    name = "signal"
    sse_connected = True


class _FakeApprovals:
    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return []

    async def list_approvals(self) -> list[dict[str, Any]]:
        return []


class _CountingDb:
    def __init__(
        self,
        *,
        board_cards: list[dict[str, Any]] | None = None,
        oneoff_turns: list[dict[str, Any]] | None = None,
    ) -> None:
        self.board_cards = list(board_cards or [])
        self.oneoff_turns = list(oneoff_turns or [])
        self.ui_sessions: dict[str, dict[str, Any]] = {}
        self.calls: dict[str, int] = {}

    def _bump(self, name: str) -> None:
        self.calls[name] = self.calls.get(name, 0) + 1

    async def ping(self) -> bool:
        self._bump("ping")
        return True

    async def fetch_recent_gateway_events(self, *, limit: int = 30) -> list[dict[str, Any]]:
        del limit
        self._bump("fetch_recent_gateway_events")
        return []

    async def list_board_cards(self, *, limit: int = 200) -> list[dict[str, Any]]:
        del limit
        self._bump("list_board_cards")
        return list(self.board_cards)

    async def list_turn_telemetry(
        self,
        *,
        limit: int = 50,
        source: str | None = None,
        parent_call_id: str | None = None,
        since: datetime | None = None,
    ) -> list[dict[str, Any]]:
        del limit, source, parent_call_id, since
        self._bump("list_turn_telemetry")
        return list(self.oneoff_turns)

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


class _StubSessions:
    def __init__(
        self,
        statuses: list[dict[str, Any]],
        telemetry_items: list[dict[str, Any]],
    ) -> None:
        self._statuses = statuses
        self._telemetry = telemetry_items

    def status(self) -> list[dict[str, Any]]:
        return list(self._statuses)

    def telemetry(self, *, limit: int = 25) -> list[dict[str, Any]]:
        return list(self._telemetry)[:limit]


def _card(card_id: str, status: str) -> dict[str, Any]:
    return {
        "id": card_id,
        "title": f"Card {card_id}",
        "description": "desc",
        "source": "test",
        "lane": "LOCAL",
        "runner": "omp",
        "status": status,
        "plan_approved": status not in ("ideas", "backlog", "planning"),
    }


def test_compute_active_runs_summary_scenarios() -> None:
    empty_board = compute_board_summary([], BoardConfig())

    # 1. All idle -> zeros
    assert compute_active_runs_summary(
        session_statuses=[
            {"name": "principal-chat", "state": "idle", "active": False, "busy": False}
        ],
        rpc_telemetry=[],
        oneoff_turns=[],
        board_summary=empty_board,
    ) == {
        "active_sessions": 0,
        "busy_sessions": 0,
        "running_turns": 0,
        "active_board_cards": 0,
        "total_running": 0,
    }

    # 2. Single active busy session with 1 running RPC turn -> total_running=1 (no double count)
    assert compute_active_runs_summary(
        session_statuses=[
            {"name": "principal-chat", "state": "active", "active": True, "busy": True}
        ],
        rpc_telemetry=[{"session": "principal-chat", "status": "running"}],
        oneoff_turns=[{"call_id": "CL-1", "status": "done"}],
        board_summary=empty_board,
    ) == {
        "active_sessions": 1,
        "busy_sessions": 1,
        "running_turns": 1,
        "active_board_cards": 0,
        "total_running": 1,
    }

    # 3. Mixed: 2 active (1 busy w/ 1 RPC turn, 1 idle) + 2 running one-offs + 2 in-flight board cards
    #    (non-running review/planned/done cards must NOT be counted as active_board_cards)
    mixed_board = compute_board_summary(
        [
            _card("c1", "planning"),
            _card("c2", "building"),
            _card("c3", "review"),
            _card("c4", "done"),
        ],
        BoardConfig(),
    )
    assert compute_active_runs_summary(
        session_statuses=[
            {"name": "principal-chat", "state": "active", "active": True, "busy": True},
            {"name": "lifeos-ops", "state": "active", "active": True, "busy": False},
            {"name": "disabled-sess", "state": "disabled", "active": False, "busy": False},
        ],
        rpc_telemetry=[
            {"session": "principal-chat", "status": "running"},
            {"session": "lifeos-ops", "status": "completed"},
        ],
        oneoff_turns=[
            {"call_id": "CL-1", "status": "running"},
            {"call_id": "CL-2", "status": "running"},
            {"call_id": "CL-3", "status": "error"},
        ],
        board_summary=mixed_board,
    ) == {
        "active_sessions": 2,
        "busy_sessions": 1,
        "running_turns": 3,
        "active_board_cards": 2,
        "total_running": 5,
    }

    # 4. Busy session whose telemetry has not recorded an active turn yet -> total_running=1
    assert compute_active_runs_summary(
        session_statuses=[{"name": "lifeos-ops", "state": "active", "active": True, "busy": True}],
        rpc_telemetry=[],
        oneoff_turns=[],
        board_summary=empty_board,
    ) == {
        "active_sessions": 1,
        "busy_sessions": 1,
        "running_turns": 0,
        "active_board_cards": 0,
        "total_running": 1,
    }


@pytest.mark.asyncio
async def test_overview_routes_expose_active_runs_without_extra_db_queries() -> None:
    cfg = GatewayConfig(token_admin="ov-tok", ui_password="ov-ui-password")
    db = _CountingDb(
        board_cards=[
            _card("c-build", "building"),
            _card("c-verify", "verifying"),
            _card("c-review", "review"),
        ],
        oneoff_turns=[
            {"call_id": "CL-01", "source": "llm-call", "status": "running"},
            {"call_id": "CL-02", "source": "llm-judge", "status": "done"},
            {
                "call_id": "CL-03",
                "source": "session:principal-chat",
                "caller_type": "session",
                "root_session_class": "chat",
                "status": "running",
                "started_at": "2026-12-21T21:00:00Z",
            },
        ],
    )
    sessions = _StubSessions(
        statuses=[
            {
                "name": "principal-chat",
                "kind": "chat",
                "state": "active",
                "active": True,
                "busy": True,
            },
            {
                "name": "lifeos-ops",
                "kind": "agent",
                "state": "active",
                "active": True,
                "busy": False,
            },
        ],
        telemetry_items=[],
    )

    # Direct build_overview check + single-query-per-table assertion
    snap = await build_overview(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _FakeChannel()),
        approvals=cast(Any, _FakeApprovals()),
        sessions=cast(Any, sessions),
        started_at=datetime.now(timezone.utc),
        probe_external=False,
        include_host=False,
    )
    expected_active_runs = {
        "active_sessions": 2,
        "busy_sessions": 1,
        "running_turns": 2,
        "active_board_cards": 2,
        "total_running": 4,
    }
    assert snap["active_runs"] == expected_active_runs
    assert db.calls["list_board_cards"] == 1
    assert db.calls["list_turn_telemetry"] == 1

    # Both GET /v1/overview and GET /ui/overview expose identical active_runs summary
    ui_auth = UiAuthManager(
        db=cast(Any, db),
        ui_password=cfg.ui_password,
        username=cfg.ui.username,
        session_ttl_seconds=cfg.ui.session_ttl_seconds,
        ticket_ttl_seconds=cfg.ui.ticket_ttl_seconds,
        cookie_name=cfg.ui.cookie_name,
    )
    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _FakeChannel()),
        approvals=cast(Any, _FakeApprovals()),
        sessions=cast(Any, sessions),
        ui_auth=ui_auth,
        probe_external_overview=False,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r_v1 = await client.get(
            "/v1/overview?include_host=0", headers={"Authorization": "Bearer ov-tok"}
        )
        assert r_v1.status_code == 200
        assert r_v1.json()["active_runs"] == expected_active_runs

        assert (await client.get("/ui/overview")).status_code == 401
        raw_cookie, _ui_sess = await ui_auth.create_session(auth_method="password")
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            cookies={cfg.ui.cookie_name: raw_cookie},
        ) as ui_client:
            r_ui = await ui_client.get("/ui/overview?include_host=0")
            assert r_ui.status_code == 200
            assert r_ui.json()["active_runs"] == expected_active_runs


@pytest.mark.asyncio
async def test_managed_agent_session_emits_sessions_sse_on_busy_idle_transitions(
    tmp_path: Path,
) -> None:
    mock_agent = tmp_path / "mock_agent.py"
    mock_agent.write_text(
        """#!/usr/bin/env python3
import json, sys, time

print(json.dumps({"type": "ready", "protocolVersion": 1}), flush=True)
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    cmd = json.loads(line)
    if cmd.get("type") == "prompt":
        print(json.dumps({"type": "agent_start"}), flush=True)
        time.sleep(0.02)
        print(json.dumps({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
        }), flush=True)
        print(json.dumps({"type": "prompt_result", "id": cmd.get("id"), "status": "completed"}), flush=True)
""",
        encoding="utf-8",
    )

    bus = UiEventBus()
    events: list[UiEvent] = []
    bus.add_listener(events.append)

    cfg = GatewayConfig(session_supervisor_interval_seconds=60.0)
    specs = [
        NamedSessionConfig(
            name="lifeos-ops",
            kind="agent",
            enabled=True,
            start="on_demand",
            cwd=tmp_path,
        )
    ]
    mgr = NamedSessionManager(
        cfg,
        None,
        cast(Any, _FakeChannel()),
        specs,
        cmd_overrides={"lifeos-ops": [sys.executable, "-u", str(mock_agent)]},
        event_bus=bus,
    )
    try:
        res = await mgr.send_session("lifeos-ops", message="ping", wait_reply=True, timeout_s=5.0)
        assert res["status"] == "completed"
        await mgr.stop_session("lifeos-ops", reason="manual")
        await asyncio.sleep(0.02)

        sess_evs = [
            e.data for e in events if e.topic == "sessions" and e.data.get("name") == "lifeos-ops"
        ]
        transitions = [(e.get("state"), e.get("active"), e.get("busy")) for e in sess_evs]
        # Must include wake (active, False), busy (active, True), idle-after-turn (active, False), and stop (idle, False)
        assert ("active", True, False) in transitions
        assert ("active", True, True) in transitions
        assert ("idle", False, False) in transitions
        # Verify deduplication: no two adjacent identical transitions
        for prev, curr in zip(transitions, transitions[1:]):
            assert prev != curr
    finally:
        await mgr.stop()


@pytest.mark.asyncio
async def test_headless_agy_probe_cache_and_health_surface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mypai.gateway import overview as ov_mod

    ov_mod.reset_headless_agy_probe_cache()
    calls = {"count": 0}
    captured_envs: list[dict[str, str]] = []

    class _FakeProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return (b'{"ok": true, "mode": "headless-agy"}', b"")

        def kill(self) -> None:
            return None

    async def _fake_exec(*args: Any, **kwargs: Any) -> _FakeProc:
        calls["count"] += 1
        if isinstance(kwargs.get("env"), dict):
            captured_envs.append(kwargs["env"])
        return _FakeProc()

    monkeypatch.setenv("MYPAI_TOKEN_ADMIN", "secret-admin-tok")
    monkeypatch.setenv("MYPAI_TOKEN_LIMITED", "secret-limited-tok")
    monkeypatch.setenv("DAGU_AUTH_BASIC_PASSWORD", "secret-dagu-pw")
    monkeypatch.setattr(ov_mod.shutil, "which", lambda name: "/usr/bin/agy-call")
    monkeypatch.setattr(ov_mod.asyncio, "create_subprocess_exec", _fake_exec)

    first = await ov_mod.probe_headless_agy_cached(ttl_seconds=60.0)
    second = await ov_mod.probe_headless_agy_cached(ttl_seconds=60.0)
    assert first["ok"] is True
    assert first["cached"] is False
    assert "headless-agy" in first["detail"]
    assert second["ok"] is True
    assert second["cached"] is True
    assert calls["count"] == 1
    assert len(captured_envs) == 1
    assert captured_envs[0].get("MYPAI_GATEWAY_TOKEN") == "secret-limited-tok"
    assert "MYPAI_TOKEN_ADMIN" not in captured_envs[0]
    assert "MYPAI_TOKEN_LIMITED" not in captured_envs[0]
    assert "DAGU_AUTH_BASIC_PASSWORD" not in captured_envs[0]
    cached = ov_mod.get_cached_headless_agy_probe()
    assert cached["ok"] is True
    assert cached["cached"] is True

    ov_mod.reset_headless_agy_probe_cache()
    empty = ov_mod.get_cached_headless_agy_probe()
    assert empty["ok"] is None
    assert empty["skipped"] is True
