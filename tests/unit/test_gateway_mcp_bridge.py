"""Unit tests for Gateway-owned daemon.sock mesh hub and /v1/{mcp,peers,media}/* routes."""

from __future__ import annotations

import asyncio
import base64
import json
import signal
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from mypai.gateway.config import GatewayConfig
from mypai.gateway.events import UiEventBus
from mypai.gateway.mesh_client import (
    GatewayMeshHub,
    OmpMeshPusher,
    PeerPermissionError,
    PeerValidationError,
    policy_for_role,
)
from mypai.gateway.routes.mcp_bridge import (
    ALL_UNIFIED_MCP_TOOLS,
    build_mcp_bridge_routes,
    compute_mcp_tool_surface,
)
from mypai.gateway.sessions import SessionDisabledError
from mypai.media_client import LocalMediaClient


async def _start_mock_daemon_sock(
    daemon_dir: Path,
    *,
    token: str = "gw-mesh-token",
    initial_peers: list[dict[str, Any]],
    auto_reply: str | None = "Ack from mesh peer",
) -> tuple[asyncio.AbstractServer, list[dict[str, Any]], list[asyncio.StreamWriter]]:
    """Start a mock omp daemon.sock speaking v1 handshake + global agents/room v3."""
    daemon_dir.mkdir(parents=True, exist_ok=True)
    (daemon_dir / "token").write_text(token + "\n", encoding="utf-8")
    sock_path = daemon_dir / "daemon.sock"
    received: list[dict[str, Any]] = []
    writers: list[asyncio.StreamWriter] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writers.append(writer)
        try:
            hello = json.loads((await reader.readline()).decode("utf-8"))
            assert hello["token"] == token
            welcome = {
                "v": 1,
                "daemon": {"pid": 99991, "build": "19.8.15-test", "startedAt": 1},
                "caps": {"agents": 3},
            }
            writer.write((json.dumps(welcome) + "\n").encode("utf-8"))
            await writer.drain()

            req = json.loads((await reader.readline()).decode("utf-8"))
            assert req["op"] == "attach"
            ack = {
                "id": req["id"],
                "ok": True,
                "result": {"unit": {"kind": "agents", "key": "room"}},
            }
            writer.write((json.dumps(ack) + "\n").encode("utf-8"))
            writer.write(
                (json.dumps({"t": "roster", "peers": initial_peers}) + "\n").encode("utf-8")
            )
            await writer.drain()

            while True:
                raw = await reader.readline()
                if not raw:
                    break
                msg = json.loads(raw.decode("utf-8"))
                received.append(msg)
                if msg.get("t") == "send":
                    receipt = {
                        "t": "receipt",
                        "id": msg["id"],
                        "receipt": {"to": msg["to"], "outcome": "delivered"},
                    }
                    writer.write((json.dumps(receipt) + "\n").encode("utf-8"))
                    await writer.drain()
                    if auto_reply is not None:
                        deliver = {
                            "t": "deliver",
                            "id": f"reply-{msg['id']}",
                            "fromPid": msg["toPid"],
                            "from": str(msg["toPid"]),
                            "to": msg["from"],
                            "body": f"{auto_reply}: {msg['body']}",
                        }
                        writer.write((json.dumps(deliver) + "\n").encode("utf-8"))
                        await writer.drain()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    server = await asyncio.start_unix_server(handle, path=str(sock_path))
    return server, received, writers


