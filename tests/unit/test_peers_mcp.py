"""Multi-perspective pipeline unit tests for peers-mcp (live conversational peers only).

Covers:
1. Attack-surface reduction: exact 7 tools, zero spawn_peer/run_once/dagu:*/workers.py/legacy_type.
2. 4-tier monotonic role policy (limited | peer | coordinator | admin, ~/agent-shared vs ~/agent-private).
3. Live daemon.sock mesh visibility, steering, receipts, wait_reply, child reply correlation, and disconnect recovery.
4. Gateway named sessions (`session:*`): list_peers dedup, start/send/202/read_inbox/abort/stop, path-traversal guard.
5. Host process visibility & admin-only external PID signaling guard.
6. Inline JSON Example coverage across all 4 MCP servers.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mypai.mcp.peers import (
    OmpMeshClient,
    PeersPolicy,
    create_server,
    parse_args,
)


def _tool_data(result: Any) -> dict[str, Any]:
    if getattr(result, "structured_content", None) is not None:
        return dict(result.structured_content)
    return dict(json.loads(result.content[0].text))


async def _start_mock_daemon_sock(
    daemon_dir: Path,
    *,
    token: str = "test-mesh-token",
    initial_peers: list[dict[str, Any]],
    auto_reply: str | None = "Ack from lifeos peer",
) -> tuple[asyncio.AbstractServer, list[dict[str, Any]]]:
    """Start a real Unix socket server speaking omp's daemon.sock v1 + agents/room v3."""
    daemon_dir.mkdir(parents=True, exist_ok=True)
    (daemon_dir / "token").write_text(token + "\n", encoding="utf-8")
    sock_path = daemon_dir / "daemon.sock"
    received: list[dict[str, Any]] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            hello = json.loads((await reader.readline()).decode("utf-8"))
            assert hello["token"] == token
            welcome = {
                "v": 1,
                "daemon": {"pid": 99999, "build": "19.4.3-test", "startedAt": 1},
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
                            "id": "reply-1",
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
    return server, received


@pytest.mark.asyncio
async def test_peers_attack_surface_exact_seven_tools_and_deletions(tmp_path: Path) -> None:
    """Verify workers.py, spawn_peer, run_once, dagu:*, and legacy_type are deleted."""
    import mypai.mcp.peers as peers_pkg

    peers_dir = Path(peers_pkg.__file__).resolve().parent
    assert not (peers_dir / "workers.py").exists()
    for removed in (
        "ManagedPeerManager",
        "ManagedWorker",
        "DAGU_ADDR_RE",
        "_query_running_dagu_llm_calls_async",
        "_detect_llm_harness",
        "parse_omp_json_stdout",
        "parse_agy_stream_json_stdout",
    ):
        assert not hasattr(peers_pkg, removed), f"peers package still exposes deleted {removed}"

    srv = create_server(
        policy=PeersPolicy.load(role="admin", home_dir=tmp_path, environ={}),
        mesh=OmpMeshClient(daemon_dir=tmp_path / "no-daemon"),
    )
    tool_names = {t.name for t in await srv.list_tools()}
    assert tool_names == {
        "peers_policy",
        "list_peers",
        "send_peer",
        "read_inbox",
        "start_peer",
        "abort_peer",
        "stop_peer",
    }
    assert "spawn_peer" not in tool_names
    assert "run_once" not in tool_names

    # dagu:* targets must be rejected on stop_peer and send_peer
    with pytest.raises(Exception, match="Cannot signal 'dagu:brief/run-1'"):
        await srv.call_tool("stop_peer", {"peer_id": "dagu:brief/run-1"})
    with pytest.raises(Exception, match="Unknown peer target"):
        await srv.call_tool("send_peer", {"target": "dagu:brief/run-1", "message": "hi"})


def test_policy_monotonic_role_ladder_and_parse_args(tmp_path: Path) -> None:
    home = tmp_path / "home"
    shared_dir = home / "agent-shared" / "research"
    private_dir = home / "agent-private" / "lifeos"
    for d in (shared_dir, private_dir):
        d.mkdir(parents=True)

    # Default (no role, empty env) and invalid/legacy PEERS_ROLE values default to limited
    for p_default in (
        PeersPolicy.load(home_dir=home, environ={}),
        PeersPolicy.load(home_dir=home, environ={"PEERS_ROLE": ""}),
        PeersPolicy.load(home_dir=home, environ={"PEERS_ROLE": "normal"}),
        PeersPolicy.load(home_dir=home, environ={"PEERS_ROLE": "unknown"}),
    ):
        assert p_default.role == "limited"
        assert p_default.is_lifeos_allowed() is False
        assert p_default.can_manage_gateway_sessions() is False
        assert p_default.can_signal_external() is False
        assert p_default.can_message_cwd(str(shared_dir)) is True
        assert p_default.can_message_cwd(str(private_dir)) is False
        assert p_default.can_message_cwd(None) is True
        with pytest.raises(ToolError, match="blocked for role 'limited'"):
            p_default.check_peer_target_cwd(str(private_dir))

    # Peer role: allows ~/agent-private messaging, cannot manage gateway sessions or signal external peers
    p_peer = PeersPolicy.load(role="peer", home_dir=home, environ={})
    assert p_peer.role == "peer"
    assert p_peer.is_lifeos_allowed() is True
    assert p_peer.can_manage_gateway_sessions() is False
    assert p_peer.can_signal_external() is False
    assert p_peer.can_message_cwd(str(private_dir)) is True
    p_peer.check_peer_target_cwd(str(private_dir))

    # Coordinator role: allows ~/agent-private + gateway sessions, no raw os.kill on terminals
    p_coord = PeersPolicy.load(role="coordinator", home_dir=home, environ={})
    assert p_coord.role == "coordinator"
    assert p_coord.is_lifeos_allowed() is True
    assert p_coord.can_manage_gateway_sessions() is True
    assert p_coord.can_signal_external() is False
    p_coord.check_peer_target_cwd(str(private_dir))

    # Admin role: full access including external peer signaling
    p_admin = PeersPolicy.load(role="admin", home_dir=home, environ={})
    assert p_admin.role == "admin"
    assert p_admin.is_lifeos_allowed() is True
    assert p_admin.can_manage_gateway_sessions() is True
    assert p_admin.can_signal_external() is True
    p_admin.check_peer_target_cwd(str(private_dir))

    # PEERS_ROLE env var & explicit role precedence
    assert PeersPolicy.load(home_dir=home, environ={"PEERS_ROLE": " Peer "}).role == "peer"
    assert (
        PeersPolicy.load(home_dir=home, environ={"PEERS_ROLE": "coordinator"}).role == "coordinator"
    )
    assert PeersPolicy.load(home_dir=home, environ={"PEERS_ROLE": "admin"}).role == "admin"
    assert (
        PeersPolicy.load(role="limited", home_dir=home, environ={"PEERS_ROLE": "admin"}).role
        == "limited"
    )

    # CLI argument parsing: 4 valid tiers, default None (-> limited), rejects removed flags
    assert parse_args([]).role is None
    for valid_role in ("limited", "peer", "coordinator", "admin"):
        assert parse_args(["--role", valid_role]).role == valid_role
    for bad_argv in (
        ["--role", "normal"],
        ["--scope", "local"],
        ["--scope", "sanitized"],
        ["--allow-lifeos-delegate"],
        ["--dagu-url", "http://127.0.0.1:22080/dagu"],
    ):
        with pytest.raises(SystemExit):
            parse_args(bad_argv)


@pytest.mark.asyncio
async def test_pipeline_daemon_mesh_sanitized_and_local_perspectives(tmp_path: Path) -> None:
    home = tmp_path / "home"
    lifeos_dir = home / "agent-private" / "lifeos"
    shared_dir = home / "agent-shared" / "code" / "mypai"
    lifeos_dir.mkdir(parents=True)
    shared_dir.mkdir(parents=True)

    daemon_dir = tmp_path / "daemon"
    initial_peers = [
        {
            "pid": 42001,
            "project": str(lifeos_dir),
            "cwd": str(lifeos_dir),
            "sessionId": "sid-lifeos-1",
            "status": "idle",
            "agents": [],
            "title": "lifeos",
        },
        {
            "pid": 42002,
            "project": str(shared_dir),
            "cwd": str(shared_dir),
            "sessionId": "sid-omp-2",
            "status": "running",
            "agents": [],
            "title": "mypai-coding",
        },
    ]
    unix_srv, received = await _start_mock_daemon_sock(daemon_dir, initial_peers=initial_peers)
    mesh_san: OmpMeshClient | None = None
    mesh_loc: OmpMeshClient | None = None

    try:
        # Perspective 1: Default limited role
        policy_lim = PeersPolicy.load(home_dir=home, environ={})
        mesh_san = OmpMeshClient(daemon_dir=daemon_dir, title="antigravity-bridge", my_pid=50001)
        srv_san = create_server(policy=policy_lim, mesh=mesh_san)

        listed = _tool_data(await srv_san.call_tool("list_peers", {}))
        assert 42001 in mesh_san.peers and 42002 in mesh_san.peers
        for agent in listed["agents"]:
            assert "legacy_type" not in agent.get("meta", {})

        # Messaging lifeos peer is blocked for limited role
        with pytest.raises(Exception, match="blocked for role 'limited'"):
            await srv_san.call_tool("send_peer", {"target": "pid:42001", "message": "hello lifeos"})

        # Messaging shared coding omp peer succeeds with receipt + live reply
        res_coding = await mesh_san.send(
            to_pid=42002, body="status?", wait_reply=True, timeout_s=5.0
        )
        assert res_coding["receipt"]["outcome"] == "delivered"
        assert res_coding["reply"]["body"] == "Ack from lifeos peer: status?"
        await asyncio.sleep(0.02)
        assert any(m.get("t") == "receipt" and m.get("id") == "reply-1" for m in received)

        # Limited role cannot abort or stop external terminal PIDs
        with pytest.raises(Exception, match="cannot signal external"):
            await srv_san.call_tool("abort_peer", {"peer_id": "pid:42001"})
        with pytest.raises(Exception, match="cannot signal external"):
            await srv_san.call_tool("stop_peer", {"peer_id": "pid:42001"})

        await mesh_san.close()
        mesh_san = None

        # Perspective 2: Peer role -> lifeos peer
        policy_loc = PeersPolicy.load(role="peer", home_dir=home, environ={})
        mesh_loc = OmpMeshClient(daemon_dir=daemon_dir, title="omp-peers", my_pid=50002)
        await mesh_loc.ensure_connected()
        policy_loc.check_peer_target_cwd(mesh_loc.peers[42001]["cwd"])
        res_lifeos = await mesh_loc.send(
            to_pid=42001, body="check pulse", wait_reply=True, timeout_s=5.0
        )
        assert res_lifeos["receipt"]["outcome"] == "delivered"
        assert res_lifeos["reply"]["body"] == "Ack from lifeos peer: check pulse"
        await mesh_loc.close()
        mesh_loc = None
    finally:
        if mesh_san is not None:
            await mesh_san.close()
        if mesh_loc is not None:
            await mesh_loc.close()
        unix_srv.close()
        await asyncio.wait_for(unix_srv.wait_closed(), timeout=2.0)


@pytest.mark.asyncio
async def test_list_peers_unified_schema_roles_and_session_routing(tmp_path: Path) -> None:
    home = tmp_path / "home"
    lifeos_dir = home / "agent-private" / "lifeos"
    shared_dir = home / "agent-shared" / "code" / "mypai"
    lifeos_dir.mkdir(parents=True)
    shared_dir.mkdir(parents=True)

    daemon_dir = tmp_path / "daemon"
    initial_peers = [
        {
            "pid": 60001,
            "project": str(lifeos_dir),
            "cwd": str(lifeos_dir),
            "status": "idle",
            "lastActivity": 1796500000000,
            "agents": [],
            "title": "lifeos-terminal",
        },
        {
            "pid": 60002,
            "project": str(shared_dir),
            "cwd": str(shared_dir),
            "status": "running",
            "lastActivity": 1796500001000,
            "agents": [],
            "title": "coding-terminal",
        },
        {
            # Duplicate PID already owned by gateway session principal-chat -> deduplicated
            "pid": 60003,
            "project": str(lifeos_dir),
            "cwd": str(lifeos_dir),
            "status": "idle",
            "lastActivity": 1796500002000,
            "agents": [],
            "title": "principal-chat",
        },
    ]
    unix_srv, _ = await _start_mock_daemon_sock(daemon_dir, initial_peers=initial_peers)

    def gw_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("authorization") == "Bearer gw-tok"
        if req.method == "GET" and req.url.path == "/v1/sessions":
            return httpx.Response(
                200,
                json={
                    "sessions": [
                        {
                            "name": "principal-chat",
                            "kind": "chat",
                            "enabled": True,
                            "state": "active",
                            "busy": False,
                            "pid": 60003,
                            "cwd": str(lifeos_dir),
                            "peers_role": "coordinator",
                            "started_at": "2026-12-07T18:00:00Z",
                            "turn_count": 3,
                        }
                    ]
                },
            )
        if req.method == "POST" and req.url.path == "/v1/sessions/principal-chat/start":
            return httpx.Response(
                200, json={"name": "principal-chat", "state": "active", "active": True}
            )
        if req.method == "POST" and req.url.path == "/v1/sessions/principal-chat/send":
            return httpx.Response(
                200, json={"name": "principal-chat", "status": "completed", "text": "gw-ok"}
            )
        if req.method == "POST" and req.url.path == "/v1/sessions/principal-chat/abort":
            return httpx.Response(200, json={"name": "principal-chat", "aborted": True})
        if req.method == "POST" and req.url.path == "/v1/sessions/principal-chat/stop":
            return httpx.Response(
                200, json={"name": "principal-chat", "closed": True, "state": "idle"}
            )
        return httpx.Response(404)

    def pulse_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "ok", "uptime": 120})

    try:
        # 1. Limited (default): sees live peers + gateway sessions, can only send to shared coding terminal
        mesh_lim = OmpMeshClient(daemon_dir=daemon_dir, title="lim", my_pid=61001)
        srv_lim = create_server(
            policy=PeersPolicy.load(home_dir=home, environ={}),
            mesh=mesh_lim,
            gateway_token="gw-tok",
            gateway_transport=httpx.MockTransport(gw_handler),
            pulse_transport=httpx.MockTransport(pulse_handler),
        )
        pol = _tool_data(await srv_lim.call_tool("peers_policy", {}))
        assert "managed_workers" not in pol
        assert pol["role"] == "limited"
        assert pol["can_talk_to_lifeos"] is False
        assert pol["can_manage_gateway_sessions"] is False
        assert pol["can_signal_external"] is False

        listed_lim = _tool_data(await srv_lim.call_tool("list_peers", {}))
        assert listed_lim["caller"]["role"] == "limited"
        assert listed_lim["caller"]["can_talk_to_lifeos"] is False
        by_id = {a["id"]: a for a in listed_lim["agents"]}
        assert not any(k.startswith("dagu:") for k in by_id)
        for agent in listed_lim["agents"]:
            assert "legacy_type" not in agent.get("meta", {})
        assert "pid:60003" not in by_id  # deduplicated into session:principal-chat
        assert by_id["session:principal-chat"]["type"] == "headless-harness"
        assert by_id["session:principal-chat"]["llm"] == "local"
        assert by_id["session:principal-chat"]["source"] == "60003/omp"
        assert by_id["session:principal-chat"]["meta"]["mesh_registered"] is True
        assert by_id["session:principal-chat"]["actions"] == []
        assert by_id["pid:60001"]["type"] == "interactive-terminal"
        assert by_id["pid:60001"]["source"] == "60001/omp"
        assert by_id["pid:60001"]["llm"] == "local"
        assert by_id["pid:60001"]["meta"]["is_lifeos"] is True
        assert by_id["pid:60001"]["actions"] == []
        assert by_id["pid:60002"]["actions"] == ["send"]
        assert by_id["pulse"]["status"] == "active"
        with pytest.raises(Exception, match="Requires --role=peer, coordinator, or admin"):
            await srv_lim.call_tool(
                "send_peer", {"target": "session:principal-chat", "message": "hello"}
            )
        with pytest.raises(Exception, match="requires --role=coordinator or --role=admin"):
            await srv_lim.call_tool("start_peer", {"peer_id": "session:principal-chat"})
        with pytest.raises(Exception, match="requires --role=coordinator or --role=admin"):
            await srv_lim.call_tool("stop_peer", {"peer_id": "session:principal-chat"})
        await mesh_lim.close()

        # 2. Peer: can message lifeos terminals & gateway sessions, cannot manage lifecycle
        mesh_peer = OmpMeshClient(daemon_dir=daemon_dir, title="peer", my_pid=61004)
        srv_peer = create_server(
            policy=PeersPolicy.load(role="peer", home_dir=home, environ={}),
            mesh=mesh_peer,
            gateway_token="gw-tok",
            gateway_transport=httpx.MockTransport(gw_handler),
            pulse_transport=httpx.MockTransport(pulse_handler),
        )
        listed_peer = _tool_data(await srv_peer.call_tool("list_peers", {}))
        by_id_p = {a["id"]: a for a in listed_peer["agents"]}
        assert by_id_p["session:principal-chat"]["actions"] == ["send"]
        assert by_id_p["pid:60001"]["actions"] == ["send"]
        assert by_id_p["pid:60002"]["actions"] == ["send"]

        sent_peer = _tool_data(
            await srv_peer.call_tool(
                "send_peer", {"target": "session:principal-chat", "message": "hello"}
            )
        )
        assert sent_peer["text"] == "gw-ok"
        with pytest.raises(Exception, match="requires --role=coordinator or --role=admin"):
            await srv_peer.call_tool("start_peer", {"peer_id": "session:principal-chat"})
        with pytest.raises(Exception, match="requires --role=coordinator or --role=admin"):
            await srv_peer.call_tool("stop_peer", {"peer_id": "session:principal-chat"})
        with pytest.raises(Exception, match="cannot signal external"):
            await srv_peer.call_tool("stop_peer", {"peer_id": "pid:60001"})
        await mesh_peer.close()

        # 3. Coordinator: manages gateway sessions, cannot os.kill terminals
        mesh_coord = OmpMeshClient(daemon_dir=daemon_dir, title="coord", my_pid=61002)
        srv_coord = create_server(
            policy=PeersPolicy.load(role="coordinator", home_dir=home, environ={}),
            mesh=mesh_coord,
            gateway_token="gw-tok",
            gateway_transport=httpx.MockTransport(gw_handler),
            pulse_transport=httpx.MockTransport(pulse_handler),
        )
        listed_coord = _tool_data(await srv_coord.call_tool("list_peers", {}))
        by_id_c = {a["id"]: a for a in listed_coord["agents"]}
        assert set(by_id_c["session:principal-chat"]["actions"]) == {
            "start",
            "stop",
            "abort",
            "send",
        }
        assert by_id_c["pid:60001"]["actions"] == ["send"]

        assert (
            _tool_data(
                await srv_coord.call_tool("start_peer", {"peer_id": "session:principal-chat"})
            )["active"]
            is True
        )
        assert (
            _tool_data(
                await srv_coord.call_tool(
                    "send_peer", {"target": "session:principal-chat", "message": "hello"}
                )
            )["text"]
            == "gw-ok"
        )
        assert (
            _tool_data(
                await srv_coord.call_tool("abort_peer", {"peer_id": "session:principal-chat"})
            )["aborted"]
            is True
        )
        assert (
            _tool_data(
                await srv_coord.call_tool("stop_peer", {"peer_id": "session:principal-chat"})
            )["closed"]
            is True
        )
        with pytest.raises(Exception, match="cannot signal external"):
            await srv_coord.call_tool("stop_peer", {"peer_id": "pid:60001"})
        await mesh_coord.close()

        # 4. Admin: full access including abort/stop actions on external terminals
        mesh_admin = OmpMeshClient(daemon_dir=daemon_dir, title="admin", my_pid=61003)
        srv_admin = create_server(
            policy=PeersPolicy.load(role="admin", home_dir=home, environ={}),
            mesh=mesh_admin,
            gateway_token="gw-tok",
            gateway_transport=httpx.MockTransport(gw_handler),
            pulse_transport=httpx.MockTransport(pulse_handler),
        )
        listed_admin = _tool_data(await srv_admin.call_tool("list_peers", {}))
        by_id_a = {a["id"]: a for a in listed_admin["agents"]}
        assert by_id_a["pid:60001"]["actions"] == ["send", "abort", "stop"]
        assert by_id_a["pid:60002"]["actions"] == ["send", "abort", "stop"]
        assert set(by_id_a["session:principal-chat"]["actions"]) == {
            "start",
            "stop",
            "abort",
            "send",
        }
        await mesh_admin.close()
    finally:
        unix_srv.close()
        await asyncio.wait_for(unix_srv.wait_closed(), timeout=2.0)


