"""Unit & security tests for POST /ui/sessions/steer and read-only /ui/sessions/live/* invariants."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest
from starlette.testclient import TestClient

import mypai.gateway.slash_commands as slash_mod
from mypai.gateway.api import create_http_app
from mypai.gateway.channels.base import OutboundResult
from mypai.gateway.config import GatewayConfig, UiConfig
from mypai.gateway.events import UiEventBus
from mypai.gateway.presence import PrincipalPresenceState


class _StubChannel:
    name = "signal"
    sse_connected = True

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send_message(self, text: str, **_kwargs: Any) -> OutboundResult:
        del text
        return OutboundResult(channel="signal", sent_ts=1)


class _StubDb:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def ping(self) -> bool:
        return True

    async def insert_gateway_event(
        self,
        *,
        event_kind: str,
        summary: str,
        source: str = "gateway",
        channel: str = "ui",
        payload: dict[str, Any] | None = None,
        **_kw: Any,
    ) -> int:
        self.events.append(
            {
                "event_kind": event_kind,
                "summary": summary,
                "source": source,
                "channel": channel,
                "payload": dict(payload or {}),
            }
        )
        return len(self.events)


class _StubApprovals:
    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return []


class _StubSession:
    def __init__(self, name: str, *, enabled: bool = True, stall_reason: str | None = None) -> None:
        self.name = name
        self._enabled = enabled
        self._stall_reason = stall_reason
        self.aborted_count = 0

    def status(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": "agent",
            "enabled": self._enabled,
            "state": "active" if self._enabled else "disabled",
            "lifecycle_state": (
                "stalled" if self._stall_reason else ("idle" if self._enabled else "standby")
            ),
            "stall_reason": self._stall_reason,
            "busy": False,
        }

    async def abort(self) -> bool:
        self.aborted_count += 1
        self._stall_reason = None
        return True

    def live_trace_snapshot(self) -> dict[str, Any]:
        return {
            "session_name": self.name,
            "status": "active" if self._enabled else "disabled",
            "active_turn_id": "T-1" if self._enabled else None,
            "started_at": "2026-12-25T00:00:00Z",
            "thinking_preview": "",
            "tools": [],
            "events": [],
            "read_only": True,
        }


class _StubSessions:
    def __init__(self) -> None:
        self._items = {
            "lifeos-ops": _StubSession("lifeos-ops", enabled=True),
            "principal-chat": _StubSession("principal-chat", enabled=True),
            "disabled-one": _StubSession("disabled-one", enabled=False),
        }
        self.sent: list[dict[str, Any]] = []
        self.aborted: list[str] = []

    def get(self, name: str) -> Any:
        return self._items.get(name)

    def get_status(self, name: str) -> dict[str, Any] | None:
        s = self._items.get(name)
        return s.status() if s is not None else None

    def status(self) -> list[dict[str, Any]]:
        return [s.status() for s in self._items.values()]

    def telemetry(self, *, limit: int = 25) -> list[dict[str, Any]]:
        del limit
        return []

    def get_live_trace(self, name: str) -> dict[str, Any]:
        if name not in self._items:
            raise KeyError(name)
        return self._items[name].live_trace_snapshot()

    async def abort_session(self, name: str) -> dict[str, Any]:
        if name not in self._items:
            raise KeyError(name)
        self.aborted.append(name)
        ok = await self._items[name].abort()
        return {"name": name, "aborted": ok, "state": self._items[name].status()["state"]}

    async def send_session(
        self,
        name: str,
        *,
        message: str,
        mode: str = "prompt",
        wait_reply: bool = True,
        sender: str | None = None,
        **_kw: Any,
    ) -> dict[str, Any]:
        if name not in self._items:
            raise KeyError(name)
        self.sent.append(
            {
                "name": name,
                "message": message,
                "mode": mode,
                "wait_reply": wait_reply,
                "sender": sender,
            }
        )
        return {"turn_id": f"TR-{len(self.sent)}", "dispatched": mode, "status": "running"}


class _StubWorkflows:
    async def get_dag_run(self, dag_name: str, run_id: str) -> dict[str, Any]:
        return {
            "name": dag_name,
            "dagRunId": run_id,
            "statusLabel": "running",
            "nodes": [],
        }

    async def get_step_log(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"content": ""}


class _StubDesktopBridge:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def media_control(self, action: str, *, player: str | None = None) -> dict[str, Any]:
        self.calls.append({"action": action, "player": player})
        return {
            "ok": True,
            "status": "paused" if action == "play_pause" else "playing",
            "player": player or "spotify",
            "title": "Test Track",
            "artist": "Test Artist",
        }


class _StubRouting:
    def __init__(self, bridge: _StubDesktopBridge) -> None:
        self.desktop_bridge = bridge


def _make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    cfg = GatewayConfig(
        bearer_token="bearer-secret",
        ui_password="ui-secret-password",
        ui=UiConfig(enabled=True, dist_dir=tmp_path / "web-dist"),
    )
    db = _StubDb()
    sessions = _StubSessions()
    presence = PrincipalPresenceState(cfg.presence)
    bridge = _StubDesktopBridge()
    routing = _StubRouting(bridge)
    bus = UiEventBus()
    mesh_pushes: list[dict[str, Any]] = []
    mesh_peers = [
        {"pid": 5150, "title": "omp-worker", "status": "running"},
        {"pid": 6160, "title": "antigravity-bridge", "status": "idle"},
    ]

    async def _fake_probe(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return list(mesh_peers)

    class _FakePusher:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def send_to_pid(self, to_pid: int, *, body: str, **_kwargs: Any) -> dict[str, Any]:
            mesh_pushes.append({"pid": to_pid, "body": body})
            return {"outcome": "delivered"}

    monkeypatch.setattr(slash_mod, "probe_mesh_peers", _fake_probe)
    monkeypatch.setattr(slash_mod, "OmpMeshPusher", _FakePusher)

    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        sessions=cast(Any, sessions),
        presence=presence,
        routing=cast(Any, routing),
        workflows=cast(Any, _StubWorkflows()),
        event_bus=bus,
        probe_external_overview=False,
    )
    client = TestClient(app)
    r_login = client.post("/ui/login", json={"username": "mypai", "password": "ui-secret-password"})
    assert r_login.status_code == 200
    csrf = r_login.json()["csrf_token"]
    ui_hdrs = {
        "X-CSRF-Token": csrf,
        "Origin": "http://testserver",
        "Sec-Fetch-Site": "same-origin",
    }
    return {
        "app": app,
        "client": client,
        "ui_hdrs": ui_hdrs,
        "csrf": csrf,
        "db": db,
        "sessions": sessions,
        "presence": presence,
        "bridge": bridge,
        "mesh_pushes": mesh_pushes,
    }


def test_ui_sessions_steer_auth_csrf_same_origin_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POST /ui/sessions/steer enforces cookie-only auth (401 on Bearer), CSRF + Same-Origin (403), target allowlist & audit."""
    fx = _make_client(tmp_path, monkeypatch)
    client: TestClient = fx["client"]
    ui_hdrs: dict[str, str] = fx["ui_hdrs"]
    db: _StubDb = fx["db"]

    # 1. Cookie-only: unauthenticated & Bearer both get 401
    anon = TestClient(fx["app"])
    assert (
        anon.post(
            "/ui/sessions/steer",
            json={"target": "session:lifeos-ops", "message": "hi"},
        ).status_code
        == 401
    )
    assert (
        anon.post(
            "/ui/sessions/steer",
            json={"target": "session:lifeos-ops", "message": "hi"},
            headers={"Authorization": "Bearer bearer-secret"},
        ).status_code
        == 401
    )

    # 2. Missing / invalid CSRF and cross-origin get 403
    assert (
        client.post(
            "/ui/sessions/steer",
            json={"target": "session:lifeos-ops", "message": "hi"},
            headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/ui/sessions/steer",
            json={"target": "session:lifeos-ops", "message": "hi"},
            headers={
                "X-CSRF-Token": "wrong-token",
                "Origin": "http://testserver",
                "Sec-Fetch-Site": "same-origin",
            },
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/ui/sessions/steer",
            json={"target": "session:lifeos-ops", "message": "hi"},
            headers={
                "X-CSRF-Token": fx["csrf"],
                "Origin": "https://evil.example",
                "Sec-Fetch-Site": "cross-site",
            },
        ).status_code
        == 403
    )

    # 3. Payload schema bounds (422)
    assert (
        client.post(
            "/ui/sessions/steer",
            json={"target": "session:lifeos-ops", "message": "   "},
            headers=ui_hdrs,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/ui/sessions/steer",
            json={"target": "session:lifeos-ops", "message": "x" * 4001},
            headers=ui_hdrs,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/ui/sessions/steer",
            json={"target": "session:lifeos-ops", "message": "hi", "mode": "prompt"},
            headers=ui_hdrs,
        ).status_code
        == 422
    )

    # 4. Target validation: reject agy:*, pulse, disabled session, antigravity pid, unknown targets
    for bad_target in (
        "agy:abc123",
        "pulse",
        "dagu:build-cloud",
        "random-thing",
        "pid:6160",
        "session:disabled-one",
    ):
        r_bad = client.post(
            "/ui/sessions/steer",
            json={"target": bad_target, "message": "stop"},
            headers=ui_hdrs,
        )
        assert r_bad.status_code == 400, (
            f"Expected 400 for {bad_target}, got {r_bad.status_code}: {r_bad.text}"
        )

    for missing_target in ("session:nonexistent", "pid:999999"):
        r_miss = client.post(
            "/ui/sessions/steer",
            json={"target": missing_target, "message": "ping"},
            headers=ui_hdrs,
        )
        assert r_miss.status_code == 404, (
            f"Expected 404 for {missing_target}, got {r_miss.status_code}"
        )

    # Zero session_steer audit rows written on rejected requests
    assert [ev for ev in db.events if ev["event_kind"] == "session_steer"] == []

    # 5. Valid steer & follow_up to session:lifeos-ops
    r_sess = client.post(
        "/ui/sessions/steer",
        json={"target": "session:lifeos-ops", "message": "Prioritize PIM check", "mode": "steer"},
        headers=ui_hdrs,
    )
    assert r_sess.status_code == 200
    body_sess = r_sess.json()
    assert body_sess["ok"] is True
    assert body_sess["target"] == "session:lifeos-ops"
    assert body_sess["mode"] == "steer"
    assert isinstance(body_sess["detail"], str) and body_sess["detail"]
    assert fx["sessions"].sent[-1]["wait_reply"] is False
    assert fx["sessions"].sent[-1]["mode"] == "steer"

    r_fup = client.post(
        "/ui/sessions/steer",
        json={"target": "session:lifeos-ops", "message": "Then summarize", "mode": "follow_up"},
        headers=ui_hdrs,
    )
    assert r_fup.status_code == 200
    assert r_fup.json()["mode"] == "follow_up"

    # 6. Valid steer to live omp pid:5150
    r_pid = client.post(
        "/ui/sessions/steer",
        json={"target": "pid:5150", "message": "Run pytest before commit", "mode": "steer"},
        headers=ui_hdrs,
    )
    assert r_pid.status_code == 200
    body_pid = r_pid.json()
    assert body_pid["ok"] is True
    assert body_pid["target"] == "pid:5150"
    assert body_pid["mode"] == "steer"
    assert fx["mesh_pushes"][-1]["pid"] == 5150
    assert "Run pytest before commit" in fx["mesh_pushes"][-1]["body"]

    # 7. Audit events recorded in principal_gateway_events
    steer_events = [ev for ev in db.events if ev["event_kind"] == "session_steer"]
    assert len(steer_events) == 3
    assert all(ev["source"] == "ui:steer" and ev["channel"] == "ui" for ev in steer_events)
    assert [ev["payload"]["target"] for ev in steer_events] == [
        "session:lifeos-ops",
        "session:lifeos-ops",
        "pid:5150",
    ]