class _FakeSessionManager:
    def __init__(self) -> None:
        self.sessions: dict[str, dict[str, Any]] = {
            "principal-chat": {
                "name": "principal-chat",
                "enabled": True,
                "state": "idle",
                "busy": False,
                "pid": 51001,
                "cwd": "/home/user/agent-private/lifeos",
                "kind": "chat",
                "start": "on_demand",
                "peers_role": "coordinator",
                "session_id": "sess-principal",
                "turn_count": 3,
            },
            "lifeos-ops": {
                "name": "lifeos-ops",
                "enabled": True,
                "state": "idle",
                "busy": False,
                "pid": 51002,
                "cwd": "/home/user/agent-private/lifeos",
                "kind": "agent",
                "start": "on_demand",
                "peers_role": "peer",
                "session_id": "sess-ops",
                "turn_count": 1,
            },
            "disabled-bot": {
                "name": "disabled-bot",
                "enabled": False,
                "state": "stopped",
                "busy": False,
                "pid": None,
                "cwd": "/tmp",
            },
        }
        self.turns: dict[str, list[dict[str, Any]]] = {
            "lifeos-ops": [
                {"turn_id": "TN-01", "status": "done", "text": "PIM synced"},
                {"turn_id": "TN-02", "status": "running", "partial_text": "Checking..."},
            ]
        }
        self.calls: list[tuple[Any, ...]] = []

    def status(self) -> list[dict[str, Any]]:
        return [dict(v) for v in self.sessions.values()]

    async def start_session(self, name: str) -> dict[str, Any]:
        if name not in self.sessions:
            raise KeyError(name)
        if not self.sessions[name]["enabled"]:
            raise SessionDisabledError(f"Session {name} is disabled")
        self.calls.append(("start", name))
        self.sessions[name]["state"] = "idle"
        return dict(self.sessions[name])

    async def stop_session(self, name: str, *, reason: str = "api") -> dict[str, Any]:
        if name not in self.sessions:
            raise KeyError(name)
        self.calls.append(("stop", name, reason))
        self.sessions[name]["state"] = "stopped"
        return dict(self.sessions[name])

    async def abort_session(self, name: str) -> dict[str, Any]:
        if name not in self.sessions:
            raise KeyError(name)
        self.calls.append(("abort", name))
        return {"name": name, "aborted": True}

    async def send_session(
        self,
        name: str,
        *,
        message: str,
        mode: str = "prompt",
        wait_reply: bool = True,
        timeout_s: float = 60.0,
        sender: str = "api",
    ) -> dict[str, Any]:
        if name not in self.sessions:
            raise KeyError(name)
        if not self.sessions[name]["enabled"]:
            raise SessionDisabledError(f"Session {name} is disabled")
        self.calls.append(("send", name, message, mode, wait_reply, sender))
        if not wait_reply:
            return {"name": name, "status": "running", "turn_id": "TN-async", "partial_text": ""}
        return {"name": name, "status": "done", "turn_id": "TN-99", "text": f"Reply: {message}"}

    def list_turns(self, name: str, *, limit: int = 20) -> list[dict[str, Any]]:
        if name not in self.sessions:
            raise KeyError(name)
        return list(self.turns.get(name, []))[:limit]

    def get_turn(self, name: str, turn_id: str) -> dict[str, Any] | None:
        if name not in self.sessions:
            raise KeyError(name)
        for item in self.turns.get(name, []):
            if item["turn_id"] == turn_id:
                return dict(item)
        return None


class _FakeDesktopBridge:
    def __init__(self, *, offline: bool = False) -> None:
        self.offline = offline
        self.sound_calls: list[dict[str, Any]] = []
        self.mpris_calls: list[dict[str, Any]] = []

    async def play_sound(
        self,
        *,
        sound: str | None = None,
        file_path: str | None = None,
        volume: float | None = None,
    ) -> dict[str, Any] | None:
        self.sound_calls.append({"sound": sound, "file_path": file_path, "volume": volume})
        if self.offline:
            return None
        return {"ok": True, "played": sound or file_path, "volume": volume}

    async def media_control(
        self,
        action: str,
        *,
        player: str | None = None,
    ) -> dict[str, Any] | None:
        self.mpris_calls.append({"action": action, "player": player})
        if self.offline:
            return None
        return {"ok": True, "action": action, "player": player or "spotify", "status": "playing"}


class _FakeGatewayContext:
    """Minimal GatewayContext-compatible object for isolated mcp_bridge route tests."""

    def __init__(
        self,
        *,
        daemon_dir: Path,
        sessions: _FakeSessionManager | None = None,
        desktop_bridge: _FakeDesktopBridge | None = None,
    ) -> None:
        self.config = GatewayConfig(omp_daemon_dir=daemon_dir)
        self.db = None
        self.sessions = sessions
        self.chat = None
        self.routing = None
        self.informs = None
        self.desktop_bridge = desktop_bridge
        self.event_bus = UiEventBus()
        self.probe_external_overview = False
        self.started_at = datetime.now(timezone.utc)