@pytest.mark.asyncio
async def test_all_mcp_servers_expose_inline_json_examples(tmp_path: Path) -> None:
    from mypai.mcp.local_tools import create_server as create_local_tools_server
    from mypai.mcp.principal import PrincipalGatewayClient
    from mypai.mcp.principal import build_server as build_principal_server
    from mypai.mcp.workflow import DaguMcpProxy

    # 1. local-tools-mcp
    lt_srv = create_local_tools_server(output_dir=tmp_path)
    for tool in await lt_srv.list_tools():
        assert "Example:" in (tool.description or ""), f"Missing example on local-tools:{tool.name}"

    # 2. peers-mcp
    p_srv = create_server(
        policy=PeersPolicy.load(role="peer"),
        mesh=OmpMeshClient(daemon_dir=tmp_path / "no-daemon"),
    )
    for tool in await p_srv.list_tools():
        assert "Example:" in (tool.description or ""), f"Missing example on peers:{tool.name}"

    # 3. principal-mcp
    pr_srv = build_principal_server(PrincipalGatewayClient(base_url="http://127.0.0.1:22085"))
    for tool in await pr_srv.list_tools():
        assert "Example:" in (tool.description or ""), f"Missing example on principal:{tool.name}"

    # 4. workflow-mcp tools/list enrichment
    def _dagu_mcp_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "result": {
                    "tools": [
                        {"name": "dagu_read", "description": "Read Dagu state."},
                        {"name": "dagu_change", "description": "Change Dagu DAG."},
                        {"name": "dagu_execute", "description": "Execute Dagu DAG."},
                        {"name": "dagu_watch", "description": "Watch Dagu run."},
                    ]
                },
            },
        )

    proxy = DaguMcpProxy(
        "http://127.0.0.1:22080/mcp",
        client=httpx.Client(transport=httpx.MockTransport(_dagu_mcp_handler)),
    )
    out = proxy.forward_line(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
    assert len(out) == 1
    parsed = json.loads(out[0])
    for tool in parsed["result"]["tools"]:
        assert "Example:" in tool["description"], f"Missing example on workflow:{tool['name']}"


@pytest.mark.asyncio
async def test_limited_fail_closed_send_peer(tmp_path: Path) -> None:
    """limited role cannot message lifeos/outside/unknown peers."""
    home = tmp_path / "home"
    shared_dir = home / "agent-shared" / "proj"
    outside_dir = home / "outside"
    shared_dir.mkdir(parents=True)
    outside_dir.mkdir(parents=True)

    daemon_dir = tmp_path / "daemon"
    initial_peers = [
        {
            "pid": 71001,
            "project": str(shared_dir),
            "cwd": str(shared_dir),
            "status": "idle",
            "title": "lifeos-arbitrary",
        },
        {
            "pid": 71002,
            "project": str(outside_dir),
            "cwd": str(outside_dir),
            "status": "idle",
            "title": "outside-omp",
        },
        {
            "pid": 71003,
            "project": "",
            "cwd": "",
            "status": "idle",
            "title": "no-cwd-omp",
        },
        {
            "pid": 71004,
            "project": str(shared_dir),
            "cwd": str(shared_dir),
            "status": "idle",
            "title": "coding-omp",
        },
    ]
    unix_srv, _ = await _start_mock_daemon_sock(daemon_dir, initial_peers=initial_peers)
    mesh = OmpMeshClient(daemon_dir=daemon_dir, title="lim-test", my_pid=71999)
    try:
        policy = PeersPolicy.load(role="limited", home_dir=home, environ={})
        srv = create_server(policy=policy, mesh=mesh)

        listed = _tool_data(await srv.call_tool("list_peers", {}))
        by_id = {a["id"]: a for a in listed["agents"]}
        assert by_id["pid:71001"]["actions"] == []
        assert by_id["pid:71002"]["actions"] == []
        assert by_id["pid:71003"]["actions"] == []
        assert by_id["pid:71004"]["actions"] == ["send"]

        for target in ("pid:71001", "pid:71002", "pid:71003", "pid:99999"):
            with pytest.raises(Exception, match="blocked for role 'limited'"):
                await srv.call_tool("send_peer", {"target": target, "message": "hello"})
    finally:
        await mesh.close()
        unix_srv.close()
        await asyncio.wait_for(unix_srv.wait_closed(), timeout=2.0)


@pytest.mark.asyncio
async def test_stop_peer_pulse_and_unlisted_pid_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """stop_peer('pulse') resolves live PID and admin cannot signal unlisted PIDs."""
    import mypai.mcp.peers as peers_mod

    async def _fake_scan() -> list[dict[str, Any]]:
        return [{"pid": 54321, "kind": "pulse", "rss_mib": 42.0, "uptime": "01:00", "cwd": None}]

    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(peers_mod, "_scan_host_processes_async", _fake_scan)
    monkeypatch.setattr(peers_mod.os, "kill", lambda pid, sig: killed.append((pid, int(sig))))

    mesh_admin = OmpMeshClient(daemon_dir=tmp_path / "no-daemon")
    srv_admin = create_server(
        policy=PeersPolicy.load(role="admin", home_dir=tmp_path, environ={}),
        mesh=mesh_admin,
    )
    res = _tool_data(await srv_admin.call_tool("stop_peer", {"peer_id": "pulse"}))
    assert res["peer_id"] == "pulse"
    assert res["pid"] == 54321
    assert res["status"] == "signaled"
    assert res["signal"] == "SIGTERM"
    assert killed == [(54321, int(peers_mod.signal.SIGTERM))]

    # Unlisted PID is refused even for admin
    with pytest.raises(Exception, match="unlisted external PID"):
        await srv_admin.call_tool("stop_peer", {"peer_id": "pid:88888"})

    # Coordinator cannot stop pulse
    srv_coord = create_server(
        policy=PeersPolicy.load(role="coordinator", home_dir=tmp_path, environ={}),
        mesh=OmpMeshClient(daemon_dir=tmp_path / "no-daemon"),
    )
    with pytest.raises(Exception, match="requires --role=admin"):
        await srv_coord.call_tool("stop_peer", {"peer_id": "pulse"})


@pytest.mark.asyncio
async def test_malformed_session_ids_rejected(tmp_path: Path) -> None:
    """Path traversal and malformed session: IDs are rejected before HTTP dispatch."""
    http_calls: list[str] = []

    def _fail_handler(req: httpx.Request) -> httpx.Response:
        http_calls.append(str(req.url))
        return httpx.Response(200, json={"ok": True})

    srv = create_server(
        policy=PeersPolicy.load(role="coordinator", home_dir=tmp_path, environ={}),
        mesh=OmpMeshClient(daemon_dir=tmp_path / "no-daemon"),
        gateway_transport=httpx.MockTransport(_fail_handler),
    )

    for bad_session in ("session:.", "session:..", "session:foo/bar", "session:foo%2fbar"):
        with pytest.raises(Exception):
            await srv.call_tool("start_peer", {"peer_id": bad_session})
        with pytest.raises(Exception):
            await srv.call_tool("stop_peer", {"peer_id": bad_session})
        with pytest.raises(Exception):
            await srv.call_tool("send_peer", {"target": bad_session, "message": "hi"})

    assert http_calls == []


@pytest.mark.asyncio
async def test_mesh_disconnect_unblocks_reply_waiters(tmp_path: Path) -> None:
    """Dropping daemon.sock connection fails pending _reply_waiters immediately."""
    daemon_dir = tmp_path / "daemon"
    daemon_dir.mkdir(parents=True)
    (daemon_dir / "token").write_text("tok\n", encoding="utf-8")
    sock_path = daemon_dir / "daemon.sock"

    async def _drop_after_receipt(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            _ = await reader.readline()  # hello
            writer.write((json.dumps({"v": 1, "daemon": {"pid": 1}}) + "\n").encode("utf-8"))
            await writer.drain()
            req = json.loads((await reader.readline()).decode("utf-8"))  # attach
            writer.write((json.dumps({"id": req["id"], "ok": True}) + "\n").encode("utf-8"))
            await writer.drain()
            while True:
                raw = await reader.readline()
                if not raw:
                    break
                msg = json.loads(raw.decode("utf-8"))
                if msg.get("t") == "send":
                    receipt = {
                        "t": "receipt",
                        "id": msg["id"],
                        "receipt": {"to": msg["to"], "outcome": "delivered"},
                    }
                    writer.write((json.dumps(receipt) + "\n").encode("utf-8"))
                    await writer.drain()
                    break
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    unix_srv = await asyncio.start_unix_server(_drop_after_receipt, path=str(sock_path))
    mesh = OmpMeshClient(daemon_dir=daemon_dir, title="drop-test", my_pid=72001)
    try:
        with pytest.raises(RuntimeError, match="disconnected"):
            await asyncio.wait_for(
                mesh.send(to_pid=42002, body="hello", wait_reply=True, timeout_s=30.0),
                timeout=3.0,
            )
        assert mesh._reply_waiters == {}
    finally:
        await mesh.close()
        unix_srv.close()
        await asyncio.wait_for(unix_srv.wait_closed(), timeout=2.0)


def test_peers_package_split_and_shared_omp_mesh() -> None:
    """Verify peers-mcp delegates daemon.sock transport to mypai.omp_mesh with no workers module."""
    import mypai.mcp.peers as peers_pkg
    from mypai.mcp.peers import discovery, mesh, policy, server
    from mypai.omp_mesh import OmpMeshClient as SharedOmpMeshClient

    assert peers_pkg.__file__ is not None
    assert Path(peers_pkg.__file__).name == "__init__.py"
    assert issubclass(mesh.OmpMeshClient, SharedOmpMeshClient)
    assert peers_pkg.PeersPolicy is policy.PeersPolicy
    assert peers_pkg.OmpMeshClient is mesh.OmpMeshClient
    assert peers_pkg._build_unified_agents is discovery._build_unified_agents
    assert peers_pkg.create_server is server.create_server
    assert peers_pkg.main is server.main


@pytest.mark.asyncio
async def test_send_peer_session_timeout_seconds_sender_202_and_read_inbox(tmp_path: Path) -> None:
    """timeout_seconds key, X-MyPAI-Peer-Sender + sender, 202 Accepted, read_inbox turns."""
    captured: list[tuple[str, str, dict[str, str], dict[str, Any] | None]] = []
    turn_id = "TN-01960000-0000-7000-8000-000000001234"

    def gw_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8")) if req.content else None
        captured.append((req.method, str(req.url), dict(req.headers), body))
        if req.method == "POST" and req.url.path == "/v1/sessions/lifeos-ops/send":
            assert "timeout_s" not in (body or {})
            assert body is not None and body["timeout_seconds"] == 45
            assert body["sender"] == "77701/antigravity-bridge"
            assert req.headers.get("x-mypai-peer-sender") == "77701/antigravity-bridge"
            return httpx.Response(
                202,
                json={
                    "turn_id": turn_id,
                    "session": "lifeos-ops",
                    "name": "lifeos-ops",
                    "status": "running",
                    "mode": "prompt",
                    "sender": "77701/antigravity-bridge",
                    "text": "working...",
                    "partial_text": "working...",
                    "started_at": "2026-12-21T18:00:00Z",
                    "completed_at": None,
                },
            )
        if req.method == "GET" and req.url.path == f"/v1/sessions/lifeos-ops/turns/{turn_id}":
            return httpx.Response(
                200,
                json={
                    "turn_id": turn_id,
                    "session": "lifeos-ops",
                    "status": "completed",
                    "mode": "prompt",
                    "sender": "77701/antigravity-bridge",
                    "text": "Updated LIFEOS_CONFIG.toml cleanly.",
                    "error": None,
                    "started_at": "2026-12-21T18:00:00Z",
                    "completed_at": "2026-12-21T18:00:08Z",
                },
            )
        if req.method == "GET" and req.url.path == "/v1/sessions/lifeos-ops/turns":
            return httpx.Response(
                200,
                json={
                    "session": "lifeos-ops",
                    "turns": [
                        {
                            "turn_id": turn_id,
                            "session": "lifeos-ops",
                            "status": "completed",
                            "text": "Updated LIFEOS_CONFIG.toml cleanly.",
                        }
                    ],
                },
            )
        return httpx.Response(404)

    mesh = OmpMeshClient(
        daemon_dir=tmp_path / "no-daemon", title="antigravity-bridge", my_pid=77701
    )
    srv = create_server(
        policy=PeersPolicy.load(role="admin", home_dir=tmp_path, environ={}),
        mesh=mesh,
        gateway_token="gw-tok",
        gateway_transport=httpx.MockTransport(gw_handler),
    )

    accepted = _tool_data(
        await srv.call_tool(
            "send_peer",
            {
                "target": "session:lifeos-ops",
                "message": "Set followup_model = off",
                "mode": "prompt",
                "wait_reply": True,
                "timeout_s": 45,
            },
        )
    )
    assert accepted["status"] == "running"
    assert accepted["turn_id"] == turn_id
    assert accepted["session"] == "lifeos-ops"
    assert accepted["partial_text"] == "working..."

    one = _tool_data(
        await srv.call_tool(
            "read_inbox",
            {"peer_id": "session:lifeos-ops", "turn_id": turn_id},
        )
    )
    assert one["session"] == "lifeos-ops"
    assert one["turn"]["status"] == "completed"
    assert one["turn"]["text"] == "Updated LIFEOS_CONFIG.toml cleanly."
    assert len(one["messages"]) == 1

    listed = _tool_data(
        await srv.call_tool(
            "read_inbox",
            {"peer_id": "session:lifeos-ops", "limit": 5},
        )
    )
    assert listed["session"] == "lifeos-ops"
    assert len(listed["turns"]) == 1
    assert listed["turns"][0]["turn_id"] == turn_id

    # Non-session peer_id rejected on read_inbox
    with pytest.raises(Exception, match="read_inbox only supports"):
        await srv.call_tool("read_inbox", {"peer_id": "omp-rpc-1234"})

    # Path traversal in turn_id rejected before HTTP dispatch
    before_count = len(captured)
    with pytest.raises(Exception):
        await srv.call_tool(
            "read_inbox",
            {"peer_id": "session:lifeos-ops", "turn_id": "../other"},
        )
    assert len(captured) == before_count

    # Limited role cannot read gateway session turns
    srv_lim = create_server(
        policy=PeersPolicy.load(role="limited", home_dir=tmp_path, environ={}),
        mesh=OmpMeshClient(daemon_dir=tmp_path / "no-daemon", title="lim", my_pid=77702),
        gateway_token="gw-tok",
        gateway_transport=httpx.MockTransport(gw_handler),
    )
    with pytest.raises(Exception, match="blocked for role 'limited'"):
        await srv_lim.call_tool("read_inbox", {"peer_id": "session:lifeos-ops"})


@pytest.mark.asyncio
async def test_send_peer_correlates_child_omp_peers_reply(tmp_path: Path) -> None:
    """send_peer(target='pid:<N>', wait_reply=True) correlates child omp-peers replies inline."""
    home = tmp_path / "home"
    shared_dir = home / "agent-shared" / "code" / "mypai"
    shared_dir.mkdir(parents=True)
    daemon_dir = tmp_path / "daemon-child-pid"
    daemon_dir.mkdir(parents=True)
    (daemon_dir / "token").write_text("child-tok\n", encoding="utf-8")
    sock_path = daemon_dir / "daemon.sock"

    parent_pid = 61000
    child_pid = 61042

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readline()  # hello
            writer.write(
                (
                    json.dumps({"v": 1, "daemon": {"pid": 99999}, "caps": {"agents": 3}}) + "\n"
                ).encode("utf-8")
            )
            await writer.drain()
            req = json.loads((await reader.readline()).decode("utf-8"))
            writer.write((json.dumps({"id": req["id"], "ok": True}) + "\n").encode("utf-8"))
            writer.write(
                (
                    json.dumps(
                        {
                            "t": "roster",
                            "peers": [
                                {
                                    "pid": parent_pid,
                                    "project": str(shared_dir),
                                    "cwd": str(shared_dir),
                                    "title": "omp-terminal",
                                    "status": "idle",
                                    "agents": [],
                                },
                                {
                                    "pid": child_pid,
                                    "project": str(shared_dir),
                                    "cwd": str(shared_dir),
                                    "title": "omp-peers",
                                    "status": "idle",
                                    "agents": [],
                                },
                            ],
                        }
                    )
                    + "\n"
                ).encode("utf-8")
            )
            await writer.drain()

            while True:
                raw = await reader.readline()
                if not raw:
                    break
                msg = json.loads(raw.decode("utf-8"))
                if msg.get("t") == "send":
                    writer.write(
                        (
                            json.dumps(
                                {
                                    "t": "receipt",
                                    "id": msg["id"],
                                    "receipt": {"to": msg["to"], "outcome": "delivered"},
                                }
                            )
                            + "\n"
                        ).encode("utf-8")
                    )
                    writer.write(
                        (
                            json.dumps(
                                {
                                    "t": "deliver",
                                    "id": "child-reply-1",
                                    "fromPid": child_pid,
                                    "from": f"{child_pid}/omp-peers",
                                    "to": msg["from"],
                                    "body": f"child-ack:{msg['body']}",
                                }
                            )
                            + "\n"
                        ).encode("utf-8")
                    )
                    await writer.drain()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    unix_srv = await asyncio.start_unix_server(handle, path=str(sock_path))
    mesh = OmpMeshClient(
        daemon_dir=daemon_dir,
        title="antigravity-bridge",
        my_pid=62000,
        ancestor_pids_fn=lambda pid: {parent_pid} if pid == child_pid else set(),
    )
    policy = PeersPolicy.load(role="admin", home_dir=home, environ={})
    srv = create_server(policy=policy, mesh=mesh)
    try:
        res = _tool_data(
            await srv.call_tool(
                "send_peer",
                {
                    "target": f"pid:{parent_pid}",
                    "message": "ping terminal",
                    "wait_reply": True,
                    "timeout_s": 5,
                },
            )
        )
        assert res["status"] == "delivered"
        assert res["matched_via"] == "ancestor_pid"
        assert res["text"] == "child-ack:ping terminal"
        assert res["reply"]["from_pid"] == child_pid

        inbox = _tool_data(await srv.call_tool("read_inbox", {"clear": True}))
        assert len(inbox["messages"]) == 1
        assert inbox["messages"][0]["from_pid"] == child_pid
    finally:
        await mesh.close()
        unix_srv.close()
        await asyncio.wait_for(unix_srv.wait_closed(), timeout=2.0)


@pytest.mark.asyncio
async def test_list_peers_no_duplicate_synthetic_antigravity_gui_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """list_peers surfaces only native daemon.sock antigravity-bridge (never ps-scraped antigravity-gui)."""
    import mypai.mcp.peers as peers_mod

    home = tmp_path / "home"
    shared_dir = home / "agent-shared" / "code" / "mypai"
    shared_dir.mkdir(parents=True)
    daemon_dir = tmp_path / "daemon"

    unix_srv, _ = await _start_mock_daemon_sock(
        daemon_dir,
        initial_peers=[
            {
                "pid": 81001,
                "project": str(shared_dir),
                "cwd": str(shared_dir),
                "status": "idle",
                "title": "antigravity-bridge",
                "agents": [],
            }
        ],
    )

    async def _fake_scan() -> list[dict[str, Any]]:
        return [
            {"pid": 81002, "kind": "pulse", "rss_mib": 25.0, "uptime": "02:00", "cwd": None},
            {
                "pid": 81999,
                "kind": "antigravity-gui",
                "rss_mib": 400.0,
                "uptime": "01:00",
                "cwd": None,
            },
        ]

    monkeypatch.setattr(peers_mod, "_scan_host_processes_async", _fake_scan)

    mesh = OmpMeshClient(daemon_dir=daemon_dir, title="omp-tester", my_pid=81000)
    srv = create_server(
        policy=PeersPolicy.load(role="admin", home_dir=home, environ={}),
        mesh=mesh,
        pulse_transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"status": "ok", "uptime": 60})
        ),
        gateway_transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"sessions": []})
        ),
    )
    try:
        listed = _tool_data(await srv.call_tool("list_peers", {}))
        agents = listed["agents"]
        gui_agents = [a for a in agents if a.get("type") == "interactive-gui"]
        assert len(gui_agents) == 1
        assert gui_agents[0]["id"] == "pid:81001"
        assert gui_agents[0]["title"] == "antigravity-bridge"
        assert not any(a.get("title") == "antigravity-gui" for a in agents)
        assert any(a.get("id") == "pulse" and a.get("status") == "active" for a in agents)
    finally:
        await mesh.close()
        unix_srv.close()
        await asyncio.wait_for(unix_srv.wait_closed(), timeout=2.0)


