"""Unit and regression tests for Phase 7 M3 hotfixes (parked resume, daemon.sock push, unpark)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from starlette.testclient import TestClient

from mypai.desktop.bridge import DesktopBridgeService, DesktopDbusBackend
from mypai.gateway.api import create_http_app
from mypai.gateway.approvals import ApprovalService
from mypai.gateway.asks import AskService
from mypai.gateway.config import GatewayConfig
from mypai.gateway.mesh_client import OmpMeshPusher, parse_caller_pid
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.routing import PrincipalRoutingEngine


class _DummyChannel:
    name = "signal"

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send_message(self, text: str, **kwargs: Any) -> Any:
        return type("_Res", (), {"sent_ts": 123456})()

    async def send_reaction(self, emoji: str, target_ts: int) -> None:
        return None


class _DummyChat:
    pass


class _FakeDbus(DesktopDbusBackend):
    def __init__(self) -> None:
        super().__init__()
        self._connected = True
        self.closed_nids: list[int] = []
        self.next_nid = 500

    async def connect(self) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    async def get_idle_ms(self) -> int:
        return 1000

    async def is_locked(self) -> bool:
        return False

    async def is_dnd(self) -> bool:
        return False

    async def notify(
        self,
        *,
        title: str,
        body: str,
        urgency: str = "normal",
        app_icon: str = "dialog-information",
        actions: list[tuple[str, str]] | None = None,
        replaces_id: int = 0,
        image_path: str | None = None,
        resident: bool = False,
        expire_timeout: int | None = None,
    ) -> int:
        nid = self.next_nid
        self.next_nid += 1
        return nid

    async def close_notification(self, notification_id: int) -> None:
        self.closed_nids.append(notification_id)


class _RecordingPool:
    def __init__(self) -> None:
        self.queries: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.queries.append((sql, args))
        return [{"id": "AK-1", "status": "parked", "metadata": {"was_parked": True}}]

    async def execute(self, sql: str, *args: Any) -> str:
        self.queries.append((sql, args))
        return "OK"


class _FakeDb:
    def __init__(self) -> None:
        self.pool = _RecordingPool()
        self.notified: list[tuple[str, str]] = []

    async def notify_request_resolved(self, kind: str, item_id: str) -> None:
        self.notified.append((kind, item_id))


class _FakeDesktopClient:
    def __init__(self) -> None:
        self.closed_requests: list[str] = []

    async def close_request(self, request_id: str) -> bool:
        self.closed_requests.append(request_id)
        return True

    async def close_notification(self, notification_id: int) -> bool:
        return True


class _FakeSessions:
    def __init__(self, active: set[str] | None = None) -> None:
        self._active = active or set()
        self.sent: list[tuple[str, str, str]] = []

    def get(self, name: str) -> object | None:
        return object() if name in self._active else None

    async def send_session(
        self,
        name: str,
        *,
        message: str,
        mode: str = "steer",
        wait_reply: bool = False,
    ) -> dict[str, Any]:
        self.sent.append((name, message, mode))
        return {"ok": True}


class _FakeMeshPusher:
    def __init__(self) -> None:
        self.pushed: list[tuple[int, str]] = []

    async def send_to_pid(
        self,
        to_pid: int,
        *,
        body: str,
        to_agent: str = "Main",
        timeout_s: float = 5.0,
    ) -> dict[str, Any] | None:
        self.pushed.append((to_pid, body))
        return {"outcome": "delivered"}


def test_parse_caller_pid_variants() -> None:
    assert parse_caller_pid("863657/omp") == 863657
    assert parse_caller_pid("pid:4242") == 4242
    assert parse_caller_pid("99", {"caller_pid": 1234}) == 1234
    assert parse_caller_pid("omp", {"caller_pid": "5678"}) == 5678
    assert parse_caller_pid("omp", {"caller_pid": True}) is None
    assert parse_caller_pid("principal-chat", {}) is None
    assert parse_caller_pid("0/omp", {"caller_pid": 0}) is None


@pytest.mark.asyncio
async def test_omp_mesh_pusher_round_trip_and_missing_socket(tmp_path: Path) -> None:
    # Missing socket returns None cleanly
    missing = OmpMeshPusher(tmp_path / "nope")
    assert await missing.send_to_pid(12345, body="hello") is None

    daemon_dir = tmp_path / "daemon"
    daemon_dir.mkdir()
    (daemon_dir / "token").write_text("secret-mesh-tok\n", encoding="utf-8")
    sock_path = daemon_dir / "daemon.sock"

    received_frames: list[dict[str, Any]] = []

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            hello_raw = await reader.readline()
            hello = json.loads(hello_raw.decode("utf-8"))
            received_frames.append(hello)
            assert hello["token"] == "secret-mesh-tok"
            writer.write((json.dumps({"v": 1, "ok": True}) + "\n").encode("utf-8"))
            await writer.drain()

            attach_raw = await reader.readline()
            attach = json.loads(attach_raw.decode("utf-8"))
            received_frames.append(attach)
            writer.write((json.dumps({"id": attach["id"], "ok": True}) + "\n").encode("utf-8"))
            # Emit a roster frame before receipt to verify pusher ignores unrelated frames
            writer.write((json.dumps({"t": "roster", "peers": []}) + "\n").encode("utf-8"))
            await writer.drain()

            send_raw = await reader.readline()
            send_msg = json.loads(send_raw.decode("utf-8"))
            received_frames.append(send_msg)
            receipt = {
                "t": "receipt",
                "id": send_msg["id"],
                "receipt": {"to": send_msg["to"], "outcome": "delivered"},
            }
            writer.write((json.dumps(receipt) + "\n").encode("utf-8"))
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_unix_server(_handle, path=str(sock_path))
    try:
        pusher = OmpMeshPusher(daemon_dir)
        res = await pusher.send_to_pid(863657, body="Principal answered: Fix right away")
        assert res == {"to": "Main", "outcome": "delivered"}
        assert len(received_frames) == 3
        assert received_frames[2]["t"] == "send"
        assert received_frames[2]["toPid"] == 863657
        assert "Fix right away" in received_frames[2]["body"]
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_on_item_resolved_pushes_unparked_to_mesh_or_session_without_duplicates() -> None:
    cfg = GatewayConfig()
    channel = cast(Any, _DummyChannel())
    db = _FakeDb()
    approvals = ApprovalService(cfg, cast(Any, db), channel)
    asks = AskService(cfg, cast(Any, db), channel)
    presence = PrincipalPresenceState(cfg.presence)
    sessions = _FakeSessions(active={"principal-chat"})
    desktop = _FakeDesktopClient()
    mesh = _FakeMeshPusher()

    engine = PrincipalRoutingEngine(
        cfg,
        cast(Any, db),
        channel,
        approvals,
        asks,
        presence,
        sessions=cast(Any, sessions),
        desktop_bridge=cast(Any, desktop),
        mesh_pusher=cast(Any, mesh),
    )

    # 1. Headless parked ask without caller_watch -> pushes once via daemon.sock to pid:863657
    await engine._on_item_resolved(
        {
            "id": "AK-MESH-1",
            "status": "answered",
            "source": "863657/omp",
            "question": "Fix now?",
            "answer": "Fix right away",
            "metadata": {"was_parked": True},
        }
    )
    assert len(mesh.pushed) == 1
    assert mesh.pushed[0][0] == 863657
    assert "Fix right away" in mesh.pushed[0][1]
    assert sessions.sent == []

    # 2. Live TUI ask with caller_watch=True -> skipped by gateway (no duplicate delivery)
    await engine._on_item_resolved(
        {
            "id": "AK-WATCH-1",
            "status": "answered",
            "source": "863657/omp",
            "question": "Deploy?",
            "answer": "Yes",
            "metadata": {"was_parked": True, "caller_watch": True},
        }
    )
    assert len(mesh.pushed) == 1

    # 3. Non-parked ask -> skipped (caller receives synchronous HTTP response)
    await engine._on_item_resolved(
        {
            "id": "AK-SYNC-1",
            "status": "answered",
            "source": "863657/omp",
            "question": "Sync?",
            "answer": "Yes",
            "metadata": {},
        }
    )
    assert len(mesh.pushed) == 1

    # 4. Parked approval without caller_watch -> pushes decision via daemon.sock
    await engine._on_item_resolved(
        {
            "id": "AP-MESH-1",
            "status": "approved",
            "source": "omp",
            "title": "Run migration",
            "note": "looks good",
            "metadata": {"was_parked": True, "caller_pid": 4242},
        }
    )
    assert len(mesh.pushed) == 2
    assert mesh.pushed[1][0] == 4242
    assert "Principal approved" in mesh.pushed[1][1]
    assert "looks good" in mesh.pushed[1][1]

    # 5. Parked ask owned by gateway-managed session -> delivers via sessions only, not mesh
    await engine._on_item_resolved(
        {
            "id": "AK-SESS-1",
            "status": "answered",
            "source": "principal-chat",
            "question": "Pick slot",
            "answer": "Tomorrow",
            "metadata": {"was_parked": True, "session": "principal-chat", "caller_pid": 4242},
        }
    )
    assert len(mesh.pushed) == 2
    assert len(sessions.sent) == 1
    assert sessions.sent[0][0] == "principal-chat"
    assert sessions.sent[0][2] == "follow_up"
    assert "Tomorrow" in sessions.sent[0][1]


@pytest.mark.asyncio
async def test_park_pending_sql_sets_was_parked_metadata_for_approvals_and_asks() -> None:
    cfg = GatewayConfig()
    channel = cast(Any, _DummyChannel())
    db = _FakeDb()
    approvals = ApprovalService(cfg, cast(Any, db), channel)
    asks = AskService(cfg, cast(Any, db), channel)

    await approvals.park_pending(request_id="AP-1")
    await approvals.park_pending()
    await asks.park_pending(request_id="AK-1")
    await asks.park_pending()

    assert len(db.pool.queries) == 4
    for sql, _args in db.pool.queries:
        assert '{"was_parked": true}' in sql


def test_unpark_endpoint_accepts_desktop_bridge_callback_token() -> None:
    cfg = GatewayConfig(bearer_token="agent-tok")
    channel = cast(Any, _DummyChannel())
    db = _FakeDb()
    approvals = ApprovalService(cfg, cast(Any, db), channel)
    asks = AskService(cfg, cast(Any, db), channel)
    presence = PrincipalPresenceState(cfg.presence)

    class _FakeRouting:
        def __init__(self) -> None:
            self.triggers: list[str] = []

        async def unpark_all(self, *, trigger: str = "manual") -> dict[str, Any]:
            self.triggers.append(trigger)
            return {"ok": True, "trigger": trigger}

    fake_routing = _FakeRouting()
    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        approvals=approvals,
        chat=cast(Any, _DummyChat()),
        asks=asks,
        channel=channel,
        presence=presence,
        routing=cast(Any, fake_routing),
        bridge_callback_token="bridge-tok",
    )
    client = TestClient(app)

    resp_bad = client.post("/v1/unpark", headers={"Authorization": "Bearer wrong"})
    assert resp_bad.status_code == 403

    resp_bridge = client.post(
        "/v1/unpark",
        headers={"Authorization": "Bearer bridge-tok"},
        json={"trigger": "desktop"},
    )
    assert resp_bridge.status_code == 200
    assert resp_bridge.json() == {"ok": True, "trigger": "desktop"}
    assert fake_routing.triggers == ["desktop"]


@pytest.mark.asyncio
async def test_desktop_bridge_handles_unpark_start_and_later_actions() -> None:
    dbus = _FakeDbus()
    recorded: list[tuple[str, dict[str, Any]]] = []
    opened_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        recorded.append((request.url.path, body))
        if request.url.path == "/v1/ui/tickets":
            return httpx.Response(200, json={"url": "http://127.0.0.1:22085/ui/auth?ticket=t1"})
        return httpx.Response(200, json={"ok": True})

    http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        base_url="http://gateway",
    )
    svc = DesktopBridgeService(
        gateway_url="http://gateway",
        gateway_token="bridge-tok",
        dbus_backend=dbus,
        http_client=http_client,
    )
    svc._url_opener = opened_urls.append  # type: ignore[attr-defined]

    nid_start = await svc.send_notification(
        title="MyPAI — Items Waiting",
        body="2 parked requests",
        actions=[("unpark:start", "Start Now"), ("unpark:later", "Later")],
    )
    await svc.handle_action_invoked(nid_start, "unpark:start")
    assert nid_start in dbus.closed_nids
    assert ("/v1/ui/tickets", {"next": "/ui"}) in recorded
    assert opened_urls == ["http://127.0.0.1:22085/ui/auth?ticket=t1"]

    nid_later = await svc.send_notification(
        title="MyPAI — Items Waiting",
        body="2 parked requests",
        actions=[("unpark:start", "Start Now"), ("unpark:later", "Later")],
    )
    await svc.handle_action_invoked(nid_later, "unpark:later")
    assert nid_later in dbus.closed_nids
    assert ("/v1/park", {"reason": "desktop_later"}) in recorded
    await http_client.aclose()