class _TestRoleStateMiddleware(BaseHTTPMiddleware):
    """Test-only middleware mapping Bearer tokens to verified request.state.{caller_role,token_id}."""

    TOKEN_MAP: dict[str, tuple[str, str, bool]] = {
        "tok-admin": ("admin", "token:admin", False),
        "tok-coordinator": ("coordinator", "token:coordinator", False),
        "tok-peer": ("peer", "token:peer", False),
        "tok-limited": ("limited", "token:limited", False),
        "tok-unset": ("", "token:unknown", False),
    }

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        auth = request.headers.get("authorization", "")
        tok = auth[7:].strip() if auth.startswith("Bearer ") else ""
        if tok in self.TOKEN_MAP:
            role, tid, pv = self.TOKEN_MAP[tok]
            if role:
                request.state.caller_role = role
            request.state.token_id = tid
            request.state.principal_verified = pv
        return await call_next(request)


def _build_test_app(
    ctx: _FakeGatewayContext,
    *,
    mesh_hub: GatewayMeshHub | None = None,
    media_client: LocalMediaClient | None = None,
) -> Starlette:
    routes = build_mcp_bridge_routes(
        cast(Any, ctx),
        mesh_hub=mesh_hub,
        media_client=media_client,
    )
    return Starlette(
        routes=routes,
        middleware=[Middleware(_TestRoleStateMiddleware)],
    )


def test_compute_mcp_tool_surface_role_ladder_and_ephemeral() -> None:
    admin = compute_mcp_tool_surface("admin", ephemeral=False)
    coord = compute_mcp_tool_surface("coordinator", ephemeral=False)
    peer = compute_mcp_tool_surface("peer", ephemeral=False)
    limited = compute_mcp_tool_surface("limited", ephemeral=False)
    unknown = compute_mcp_tool_surface("bogus-role", ephemeral=False)
    admin_eph = compute_mcp_tool_surface("admin", ephemeral=True)

    assert set(admin["tools"]) == set(ALL_UNIFIED_MCP_TOOLS)
    assert admin["can_system_ops"] is True
    assert admin["can_manage_peers"] is True
    assert admin["can_mutate_workflows"] is True
    assert admin["can_privileged_run"] is True
    assert "gateway_system_upgrade" in admin["tools"]
    assert "gateway_system_restart" in admin["tools"]

    # Coordinator loses gateway_system_* only
    assert "gateway_system_upgrade" not in coord["tools"]
    assert "gateway_system_restart" not in coord["tools"]
    assert coord["can_system_ops"] is False
    assert coord["can_manage_peers"] is True
    assert {
        "start_peer",
        "abort_peer",
        "stop_peer",
        "dagu_change",
        "desktop_play_sound",
        "desktop_mpris",
    } <= set(coord["tools"])

    # Peer loses peer start/abort/stop, dagu_change, desktop sound/mpris, and system ops
    for forbidden in (
        "start_peer",
        "abort_peer",
        "stop_peer",
        "dagu_change",
        "desktop_play_sound",
        "desktop_mpris",
        "gateway_system_upgrade",
        "gateway_system_restart",
    ):
        assert forbidden not in peer["tools"]
    assert {
        "list_peers",
        "send_peer",
        "read_inbox",
        "dagu_read",
        "dagu_execute",
        "privileged_run",
        "board_list",
    } <= set(peer["tools"])

    # Limited and ephemeral=True expose minimal inform/ask/health + media ONLY
    expected_minimal = {
        "principal_inform",
        "principal_ask_question",
        "principal_gateway_health",
        "list_media_models",
        "transcribe_audio",
        "speak_text",
        "embed_text",
        "generate_image",
        "extract_document",
    }
    assert set(limited["tools"]) == expected_minimal
    assert set(unknown["tools"]) == expected_minimal
    assert unknown["role"] == "limited"
    assert set(admin_eph["tools"]) == expected_minimal
    assert admin_eph["effective_role"] == "limited"
    assert admin_eph["ephemeral"] is True
    assert admin_eph["can_system_ops"] is False
    assert admin_eph["can_manage_peers"] is False
    assert admin_eph["can_mutate_workflows"] is False
    assert admin_eph["can_privileged_run"] is False