def test_ui_sessions_live_routes_remain_strictly_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify /ui/sessions/live/rpc/* and /ui/sessions/live/dagu/* stay cookie-only & strictly read-only."""
    fx = _make_client(tmp_path, monkeypatch)
    client: TestClient = fx["client"]
    ui_hdrs: dict[str, str] = fx["ui_hdrs"]

    anon = TestClient(fx["app"])
    assert (
        anon.get(
            "/ui/sessions/live/rpc/lifeos-ops",
            headers={"Authorization": "Bearer bearer-secret", "Origin": "http://testserver"},
        ).status_code
        == 401
    )
    assert (
        anon.get(
            "/ui/sessions/live/dagu/verify-local/run-1",
            headers={"Authorization": "Bearer bearer-secret", "Origin": "http://testserver"},
        ).status_code
        == 401
    )

    get_hdrs = {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}
    r_rpc = client.get("/ui/sessions/live/rpc/lifeos-ops", headers=get_hdrs)
    assert r_rpc.status_code == 200
    rpc_body = r_rpc.json()
    assert rpc_body["read_only"] is True
    assert rpc_body["steerable"] is True
    assert rpc_body["steer_target"] == "session:lifeos-ops"
    assert rpc_body["lifecycle_state"] == "idle"
    assert rpc_body["stall_reason"] is None

    r_dis = client.get("/ui/sessions/live/rpc/disabled-one", headers=get_hdrs)
    assert r_dis.status_code == 200
    assert r_dis.json()["steerable"] is False
    assert r_dis.json()["steer_target"] is None
    assert r_dis.json()["lifecycle_state"] == "standby"

    r_dagu = client.get("/ui/sessions/live/dagu/verify-local/run-1", headers=get_hdrs)
    assert r_dagu.status_code == 200
    dagu_body = r_dagu.json()
    assert dagu_body["read_only"] is True
    assert dagu_body["steerable"] is False
    assert dagu_body["steer_target"] is None
    assert dagu_body["lifecycle_state"] == "running"
    assert dagu_body["stall_reason"] is None

    # Mutating HTTP methods strictly rejected with 405
    assert (
        client.post("/ui/sessions/live/rpc/lifeos-ops", json={}, headers=ui_hdrs).status_code == 405
    )
    assert (
        client.post(
            "/ui/sessions/live/dagu/verify-local/run-1", json={}, headers=ui_hdrs
        ).status_code
        == 405
    )


def test_ui_sessions_abort_host_media_and_overview_enrichment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify POST /ui/sessions/abort, POST /ui/host/media, and enriched /ui/overview."""
    fx = _make_client(tmp_path, monkeypatch)
    client: TestClient = fx["client"]
    ui_hdrs: dict[str, str] = fx["ui_hdrs"]
    db: _StubDb = fx["db"]
    bridge: _StubDesktopBridge = fx["bridge"]
    presence: PrincipalPresenceState = fx["presence"]
    anon = TestClient(fx["app"])

    # 1. POST /ui/sessions/abort auth, CSRF, target allowlist, and audit log
    assert anon.post("/ui/sessions/abort", json={"target": "session:lifeos-ops"}).status_code == 401
    assert (
        anon.post(
            "/ui/sessions/abort",
            json={"target": "session:lifeos-ops"},
            headers={"Authorization": "Bearer bearer-secret"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/ui/sessions/abort",
            json={"target": "session:lifeos-ops"},
            headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
        ).status_code
        == 403
    )
    assert (
        client.post("/ui/sessions/abort", json={"target": "   "}, headers=ui_hdrs).status_code
        == 422
    )
    for bad in ("agy:abc", "dagu:build/1", "pulse", "session:disabled-one", "pid:5150"):
        assert (
            client.post("/ui/sessions/abort", json={"target": bad}, headers=ui_hdrs).status_code
            == 400
        )
    assert (
        client.post(
            "/ui/sessions/abort", json={"target": "session:missing"}, headers=ui_hdrs
        ).status_code
        == 404
    )

    r_abort = client.post(
        "/ui/sessions/abort",
        json={"target": "session:lifeos-ops"},
        headers=ui_hdrs,
    )
    assert r_abort.status_code == 200
    assert r_abort.json()["ok"] is True
    assert r_abort.json()["aborted"] is True
    assert r_abort.json()["target"] == "session:lifeos-ops"
    assert fx["sessions"].aborted == ["lifeos-ops"]
    abort_events = [ev for ev in db.events if ev["event_kind"] == "session_abort"]
    assert len(abort_events) == 1
    assert abort_events[0]["payload"]["target"] == "session:lifeos-ops"

    # 2. POST /ui/host/media auth, CSRF, strict action validation, bridge proxy, and presence sync
    assert anon.post("/ui/host/media", json={"action": "play_pause"}).status_code == 401
    assert (
        anon.post(
            "/ui/host/media",
            json={"action": "play_pause"},
            headers={"Authorization": "Bearer bearer-secret"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/ui/host/media",
            json={"action": "play_pause"},
            headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
        ).status_code
        == 403
    )
    assert (
        client.post("/ui/host/media", json={"action": "rescan"}, headers=ui_hdrs).status_code == 422
    )

    for act in ("play_pause", "next", "previous"):
        r_med = client.post("/ui/host/media", json={"action": act}, headers=ui_hdrs)
        assert r_med.status_code == 200
        assert r_med.json()["ok"] is True
        assert r_med.json()["action"] == act
    assert [c["action"] for c in bridge.calls] == ["play_pause", "next", "previous"]
    assert presence.desktop_music.status == "playing"
    assert presence.desktop_music.player == "spotify"

    # 3. GET /ui/overview exposes enriched presence snapshot + server-computed agent steerability
    r_ov = client.get("/ui/overview?include_host=0")
    assert r_ov.status_code == 200
    ov = r_ov.json()
    pres_ov = ov["presence"]
    assert pres_ov["last_interaction_surface"] == "webui"
    assert pres_ov["last_interaction_at"] is not None
    assert "active" in pres_ov["messenger_silent_hours"]
    assert "next_change_at" in pres_ov["messenger_silent_hours"]
    assert pres_ov["desktop_music"]["player"] == "spotify"
    assert pres_ov["mic_recording"] == {"active": False, "mode": "idle"}

    agents_by_id = {a["id"]: a for a in ov["agents"]}
    assert agents_by_id["session:lifeos-ops"]["steerable"] is True
    assert agents_by_id["session:lifeos-ops"]["steer_target"] == "session:lifeos-ops"
    assert agents_by_id["session:lifeos-ops"]["lifecycle_state"] == "idle"
    assert agents_by_id["session:disabled-one"]["steerable"] is False
    assert agents_by_id["session:disabled-one"]["steer_target"] is None
    assert agents_by_id["session:disabled-one"]["lifecycle_state"] == "standby"
