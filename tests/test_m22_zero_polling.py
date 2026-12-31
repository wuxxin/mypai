"""Milestone 22 Wave 1-A unit tests: zero-polling event-driven runtime & inline lifecycle cleanup."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
import types
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
import yaml
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect
from starlette.testclient import TestClient

from mypai.gateway.approvals import ApprovalService
from mypai.gateway.asks import AskService
from mypai.gateway.board_dispatcher import BoardDispatcher
from mypai.gateway.config import (
    BoardConfig,
    GatewayConfig,
    NamedSessionConfig,
    PimConfig,
    PresenceConfig,
    SilentHoursConfig,
)
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.hitl_bridge import HitlBridge
from mypai.gateway.lifecycle import LifecycleEngine
from mypai.gateway.mesh_client import GatewayMeshHub
from mypai.gateway.pim import PimSnapshotReader
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.role_auth import RoleBearerAuthMiddleware, RoleTokenRegistry
from mypai.gateway.routes.workflows import build_workflow_proxy_routes
from mypai.gateway.sessions import ManagedAgentSession, NamedSessionManager
from mypai.gateway.ui_auth import UiAuthManager, hash_session_token
from mypai.http_clients import DAGU_STATUS_RUNNING, DAGU_STATUS_WAITING
from mypai.inference import router as router_mod
from mypai.inference import strata_launcher

REPO_ROOT = Path(__file__).resolve().parents[1]
DAGU_ROOT = REPO_ROOT / "workflows" / "dagu"


class _DummyChannel:
    name = "signal"
    sse_connected = True

    async def send_message(self, text: str, **kwargs: Any) -> Any:
        return types.SimpleNamespace(sent_ts=1700000001000, channel="signal")

    async def send_poll(self, question: str, options: list[str], **kwargs: Any) -> Any:
        return types.SimpleNamespace(sent_ts=1700000002000, channel="signal")

    async def terminate_poll(self, poll_sent_ts: int) -> bool:
        return True

    async def remote_delete(self, target_ts: int) -> bool:
        return True


# 1. HitlBridge + BoardDispatcher + /internal/*/wake + Dagu YAML callbacks


@pytest.mark.asyncio
async def test_hitl_bridge_event_driven_wake_and_step_deadline_timers(tmp_path: Path) -> None:
    tick_calls = 0

    class _Wf:
        async def list_dag_runs(self, **_kwargs: Any) -> list[dict[str, Any]]:
            nonlocal tick_calls
            tick_calls += 1
            if tick_calls == 1:
                return []
            return [{"name": "hitl-smoke", "dagRunId": "run-1", "status": DAGU_STATUS_WAITING}]

        async def get_dag_run(self, name: str, run_id: str) -> dict[str, Any]:
            return {
                "name": name,
                "dagRunId": run_id,
                "nodes": [
                    {
                        "step": {
                            "id": "review_gate",
                            "name": "review_gate",
                            "action": "human.task",
                        },
                        "status": DAGU_STATUS_WAITING,
                    }
                ],
            }

    class _Approvals:
        async def create_approval(self, **kwargs: Any) -> dict[str, Any]:
            return {
                "id": "AP-hitl-1",
                "status": "pending",
                "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat(),
                **kwargs,
            }

    cfg = GatewayConfig(
        board=BoardConfig(
            enabled=True,
            hitl_poll_seconds=1,
            local_work_root=tmp_path / "local",
            cloud_work_root=tmp_path / "cloud",
        )
    )
    bridge = HitlBridge(cfg, workflows=_Wf(), approvals=_Approvals())
    await bridge.start()
    try:
        await asyncio.sleep(0.12)
        # Only the initial startup tick should have run; zero 0.05s steady-state polls.
        assert tick_calls == 1

        bridge.wake()
        await asyncio.sleep(0.05)
        assert tick_calls == 2
        assert len(bridge.pending_steps) == 1
        assert len(bridge._step_timers) == 1
    finally:
        await bridge.stop()
    assert bridge._step_timers == {}
    assert bridge._delayed_wakes == set()


@pytest.mark.asyncio
async def test_board_dispatcher_event_driven_wake_and_stage_timeout_timer(tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    reconcile_calls = 0

    class _BoardDb:
        def __init__(self) -> None:
            self.active: list[dict[str, Any]] = [
                {
                    "id": "WK-1",
                    "status": "planning",
                    "active_dagu_dag": "plan-local",
                    "active_dagu_run_id": "wb-1",
                    "stage_started_at": now.isoformat(),
                    "backoff_until": (now + timedelta(seconds=0.08)).isoformat(),
                }
            ]

        async def list_active_board_cards(self) -> list[dict[str, Any]]:
            nonlocal reconcile_calls
            reconcile_calls += 1
            return list(self.active)

        async def count_board_cards_by_status_stage_lane(self) -> list[dict[str, Any]]:
            return []

    class _BoardSvc:
        async def fail_active_stage(self, *args: Any, **kwargs: Any) -> None:
            return None

    class _Wf:
        async def list_queues(self) -> dict[str, Any]:
            return {"exec-local": {"total": 1}}

        async def get_dag_run(self, name: str, run_id: str) -> dict[str, Any]:
            return {"status": DAGU_STATUS_RUNNING, "startedAt": now.isoformat()}

    cfg = GatewayConfig(
        board=BoardConfig(
            enabled=True,
            dispatcher_poll_seconds=1,
            local_work_root=tmp_path / "local",
            cloud_work_root=tmp_path / "cloud",
        )
    )
    db = _BoardDb()
    disp = BoardDispatcher(cfg, cast(Any, db), cast(Any, _BoardSvc()), _Wf())
    await disp.start()
    try:
        await asyncio.sleep(0.03)
        # 1 tick calls list_active_board_cards twice (_reconcile_active_runs + _dispatch_pending)
        assert reconcile_calls == 2
        assert "WK-1:backoff" in disp._deadline_handles

        # Clear backoff and wait past the 0.08s TimerHandle -> fires automatically!
        db.active[0]["backoff_until"] = None
        await asyncio.sleep(0.12)
        assert reconcile_calls >= 4
        assert "WK-1:timeout" in disp._deadline_handles
    finally:
        await disp.stop()
    assert disp._deadline_handles == {}


def test_internal_wake_endpoints_enforce_dagu_internal_role_and_wake_services() -> None:
    hitl_wakes: list[float] = []
    board_wakes: list[bool] = []

    class _FakeHitl:
        def wake(self, *, delay_seconds: float = 0.0) -> None:
            hitl_wakes.append(delay_seconds)

    class _FakeDisp:
        def wake(self) -> None:
            board_wakes.append(True)

    cfg = GatewayConfig()
    ctx = types.SimpleNamespace(
        config=cfg,
        ui_auth=None,
        dagu_proxy=None,
        pulse_proxy=None,
        hitl_bridge=_FakeHitl(),
        board_dispatcher=_FakeDisp(),
    )
    routes = build_workflow_proxy_routes(cast(Any, ctx))
    registry = RoleTokenRegistry()
    registry.seed_token("token:dagu-internal", "secret-dagu-token-123456")
    registry.seed_token("token:peer", "secret-peer-token-123456")

    app = Starlette(routes=routes)
    app.add_middleware(RoleBearerAuthMiddleware, registry=registry)
    client = TestClient(app)

    # Unauthorized / wrong role rejected fail-closed
    assert client.post("/internal/workflows/hitl/wake").status_code == 401
    assert (
        client.post(
            "/internal/workflows/hitl/wake",
            headers={"Authorization": "Bearer secret-peer-token-123456"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/internal/board/wake",
            headers={"Authorization": "Bearer secret-peer-token-123456"},
        ).status_code
        == 403
    )

    # Valid token:dagu-internal wakes both HitlBridge (with pre_gate delay) and BoardDispatcher
    r_hitl = client.post(
        "/internal/workflows/hitl/wake",
        headers={"Authorization": "Bearer secret-dagu-token-123456"},
        json={"dag_name": "hitl-smoke", "dag_run_id": "r1", "event": "pre_gate"},
    )
    assert r_hitl.status_code == 200
    assert r_hitl.json()["woken"] is True
    assert hitl_wakes == [1.0]

    r_board = client.post(
        "/internal/board/wake",
        headers={"Authorization": "Bearer secret-dagu-token-123456"},
        json={"card_id": "WK-1", "dag_name": "plan-local", "event": "exit"},
    )
    assert r_board.status_code == 200
    assert r_board.json()["woken"] is True
    assert board_wakes == [True]


def test_dagu_yamls_wire_fail_soft_wake_callbacks() -> None:
    base = yaml.safe_load((DAGU_ROOT / "base.yaml").read_text(encoding="utf-8"))
    for hook in ("success", "failure", "exit"):
        script = str(base["handler_on"][hook]["run"])
        assert "board-stage wake" in script
        assert "--target hitl" in script
        assert "|| true" in script

    hitl = yaml.safe_load((DAGU_ROOT / "dags" / "hitl-smoke.yaml").read_text(encoding="utf-8"))
    prep_run = str(hitl["steps"][0]["run"])
    assert "board-stage wake" in prep_run
    assert "--target hitl" in prep_run
    assert "pre_gate" in prep_run
    assert "|| true" in prep_run

    for stage_dag in (
        "intake-local.yaml",
        "plan-local.yaml",
        "plan-cloud.yaml",
        "build-local.yaml",
        "build-cloud.yaml",
        "verify-local.yaml",
        "verify-cloud.yaml",
        "ship-serial.yaml",
    ):
        doc = yaml.safe_load((DAGU_ROOT / "dags" / stage_dag).read_text(encoding="utf-8"))
        for hook in ("success", "exit"):
            script = str(doc["handler_on"][hook]["run"])
            assert "board-stage wake" in script, f"{stage_dag} missing board-stage wake in {hook}"
            assert "--target board" in script
            assert "|| true" in script


# 2. sessions.py: resettable call_later timers, EOF restart, parent_call_id, RemoteSocketSession, unlink


@pytest.mark.asyncio
async def test_sessions_resettable_inactivity_timer_unlink_and_parent_call_id(
    tmp_path: Path,
) -> None:
    mock_script = tmp_path / "echo_rpc.py"
    mock_script.write_text(
        """#!/usr/bin/env python3