@pytest.mark.asyncio
async def test_gateway_mesh_hub_discovery_per_caller_inbox_and_lifecycle(tmp_path: Path) -> None:
    home_dir = tmp_path / "home"
    shared_dir = home_dir / "agent-shared" / "repo"
    private_dir = home_dir / "agent-private" / "lifeos"
    shared_dir.mkdir(parents=True)
    private_dir.mkdir(parents=True)
    daemon_dir = tmp_path / "daemon"

    initial_peers = [
        {"pid": 51001, "cwd": str(private_dir), "title": "principal-chat", "status": "idle"},
        {"pid": 61001, "cwd": str(shared_dir), "title": "shared-omp", "status": "idle"},
        {"pid": 61002, "cwd": str(private_dir), "title": "private-lifeos", "status": "running"},
    ]
    server, received, writers = await _start_mock_daemon_sock(
        daemon_dir,
        initial_peers=initial_peers,
        auto_reply="Mesh ack",
    )
    sessions = _FakeSessionManager()
    signaled: list[tuple[int, int]] = []

    async def fake_procs() -> list[dict[str, Any]]:
        return [
            {
                "pid": 77001,
                "kind": "pulse",
                "rss_mib": 42.0,
                "uptime": "01:00",
                "cwd": str(private_dir),
            }
        ]

    async def fake_pulse() -> dict[str, Any]:
        return {"reachable": True, "status": "active", "uptime_s": 60}

    hub = GatewayMeshHub(
        daemon_dir,
        home_dir=home_dir,
        host_process_scanner=fake_procs,
        pulse_health_fn=fake_pulse,
        signal_fn=lambda pid, sig: signaled.append((pid, int(sig))),
        ancestor_pids_fn=lambda _pid: set(),
        proc_env_fn=lambda _pid: {},
    )
    try:
        assert await hub.start() is True
        await asyncio.sleep(0.05)

        # policy_for_role fails closed on unknown
        assert policy_for_role("admin", home_dir=home_dir).can_signal_external() is True
        assert policy_for_role("nope", home_dir=home_dir).role == "limited"

        # list_peers deduplicates gateway session PID 51001 and computes actions[] per role
        admin_listing = await hub.list_peers(role="admin", sessions_status=sessions.status())
        by_id_admin = {a["id"]: a for a in admin_listing["agents"]}
        assert "pid:51001" not in by_id_admin
        assert by_id_admin["session:principal-chat"]["meta"]["mesh_registered"] is True
        assert by_id_admin["session:principal-chat"]["actions"] == [
            "start",
            "stop",
            "abort",
            "send",
        ]
        assert by_id_admin["pid:61001"]["actions"] == ["send", "abort", "stop"]
        assert by_id_admin["pulse"]["actions"] == ["stop"]

        limited_listing = await hub.list_peers(role="limited", sessions_status=sessions.status())
        by_id_limited = {a["id"]: a for a in limited_listing["agents"]}
        assert by_id_limited["session:principal-chat"]["actions"] == []
        assert by_id_limited["pid:61001"]["actions"] == ["send"]
        assert by_id_limited["pid:61002"]["actions"] == []
        assert by_id_limited["pulse"]["actions"] == []

        # send_peer enforces role boundaries
        with pytest.raises(PeerPermissionError):
            await hub.send_peer(
                role="limited",
                target="session:lifeos-ops",
                message="hi",
                sessions=sessions,
            )
        with pytest.raises(PeerPermissionError):
            await hub.send_peer(
                role="limited",
                target="pid:61002",
                message="private?",
                sessions=sessions,
            )

        # peer role can send to session:lifeos-ops and mesh pid:61001
        sess_res = await hub.send_peer(
            role="peer",
            target="session:lifeos-ops",
            message="check pim",
            sessions=sessions,
        )
        assert sess_res["text"] == "Reply: check pim"

        mesh_res = await hub.send_peer(
            role="peer",
            target="pid:61001",
            message="ping",
            wait_reply=True,
            timeout_s=5.0,
        )
        assert mesh_res["status"] == "delivered"
        assert mesh_res["text"] == "Mesh ack: ping"

        # Per-caller inbox isolation: unsolicited delivery seen independently by caller A and caller B
        deliver = {
            "t": "deliver",
            "id": "unsolicited-1",
            "fromPid": 61001,
            "from": "shared-omp",
            "to": "mypai-gateway",
            "body": "Heads up from terminal",
        }
        writers[0].write((json.dumps(deliver) + "\n").encode("utf-8"))
        await writers[0].drain()
        await asyncio.sleep(0.05)

        a_peek = await hub.read_inbox(role="peer", caller_key="caller-a", clear=False)
        assert any("Heads up from terminal" in m["body"] for m in a_peek["messages"])
        a_drain = await hub.read_inbox(role="peer", caller_key="caller-a", clear=True)
        assert len(a_drain["messages"]) >= 1
        # Caller A is now empty, Caller B still sees the message!
        assert (await hub.read_inbox(role="peer", caller_key="caller-a", clear=False))[
            "messages"
        ] == []
        b_read = await hub.read_inbox(role="coordinator", caller_key="caller-b", clear=True)
        assert any("Heads up from terminal" in m["body"] for m in b_read["messages"])

        # Lifecycle gating: peer cannot start/abort/stop; coordinator can manage sessions only; admin can signal external
        with pytest.raises(PeerPermissionError):
            await hub.start_peer(role="peer", peer_id="session:lifeos-ops", sessions=sessions)
        with pytest.raises(PeerPermissionError):
            await hub.stop_peer(role="coordinator", peer_id="pid:61001", sessions=sessions)
        with pytest.raises(PeerValidationError):
            await hub.stop_peer(role="admin", peer_id="pid:999999", sessions=sessions)

        await hub.start_peer(role="coordinator", peer_id="session:lifeos-ops", sessions=sessions)
        await hub.abort_peer(role="coordinator", peer_id="session:lifeos-ops", sessions=sessions)
        await hub.stop_peer(role="coordinator", peer_id="session:lifeos-ops", sessions=sessions)

        sig_abort = await hub.abort_peer(role="admin", peer_id="pid:61001", sessions=sessions)
        assert sig_abort["signal"] == "SIGINT"
        sig_pulse = await hub.stop_peer(role="admin", peer_id="pulse", sessions=sessions)
        assert sig_pulse["peer_id"] == "pulse"
        assert sig_pulse["signal"] == "SIGTERM"
        assert signaled == [(61001, int(signal.SIGINT)), (77001, int(signal.SIGTERM))]

        # OmpMeshPusher delegates cleanly to persistent hub when supplied
        pusher = OmpMeshPusher(daemon_dir, mesh_hub=hub)
        push_rcpt = await pusher.send_to_pid(61001, body="pushed via hub")
        assert push_rcpt is not None
        assert push_rcpt["outcome"] == "delivered"
        assert any(f.get("t") == "send" and f.get("body") == "pushed via hub" for f in received)
    finally:
        await hub.stop()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_gateway_mcp_bridge_routes_capabilities_peers_and_spoof_rejection(
    tmp_path: Path,
) -> None:
    daemon_dir = tmp_path / "daemon"
    sessions = _FakeSessionManager()
    bridge = _FakeDesktopBridge()
    ctx = _FakeGatewayContext(daemon_dir=daemon_dir, sessions=sessions, desktop_bridge=bridge)
    hub = GatewayMeshHub(daemon_dir, host_process_scanner=lambda: asyncio.sleep(0, result=[]))
    app = _build_test_app(ctx, mesh_hub=hub)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://gateway",
    ) as client:
        # Unset role or spoofed X-MyPAI-Peers-Role: admin MUST fail closed to 'limited'
        resp_spoof = await client.get(
            "/v1/mcp/capabilities",
            headers={
                "Authorization": "Bearer tok-unset",
                "X-MyPAI-Peers-Role": "admin",
            },
        )
        assert resp_spoof.status_code == 200
        data_spoof = resp_spoof.json()
        assert data_spoof["role"] == "limited"
        assert "gateway_system_upgrade" not in data_spoof["tools"]
        assert "dagu_execute" not in data_spoof["tools"]

        # Admin token returns all 35 tools
        resp_admin = await client.get(
            "/v1/mcp/capabilities",
            headers={"Authorization": "Bearer tok-admin"},
        )
        assert resp_admin.status_code == 200
        assert set(resp_admin.json()["tools"]) == set(ALL_UNIFIED_MCP_TOOLS)

        # Admin token with ephemeral=1 strips workflow, peer, board, desktop, privileged, system
        resp_eph = await client.get(
            "/v1/mcp/capabilities?ephemeral=1",
            headers={"Authorization": "Bearer tok-admin"},
        )
        assert resp_eph.status_code == 200
        eph_data = resp_eph.json()
        assert eph_data["ephemeral"] is True
        assert "dagu_read" not in eph_data["tools"]
        assert "start_peer" not in eph_data["tools"]
        assert "gateway_system_upgrade" not in eph_data["tools"]
        assert "principal_inform" in eph_data["tools"]
        assert "transcribe_audio" in eph_data["tools"]

        # /v1/peers/* routes enforce request.state.caller_role strictly
        pol = await client.get(
            "/v1/peers/policy",
            headers={"Authorization": "Bearer tok-coordinator", "X-MyPAI-Peers-Role": "admin"},
        )
        assert pol.status_code == 200
        assert pol.json()["role"] == "coordinator"
        assert pol.json()["can_signal_external"] is False

        lst = await client.get("/v1/peers", headers={"Authorization": "Bearer tok-coordinator"})
        assert lst.status_code == 200
        assert any(a["id"] == "session:lifeos-ops" for a in lst.json()["agents"])

        # Peer send (sync 200 & async 202)
        send_ok = await client.post(
            "/v1/peers/send",
            headers={"Authorization": "Bearer tok-peer"},
            json={"target": "session:lifeos-ops", "message": "hello"},
        )
        assert send_ok.status_code == 200
        assert send_ok.json()["text"] == "Reply: hello"

        send_async = await client.post(
            "/v1/peers/send",
            headers={"Authorization": "Bearer tok-peer"},
            json={"target": "session:lifeos-ops", "message": "bg", "wait_reply": False},
        )
        assert send_async.status_code == 202
        assert send_async.json()["status"] == "running"

        # Ephemeral header blocks peer mutations even for admin token
        send_eph = await client.post(
            "/v1/peers/send",
            headers={"Authorization": "Bearer tok-admin", "X-MyPAI-Ephemeral": "1"},
            json={"target": "session:lifeos-ops", "message": "nope"},
        )
        assert send_eph.status_code == 403

        # Inbox session turns
        turns = await client.get(
            "/v1/peers/inbox",
            params={"peer_id": "session:lifeos-ops", "limit": "5"},
            headers={"Authorization": "Bearer tok-peer"},
        )
        assert turns.status_code == 200
        assert len(turns.json()["turns"]) == 2

        single_turn = await client.get(
            "/v1/peers/inbox",
            params={"peer_id": "session:lifeos-ops", "turn_id": "TN-01"},
            headers={"Authorization": "Bearer tok-peer"},
        )
        assert single_turn.status_code == 200
        assert single_turn.json()["turn"]["text"] == "PIM synced"

        # start/abort/stop denied for peer, allowed for coordinator
        assert (
            await client.post(
                "/v1/peers/start",
                headers={"Authorization": "Bearer tok-peer"},
                json={"peer_id": "session:lifeos-ops"},
            )
        ).status_code == 403
        assert (
            await client.post(
                "/v1/peers/start",
                headers={"Authorization": "Bearer tok-coordinator"},
                json={"peer_id": "session:lifeos-ops"},
            )
        ).status_code == 200
        assert (
            await client.post(
                "/v1/peers/abort",
                headers={"Authorization": "Bearer tok-coordinator"},
                json={"peer_id": "session:lifeos-ops"},
            )
        ).status_code == 200
        assert (
            await client.post(
                "/v1/peers/stop",
                headers={"Authorization": "Bearer tok-coordinator"},
                json={"peer_id": "session:lifeos-ops"},
            )
        ).status_code == 200