@pytest.mark.asyncio
async def test_peers_mcp_send_peer_default_mode_prompt_and_schema_docs(tmp_path: Path) -> None:
    """send_peer defaults to mode='prompt' (matching docstring) and read_inbox/stop_peer document all modes."""
    seen_bodies: list[dict[str, Any]] = []

    def gw_handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/v1/sessions/lifeos-ops/send":
            body = json.loads(req.content.decode("utf-8"))
            seen_bodies.append(body)
            return httpx.Response(200, json={"status": "completed", "text": "ok"})
        return httpx.Response(404)

    srv = create_server(
        policy=PeersPolicy.load(role="admin", home_dir=tmp_path, environ={}),
        mesh=OmpMeshClient(daemon_dir=tmp_path / "no-daemon", title="test", my_pid=82000),
        gateway_token="gw-tok",
        gateway_transport=httpx.MockTransport(gw_handler),
    )
    tools = {t.name: t for t in await srv.list_tools()}

    send_schema = tools["send_peer"].input_schema["properties"]["mode"]
    assert send_schema["default"] == "prompt"
    assert set(send_schema["enum"]) == {"prompt", "steer", "follow_up"}
    assert '"mode": "prompt"' in (tools["send_peer"].description or "")
    assert "daemon.sock" in (tools["read_inbox"].description or "")
    assert "turn_id" in (tools["read_inbox"].description or "")
    assert '"pulse"' in (tools["stop_peer"].description or "")

    await srv.call_tool("send_peer", {"target": "session:lifeos-ops", "message": "Status check"})
    assert seen_bodies == [
        {
            "message": "Status check",
            "mode": "prompt",
            "wait_reply": True,
            "timeout_seconds": 60,
            "sender": "82000/test",
        }
    ]