import json, sys, time
print(json.dumps({"type": "ready", "protocolVersion": 1}), flush=True)
for line in sys.stdin:
    if not line.strip():
        continue
    req = json.loads(line)
    if req.get("type") == "prompt":
        print(json.dumps({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}}), flush=True)
        print(json.dumps({"type": "prompt_result", "id": req.get("id"), "status": "completed"}), flush=True)
""",
        encoding="utf-8",
    )
    mock_script.chmod(0o755)

    captured_telemetry: list[dict[str, Any]] = []

    class _TelemetryDb:
        async def upsert_turn_telemetry(self, **kwargs: Any) -> dict[str, Any]:
            captured_telemetry.append(kwargs)
            return kwargs

    spec = NamedSessionConfig(
        name="lifeos-ops",
        kind="agent",
        enabled=True,
        start="on_demand",
        cwd=tmp_path,
        turn_timeout_seconds=0.15,
    )
    cfg = GatewayConfig()
    mgr = NamedSessionManager(
        cfg,
        cast(Any, _TelemetryDb()),
        cast(Any, _DummyChannel()),
        [spec],
        cmd_overrides={"lifeos-ops": [sys.executable, "-u", str(mock_script)]},
    )
    assert not hasattr(mgr, "_supervisor_task")

    await mgr.start()
    try:
        sess = cast(ManagedAgentSession, mgr.get("lifeos-ops"))
        res = await mgr.send_session(
            "lifeos-ops",
            message="hello",
            parent_call_id="CL-parent-001",
        )
        assert res["status"] == "completed"
        # _turn_context_file must be unlinked after turn end
        assert not sess._turn_context_file.exists()
        # parent_call_id propagated into turn telemetry metadata
        assert any(
            (row.get("metadata") or {}).get("parent_call_id") == "CL-parent-001"
            for row in captured_telemetry
        )

        # Verify close_session also removes any turn context file
        sess._turn_context_file.parent.mkdir(parents=True, exist_ok=True)
        sess._turn_context_file.write_text("{}", encoding="utf-8")
        await sess.close_session(reason="manual")
        assert not sess._turn_context_file.exists()
    finally:
        await mgr.stop()


def test_named_session_manager_lazy_imports_remote_socket_session_only_when_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[str] = []

    class _FakeRemoteSocketSession:
        def __init__(self, config: Any, spec: Any, **kwargs: Any) -> None:
            self._spec = spec
            created.append(f"{spec.name}:{getattr(spec, 'socket_path', '')}")

        @property
        def name(self) -> str:
            return self._spec.name

        @property
        def session_config(self) -> Any:
            return self._spec

    fake_mod = types.ModuleType("mypai.gateway.remote_session")
    setattr(fake_mod, "RemoteSocketSession", _FakeRemoteSocketSession)
    monkeypatch.setitem(sys.modules, "mypai.gateway.remote_session", fake_mod)

    remote_spec = NamedSessionConfig(name="agy-ops", kind="agent", enabled=True, cwd=tmp_path)
    object.__setattr__(remote_spec, "socket_path", "/run/user/1000/mypai-agy-ops.sock")
    local_spec = NamedSessionConfig(name="lifeos-ops", kind="agent", enabled=True, cwd=tmp_path)

    mgr = NamedSessionManager(
        GatewayConfig(),
        None,
        cast(Any, _DummyChannel()),
        [remote_spec, local_spec],
    )
    assert created == ["agy-ops:/run/user/1000/mypai-agy-ops.sock"]
    assert isinstance(mgr.get("agy-ops"), _FakeRemoteSocketSession)
    assert isinstance(mgr.get("lifeos-ops"), ManagedAgentSession)


# 3. approvals.py & asks.py: zero 1s slice + principal_message_refs purge


@pytest.mark.asyncio
async def test_approvals_zero_polling_wait_and_message_ref_purge() -> None:
    deleted_refs: list[tuple[str, str]] = []
    fetch_calls = 0

    class _FakePool:
        def __init__(self) -> None:
            self.row: dict[str, Any] = {
                "id": "AP-01",
                "status": "pending",
                "title": "Deploy",
                "summary": "Deploy",
                "source": "omp",
                "risk": "normal",
                "mode": "wait",
                "resolved_by": None,
                "sent_ts": None,
                "callback_url": None,
            }

        async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
            nonlocal fetch_calls
            if sql.strip().startswith("SELECT * FROM principal_approvals WHERE id = $1"):
                fetch_calls += 1
                return dict(self.row)
            if "UPDATE principal_approvals" in sql:
                self.row["status"] = args[1] if len(args) > 1 else "expired"
                self.row["resolved_by"] = args[3] if len(args) > 3 else "reaper"
                return dict(self.row)
            return None

        async def execute(self, sql: str, *args: Any) -> str:
            return "UPDATE 1"

    class _FakeDb:
        def __init__(self) -> None:
            self.pool = _FakePool()
            self.waiters: dict[str, list[asyncio.Event]] = {}

        def register_request_waiter(self, kind: str, item_id: str) -> asyncio.Event:
            ev = asyncio.Event()
            self.waiters.setdefault(f"{kind}:{item_id}", []).append(ev)
            return ev

        def unregister_request_waiter(self, kind: str, item_id: str, ev: asyncio.Event) -> None:
            self.waiters.get(f"{kind}:{item_id}", []).remove(ev)

        async def notify_request_resolved(self, kind: str, item_id: str) -> None:
            for ev in self.waiters.get(f"{kind}:{item_id}", ()):
                ev.set()

        async def delete_message_refs(self, target_kind: str, target_id: str) -> int:
            deleted_refs.append((target_kind, target_id))
            return 1

        async def insert_chat_turn(self, **kwargs: Any) -> int:
            return 1

    db = _FakeDb()
    svc = ApprovalService(GatewayConfig(), cast(Any, db), cast(Any, _DummyChannel()))

    async def _resolve_later() -> None:
        await asyncio.sleep(0.05)
        await svc.resolve_approval("AP-01", decision="approved", resolved_by="ui:principal")

    resolver = asyncio.create_task(_resolve_later())
    result = await svc.wait_for_resolution("AP-01", timeout_seconds=5.0)
    await resolver

    assert result["status"] == "approved"
    # Initial post-register check + post-notify check = 2 reads total (zero 1s polling slices)
    assert fetch_calls == 2
    assert ("approval", "AP-01") in deleted_refs


@pytest.mark.asyncio
async def test_asks_zero_polling_wait_and_message_ref_purge() -> None:
    deleted_refs: list[tuple[str, str]] = []
    fetch_calls = 0

    class _FakePool:
        def __init__(self) -> None:
            self.row: dict[str, Any] = {
                "id": "AK-01",
                "status": "pending",
                "question": "Pick one?",
                "options": ["A", "B"],
                "allow_multiple": False,
                "default_option": None,
                "sent_ts": None,
                "metadata": {},
            }

        async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
            nonlocal fetch_calls
            if sql.strip().startswith("SELECT * FROM principal_asks WHERE id = $1"):
                fetch_calls += 1
                return dict(self.row)
            if "UPDATE principal_asks" in sql:
                self.row["status"] = "answered"
                self.row["answer"] = "A"
                self.row["selected_options"] = ["A"]
                self.row["resolved_by"] = "ui:principal"
                return dict(self.row)
            return None

    class _FakeDb:
        def __init__(self) -> None:
            self.pool = _FakePool()
            self.waiters: dict[str, list[asyncio.Event]] = {}

        def register_request_waiter(self, kind: str, item_id: str) -> asyncio.Event:
            ev = asyncio.Event()
            self.waiters.setdefault(f"{kind}:{item_id}", []).append(ev)
            return ev

        def unregister_request_waiter(self, kind: str, item_id: str, ev: asyncio.Event) -> None:
            self.waiters.get(f"{kind}:{item_id}", []).remove(ev)

        async def notify_request_resolved(self, kind: str, item_id: str) -> None:
            for ev in self.waiters.get(f"{kind}:{item_id}", ()):
                ev.set()

        async def delete_message_refs(self, target_kind: str, target_id: str) -> int:
            deleted_refs.append((target_kind, target_id))
            return 1

        async def insert_chat_turn(self, **kwargs: Any) -> int:
            return 1

    db = _FakeDb()
    svc = AskService(GatewayConfig(), cast(Any, db), cast(Any, _DummyChannel()))

    async def _answer_later() -> None:
        await asyncio.sleep(0.05)
        await svc.answer_ask("AK-01", selected_options=["A"], resolved_by="ui:principal")

    answerer = asyncio.create_task(_answer_later())
    result = await svc.wait_for_resolution("AK-01", timeout_seconds=5.0)
    await answerer

    assert result["status"] == "answered"
    assert fetch_calls == 2
    assert ("ask", "AK-01") in deleted_refs


# 4. mesh_client.py: direct frame push + EOF wakeup (zero 15s poll)


@pytest.mark.asyncio
async def test_mesh_hub_pushes_frames_directly_and_signals_on_eof(tmp_path: Path) -> None:
    class _FakeMeshClient:
        def __init__(self) -> None:
            self.daemon_dir = tmp_path
            self.connected = True
            self.last_error = None
            self.my_pid = 1234
            self.title = "gateway"
            self.peers: dict[int, dict[str, Any]] = {}
            self.inbox: list[dict[str, Any]] = []

        async def ensure_connected(self) -> bool:
            return self.connected

        async def close(self) -> None:
            self.connected = False

        def read_inbox(self, *, clear: bool = True) -> list[dict[str, Any]]:
            items = list(self.inbox)
            if clear:
                self.inbox.clear()
            return items

        async def _handle_mesh_down(self, msg: dict[str, Any]) -> None:
            if msg.get("t") == "deliver":
                self.inbox.append({"id": msg["id"], "body": msg["body"]})

        async def _reader_loop(self) -> None:
            self.connected = False

    client = _FakeMeshClient()
    hub = GatewayMeshHub(tmp_path, mesh_client=cast(Any, client))
    assert not hasattr(hub, "_keepalive_task")

    # Frame delivered into _handle_mesh_down is immediately pushed into hub._shared_inbox
    await client._handle_mesh_down({"t": "deliver", "id": "m1", "body": "ping"})
    assert client.inbox == []
    assert hub.inbox_count("caller-a") == 1
    assert hub.drain_caller_inbox("caller-a")[0]["body"] == "ping"

    # EOF in _reader_loop sets _disconnect_event immediately
    hub._disconnect_event.clear()
    await client._reader_loop()
    assert hub._disconnect_event.is_set()


# 5. ui_auth.py + db.get_ui_session inline revoke


@pytest.mark.asyncio
async def test_ui_session_expired_row_is_revoked_inline() -> None:
    revoked: list[str] = []
    expired_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    raw_token = "expired-cookie-token-xyz"
    session_hash = hash_session_token(raw_token)

    class _FakePool:
        async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
            assert "expires_at > now()" not in sql
            return {
                "session_hash": args[0],
                "csrf_token": "csrf-123",
                "pw_fingerprint": "fp",
                "auth_method": "password",
                "created_at": expired_at,
                "last_seen_at": expired_at,
                "expires_at": expired_at,
                "is_expired": True,
            }

        async def execute(self, sql: str, *args: Any) -> str:
            if "DELETE FROM principal_ui_sessions" in sql:
                revoked.append(str(args[0]))
            return "DELETE 1"

    db = GatewayDatabase("postgresql://unused")
    db._pool = cast(Any, _FakePool())

    # Direct get_ui_session deletes inline and returns None
    assert await db.get_ui_session(session_hash) is None
    assert revoked == [session_hash]

    # UiAuthManager passes include_expired=True and explicitly calls revoke_session
    revoked.clear()
    auth = UiAuthManager(db=db, ui_password="test-password")
    req = types.SimpleNamespace(cookies={auth.cookie_name: raw_token})
    assert await auth.validate_request_cookie(cast(Any, req)) is None
    assert revoked == [session_hash]


# 6. lifecycle.py: min-heap deadlines, retention pruners, startup crash-safety sweep


@pytest.mark.asyncio
async def test_lifecycle_min_heap_deadlines_retention_pruners_and_startup_cleanup(
    tmp_path: Path,
) -> None:
    t0 = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)
    pruned_calls: list[str] = []

    class _RetentionDb:
        async def get_next_lifecycle_deadlines(self) -> dict[str, Any]:
            return {
                "next_approval_expiry": t0 + timedelta(seconds=120),
                "next_ask_expiry": t0 + timedelta(seconds=45),
                "next_inform_timeout": None,
            }

        async def prune_expired_gateway_events(self) -> int:
            pruned_calls.append("gateway_events")
            return 1

        async def prune_expired_ui_sessions(self) -> int:
            pruned_calls.append("ui_sessions")
            return 1

        async def prune_inbound_dedup(self) -> int:
            pruned_calls.append("inbound_dedup")
            return 3

        async def prune_outbound_dedup(self) -> int:
            pruned_calls.append("outbound_dedup")
            return 4

        async def prune_expired_informs(self) -> int:
            pruned_calls.append("expired_informs")
            return 2

        async def prune_signal_ux_state(self) -> int:
            pruned_calls.append("signal_ux_state")
            return 5

    # Build PIM snapshot with an upcoming meeting in 30 minutes (reminder due in 20m)
    pim_file = tmp_path / "PIM" / "state" / "latest.json"
    pim_file.parent.mkdir(parents=True, exist_ok=True)
    pim_file.write_text(
        json.dumps(
            {
                "configured": True,
                "generated_at": t0.isoformat(),
                "calendar": {
                    "configured": True,
                    "today": [
                        {
                            "title": "Standup",
                            "start": (t0 + timedelta(minutes=30)).isoformat(),
                            "end": (t0 + timedelta(minutes=45)).isoformat(),
                            "calendar": "work",
                        }
                    ],
                    "upcoming": [],
                },
                "mail": {"configured": False},
                "contacts": {"configured": False},
            }
        ),
        encoding="utf-8",
    )

    cfg = GatewayConfig(
        presence=PresenceConfig(
            messenger_silent_hours=SilentHoursConfig(
                enabled=True, timezone="UTC", start="23:00", end="07:00"
            )
        ),
        pim=PimConfig(enabled=True, snapshot_path=pim_file, reminder_lead_minutes=10),
    )
    presence = PrincipalPresenceState(cfg.presence, now=t0)
    presence.set_manual_dnd(True, duration_seconds=600, now=t0)
    pim_reader = PimSnapshotReader(cfg.pim, tz=timezone.utc)
    engine = LifecycleEngine(
        cfg,
        cast(Any, _RetentionDb()),
        presence=presence,
        pim=pim_reader,
    )

    deadlines = await engine.compute_next_deadlines(now=t0)
    kinds = {k for _dt, k in deadlines}
    assert {
        "approval_expiry",
        "ask_expiry",
        "manual_dnd",
        "silent_hours",
        "pim_meeting_start",
        "pim_reminder",
        "retention_prune",
    } <= kinds

    # Earliest deadline should be ask_expiry (+45s)
    armed = await engine._rebuild_heap_and_arm(now=t0)
    assert armed == t0 + timedelta(seconds=45)
    engine._cancel_timer()

    # Retention TTL pruners execute on housekeeping tick
    summary = await engine.tick(prune_housekeeping=True, now=t0)
    assert set(pruned_calls) == {
        "gateway_events",
        "ui_sessions",
        "inbound_dedup",
        "outbound_dedup",
        "expired_informs",
        "signal_ux_state",
    }
    assert summary["inbound_dedup_pruned"] == 3
    assert summary["outbound_dedup_pruned"] == 4
    assert summary["informs_pruned"] == 2
    assert summary["signal_ux_pruned"] == 5

    # Startup-only crash-safety sweep cleans dead-PID turn files, old tmp, and >24h agy-hook JSON
    rpc_dir = tmp_path / "mypai-rpc-turns"
    rpc_dir.mkdir()
    dead_turn = rpc_dir / "lifeos-ops-99999999-1.json"
    live_turn = rpc_dir / f"lifeos-ops-{os.getpid()}-2.json"
    dead_turn.write_text("{}", encoding="utf-8")
    live_turn.write_text("{}", encoding="utf-8")

    tmp_dir = tmp_path / "attachments"
    tmp_dir.mkdir()
    old_tts = tmp_dir / ".tts-tmp-abc.wav"
    old_tmp = tmp_dir / "partial.tmp"
    fresh_tmp = tmp_dir / "active.tmp"
    for p in (old_tts, old_tmp, fresh_tmp):
        p.write_bytes(b"data")
    now_epoch = time.time()
    os.utime(old_tts, (now_epoch - 300, now_epoch - 300))
    os.utime(old_tmp, (now_epoch - 300, now_epoch - 300))

    hook_dir = tmp_path / "agy-hook"
    hook_dir.mkdir()
    stale_hook = hook_dir / "conv-old.json"
    fresh_hook = hook_dir / "conv-new.json"
    stale_hook.write_text("{}", encoding="utf-8")
    fresh_hook.write_text("{}", encoding="utf-8")
    os.utime(stale_hook, (now_epoch - 90000, now_epoch - 90000))

    sweep = await engine.run_startup_cleanup(
        rpc_turns_dirs=[rpc_dir],
        tmp_scan_dirs=[tmp_dir],
        agy_hook_dirs=[hook_dir],
        reconcile_orphans=False,
        now_epoch=now_epoch,
    )
    assert sweep == {
        "rpc_turn_files_removed": 1,
        "tmp_files_removed": 2,
        "agy_hook_files_removed": 1,
        "orphaned_sessions_recovered": 0,
    }
    assert not dead_turn.exists()
    assert live_turn.exists()
    assert not old_tts.exists() and not old_tmp.exists() and fresh_tmp.exists()
    assert not stale_hook.exists() and fresh_hook.exists()
    await presence.stop()


# 7. inference/router.py: ASGI disconnect race, systemd D-Bus signals, ECONNREFUSED, debounce, SQLite TTL


@pytest.mark.asyncio
async def test_router_asgi_http_disconnect_race_has_zero_polling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    disconnect_ev = asyncio.Event()

    class _FakeClient:
        async def send(self, req: httpx.Request, *, stream: bool = True) -> httpx.Response:
            started.set()
            await asyncio.sleep(10.0)
            return httpx.Response(200)

    class _AsgiReq:
        async def is_disconnected(self) -> bool:
            return disconnect_ev.is_set()

        async def receive(self) -> dict[str, Any]:
            await disconnect_ev.wait()
            return {"type": "http.disconnect"}

    monkeypatch.setattr(router_mod, "client", _FakeClient())
    req = httpx.Request("POST", "http://127.0.0.1:20080/v1/chat/completions")
    task = asyncio.create_task(router_mod._send_with_disconnect_watch(req, cast(Any, _AsgiReq())))
    await asyncio.wait_for(started.wait(), timeout=1.0)
    disconnect_ev.set()
    with pytest.raises(ClientDisconnect):
        await asyncio.wait_for(task, timeout=1.0)


def test_router_systemd_dbus_signal_decoding_and_passive_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert router_mod.handle_systemd_unit_signal(
        member="PropertiesChanged",
        path="/org/freedesktop/systemd1/unit/local_2dchat_2dstrata_2eservice",
        body=["org.freedesktop.systemd1.Unit", {"ActiveState": "active"}],
        expected_services={"chat", "tiny"},
    ) == ("chat", "probe")
    assert router_mod.handle_systemd_unit_signal(
        member="PropertiesChanged",
        path="/org/freedesktop/systemd1/unit/local_2dtiny_2eservice",
        body=["org.freedesktop.systemd1.Unit", {"ActiveState": "failed"}],
        expected_services={"chat", "tiny"},
    ) == ("tiny", "offline")
    assert router_mod.handle_systemd_unit_signal(
        member="JobRemoved",
        path="/org/freedesktop/systemd1",
        body=[42, "/job/42", "local-fim.service", "done"],
        expected_services={"fim"},
    ) == ("fim", "probe")

    monkeypatch.setattr(router_mod, "available_services", {"chat", "tiny"})
    router_mod._mark_backend_connect_error("tiny")
    assert "tiny" not in router_mod.available_services
    assert "chat" in router_mod.available_services


def test_router_debounced_save_and_sqlite_retention_pruning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Verify periodic_save_task was retired
    assert not hasattr(router_mod, "periodic_save_task")

    # Verify debounced save coalesces bursty calls into a single flush
    flushes: list[bool] = []
    monkeypatch.setattr(
        router_mod, "check_and_save_usage", lambda force=False: flushes.append(True)
    )
    router_mod.schedule_debounced_save(delay_seconds=0.04)
    router_mod.schedule_debounced_save(delay_seconds=0.04)
    router_mod.schedule_debounced_save(delay_seconds=0.04)
    time.sleep(0.12)
    assert len(flushes) == 1
    router_mod.cancel_debounced_save()

    # Verify SQLite retention pruning preserves weekly rollups and deletes old request/daily rows
    db_file = tmp_path / "usage.db"
    monkeypatch.setattr(router_mod, "get_usage_db_path", lambda: str(db_file))
    monkeypatch.setattr(router_mod, "_db_conn", None)
    conn = router_mod.get_db_connection()
    try:
        ref_today = date(2026, 12, 31)
        old_req_date = (ref_today - timedelta(days=45)).isoformat()
        recent_req_date = (ref_today - timedelta(days=5)).isoformat()
        old_daily_date = (ref_today - timedelta(days=120)).isoformat()
        recent_daily_date = (ref_today - timedelta(days=10)).isoformat()

        conn.execute(
            """
            INSERT INTO request_events (
                timestamp, date, agent, service, model,
                uncached_input, cached_input, cached_write, output,
                is_streaming, status_code, duration
            ) VALUES (?, ?, 'omp', 'chat', 'chat', 100, 0, 0, 50, 0, 200, 1.0)
            """,
            (time.time() - 45 * 86400, old_req_date),
        )
        conn.execute(
            """
            INSERT INTO request_events (
                timestamp, date, agent, service, model,
                uncached_input, cached_input, cached_write, output,
                is_streaming, status_code, duration
            ) VALUES (?, ?, 'omp', 'chat', 'chat', 200, 0, 0, 75, 0, 200, 1.0)
            """,
            (time.time() - 5 * 86400, recent_req_date),
        )
        for day_str in (old_daily_date, recent_daily_date):
            conn.execute(
                """
                INSERT INTO daily_aggregates (
                    date, agent, service, model, calls, uncached_input, output
                ) VALUES (?, 'omp', 'chat', 'chat', 2, 300, 100)
                """,
                (day_str,),
            )
        conn.commit()

        pruned = router_mod.prune_usage_retention(
            conn,
            request_events_days=30,
            daily_aggregates_days=90,
            today=ref_today,
        )
        assert pruned == {"request_events_pruned": 1, "daily_aggregates_pruned": 1}

        rem_reqs = [r[0] for r in conn.execute("SELECT date FROM request_events").fetchall()]
        rem_daily = [r[0] for r in conn.execute("SELECT date FROM daily_aggregates").fetchall()]
        weekly_cnt = conn.execute("SELECT COUNT(*) FROM weekly_aggregates").fetchone()[0]
        assert rem_reqs == [recent_req_date]
        assert rem_daily == [recent_daily_date]
        assert weekly_cnt >= 2
    finally:
        conn.close()
        monkeypatch.setattr(router_mod, "_db_conn", None)


# 8. inference/strata_launcher.py: resettable threading.Timer idle clear


def test_strata_idle_cache_clear_resettable_timer() -> None:
    clears: list[str] = []
    done = threading.Event()

    class _FakeSvc:
        def __init__(self) -> None:
            self.status_lock = threading.Lock()
            self.status: dict[str, Any] = {"busy": False, "queued": 0}
            self.fifo = threading.Lock()
            self.last_request_at = 0.0

        def loaded(self) -> bool:
            return True

    svc = _FakeSvc()

    def _clear(reason: str) -> bool:
        clears.append(reason)
        done.set()
        return True

    timer = strata_launcher.IdleCacheClearTimer(
        0.08,
        get_service=lambda: svc,
        clear_fn=_clear,
    )
    try:
        # Arming resets the deadline
        svc.last_request_at = time.time()
        timer.arm(svc.last_request_at)
        assert timer.armed is True
        time.sleep(0.04)
        svc.last_request_at = time.time()
        timer.arm(svc.last_request_at)
        assert clears == []

        assert done.wait(timeout=0.5)
        assert len(clears) == 1
        assert timer.armed is False

        # Re-firing without new activity does not duplicate clear
        time.sleep(0.12)
        assert len(clears) == 1
    finally:
        timer.cancel()