@pytest.mark.asyncio
async def test_gateway_media_xberg_desktop_sound_and_mpris_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    media_out = tmp_path / "out"
    media_out.mkdir()
    audio_file = media_out / "voice.wav"
    audio_file.write_bytes(b"RIFF....WAVEfmt ")
    doc_file = media_out / "report.pdf"
    doc_file.write_bytes(b"%PDF-1.4 sample")

    # Fake executable xberg binary
    fake_xberg = tmp_path / "xberg"
    fake_xberg.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "print(json.dumps({'result': {'content': 'Extracted PDF text', 'mime_type': 'application/pdf', 'tables': [], 'metadata': {'pages': 1}}, 'extraction_time_ms': 12}))\n",
        encoding="utf-8",
    )
    fake_xberg.chmod(fake_xberg.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("XBERG_BIN", str(fake_xberg))

    def router_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/models":
            return httpx.Response(
                200,
                json={"data": [{"id": "stt"}, {"id": "tts"}, {"id": "embedding"}, {"id": "image"}]},
            )
        if req.url.path == "/v1/audio/transcriptions":
            return httpx.Response(
                200, json={"text": "hello gateway stt", "language": "en", "duration": 1.5}
            )
        if req.url.path == "/v1/audio/speech":
            return httpx.Response(200, content=b"RIFF_SYNTH_WAV")
        if req.url.path == "/v1/embeddings":
            return httpx.Response(
                200, json={"model": "embedding", "data": [{"index": 0, "embedding": [0.1, 0.2]}]}
            )
        if req.url.path == "/v1/images/generations":
            b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")
            return httpx.Response(200, json={"data": [{"b64_json": b64}]})
        return httpx.Response(404)

    media_client = LocalMediaClient(
        base_url="http://mock-router:21080/v1",
        output_dir=tmp_path / "out",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(router_handler)),
    )
    bridge = _FakeDesktopBridge()
    ctx = _FakeGatewayContext(daemon_dir=tmp_path / "daemon", desktop_bridge=bridge)
    app = _build_test_app(ctx, media_client=media_client)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://gateway",
    ) as client:
        # Media routes are available even to limited callers
        models = await client.get(
            "/v1/media/models", headers={"Authorization": "Bearer tok-limited"}
        )
        assert models.status_code == 200
        assert models.json()["models"] == ["stt", "tts", "embedding", "image"]

        # STT via JSON audio_path
        stt = await client.post(
            "/v1/media/stt",
            headers={"Authorization": "Bearer tok-limited"},
            json={"audio_path": str(audio_file), "language": "en"},
        )
        assert stt.status_code == 200
        assert stt.json()["text"] == "hello gateway stt"

        # STT via JSON base64
        stt_b64 = await client.post(
            "/v1/media/stt",
            headers={"Authorization": "Bearer tok-limited"},
            json={
                "audio_b64": base64.b64encode(b"RIFF....WAVEfmt ").decode("ascii"),
                "filename": "clip.wav",
            },
        )
        assert stt_b64.status_code == 200
        assert stt_b64.json()["text"] == "hello gateway stt"

        # STT via multipart upload
        stt_mp = await client.post(
            "/v1/media/stt",
            headers={"Authorization": "Bearer tok-limited"},
            files={"file": ("clip.wav", b"RIFF....WAVEfmt ", "audio/wav")},
            data={"model": "stt"},
        )
        assert stt_mp.status_code == 200
        assert stt_mp.json()["text"] == "hello gateway stt"

        # TTS
        tts = await client.post(
            "/v1/media/tts",
            headers={"Authorization": "Bearer tok-limited"},
            json={"text": "Hello", "voice": "af_heart", "response_format": "wav"},
        )
        assert tts.status_code == 200
        assert Path(tts.json()["output_path"]).read_bytes() == b"RIFF_SYNTH_WAV"

        # Embedding
        emb = await client.post(
            "/v1/media/embedding",
            headers={"Authorization": "Bearer tok-limited"},
            json={"texts": ["hello"], "query_prefix": True},
        )
        assert emb.status_code == 200
        assert emb.json()["dimensions"] == 2

        # Image
        img = await client.post(
            "/v1/media/image",
            headers={"Authorization": "Bearer tok-limited"},
            json={"prompt": "minimal icon", "size": "512x512", "n": 1},
        )
        assert img.status_code == 200
        assert len(img.json()["files"]) == 1

        # xberg document extraction
        doc = await client.post(
            "/v1/media/extract-document",
            headers={"Authorization": "Bearer tok-limited"},
            json={"document_path": str(doc_file), "content_format": "markdown"},
        )
        assert doc.status_code == 200
        assert doc.json()["text"] == "Extracted PDF text"

        # Desktop sound & MPRIS require coordinator/admin and non-ephemeral
        assert (
            await client.post(
                "/v1/media/desktop-sound",
                headers={"Authorization": "Bearer tok-peer"},
                json={"sound": "complete"},
            )
        ).status_code == 403
        assert (
            await client.post(
                "/v1/media/mpris",
                headers={"Authorization": "Bearer tok-limited"},
                json={"action": "play_pause"},
            )
        ).status_code == 403
        assert (
            await client.post(
                "/v1/media/mpris",
                headers={"Authorization": "Bearer tok-admin", "X-MyPAI-Ephemeral": "1"},
                json={"action": "play_pause"},
            )
        ).status_code == 403

        snd = await client.post(
            "/v1/media/desktop-sound",
            headers={"Authorization": "Bearer tok-coordinator"},
            json={"sound": "complete", "volume": 0.75},
        )
        assert snd.status_code == 200
        assert snd.json()["played"] == "complete"
        assert bridge.sound_calls[-1] == {"sound": "complete", "file_path": None, "volume": 0.75}

        mpris = await client.post(
            "/v1/media/mpris",
            headers={"Authorization": "Bearer tok-coordinator"},
            json={"action": "play_pause", "player": "spotify"},
        )
        assert mpris.status_code == 200
        assert mpris.json()["action"] == "play_pause"
        assert bridge.mpris_calls[-1] == {"action": "play_pause", "player": "spotify"}

        # Invalid MPRIS action rejected with 422
        bad_mpris = await client.post(
            "/v1/media/mpris",
            headers={"Authorization": "Bearer tok-admin"},
            json={"action": "rm_rf"},
        )
        assert bad_mpris.status_code == 422

        # Offline bridge returns 503 cleanly
        bridge.offline = True
        off = await client.post(
            "/v1/media/desktop-sound",
            headers={"Authorization": "Bearer tok-admin"},
            json={"sound": "alert"},
        )
        assert off.status_code == 503


@pytest.mark.asyncio
async def test_peers_list_serializes_datetime_from_turn_telemetry(tmp_path: Path) -> None:
    """GET /v1/peers normalizes datetime objects returned by db.list_turn_telemetry."""

    class _DatetimeTelemetryDb:
        async def list_turn_telemetry(
            self, *, source: str | None = None, limit: int = 20
        ) -> list[dict[str, Any]]:
            return [
                {
                    "call_id": "CL-01a2bb00-0000-7000-8000-000000000001",
                    "source": source or "agy:interactive",
                    "status": "running",
                    "model": "gemini-4-neon-high",
                    "started_at": datetime(2026, 12, 28, 2, 45, 0, tzinfo=timezone.utc),
                    "finished_at": datetime(2026, 12, 28, 2, 46, 0, tzinfo=timezone.utc),
                }
            ]

    ctx = _FakeGatewayContext(daemon_dir=tmp_path / "daemon", sessions=_FakeSessionManager())
    ctx.db = cast(Any, _DatetimeTelemetryDb())
    hub = GatewayMeshHub(
        tmp_path / "daemon",
        home_dir=tmp_path,
        host_process_scanner=lambda: asyncio.sleep(0, result=[]),
        pulse_health_fn=lambda: asyncio.sleep(0, result={"reachable": False}),
    )
    app = _build_test_app(ctx, mesh_hub=hub)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        resp = await client.get("/v1/peers", headers={"Authorization": "Bearer tok-admin"})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert isinstance(data.get("agents"), list)
        gui_agents = [a for a in data["agents"] if a.get("type") == "interactive-gui"]
        assert gui_agents
        assert isinstance(gui_agents[0].get("created_at"), str)
