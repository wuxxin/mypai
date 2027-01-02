"""Unit and end-to-end dispatch tests for unified role-gated bin/mypai-mcp (src/mypai/mcp/unified.py)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mypai.gateway.routes.mcp_bridge import (
    ALL_UNIFIED_MCP_TOOLS,
    compute_mcp_tool_surface,
)
from mypai.mcp.unified import (
    UnifiedGatewayClient,
    build_server,
    is_ephemeral_mode,
    parse_args,
    resolve_unified_gateway_token,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _tool_data(result: Any) -> dict[str, Any]:
    if getattr(result, "structured_content", None) is not None:
        return dict(result.structured_content)
    return dict(json.loads(result.content[0].text))


def test_bin_mypai_mcp_executable_and_cli_help(tmp_path: Path) -> None:
    bin_path = REPO_ROOT / "bin" / "mypai-mcp"
    assert bin_path.is_file()
    mode = bin_path.stat().st_mode
    assert bool(mode & stat.S_IXUSR), "bin/mypai-mcp must be executable"

    # Must launch cleanly AND NOT reject AGY_EPHEMERAL=1 on CLI launch
    env = dict(os.environ)
    env["XDG_DATA_HOME"] = str(tmp_path / "empty-xdg")
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    env["AGY_EPHEMERAL"] = "1"
    proc = subprocess.run(
        [sys.executable, str(bin_path), "--help"],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0
    assert "mypai" in proc.stdout.lower()

    parsed = parse_args(
        ["--gateway-url", "http://127.0.0.1:22085", "--ephemeral", "--caller-id", "c1"]
    )
    assert parsed.gateway_url == "http://127.0.0.1:22085"
    assert parsed.ephemeral is True
    assert parsed.caller_id == "c1"


def test_token_and_ephemeral_resolution_ignores_legacy_shared_token() -> None:
    env = {
        "PRINCIPAL_GATEWAY_TOKEN": "legacy-shared-secret",
        "MYPAI_GATEWAY_TOKEN": "",
        "AGY_EPHEMERAL": "1",
    }
    assert resolve_unified_gateway_token(env=env) == ""
    assert is_ephemeral_mode(env=env) is True

    env_role = {"MYPAI_GATEWAY_TOKEN": "role-bound-tok", "AGY_EPHEMERAL": "0"}
    assert resolve_unified_gateway_token(env=env_role) == "role-bound-tok"
    assert is_ephemeral_mode(env=env_role) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "ephemeral", "expected_count"),
    [
        ("admin", False, 47),
        ("admin-cloud", False, 36),
        ("coordinator", False, 45),
        ("peer", False, 38),
        ("peer-cloud", False, 27),
        ("limited", False, 9),
        ("admin", True, 9),
        ("coordinator", True, 9),
    ],
)
async def test_role_gated_tool_advertisement_across_all_roles_and_ephemeral(
    role: str,
    ephemeral: bool,
    expected_count: int,
) -> None:
    seen_requests: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_requests.append(req)
        assert req.url.path == "/v1/mcp/capabilities"
        assert req.headers.get("authorization") == f"Bearer tok-{role}"
        # Must NEVER send spoofable X-MyPAI-Peers-Role header
        assert "x-mypai-peers-role" not in {k.lower() for k in req.headers}
        req_eph = (
            req.url.params.get("ephemeral") == "1" or req.headers.get("x-mypai-ephemeral") == "1"
        )
        assert req_eph is ephemeral
        return httpx.Response(200, json=compute_mcp_tool_surface(role, ephemeral=req_eph))

    client = UnifiedGatewayClient(
        base_url="http://127.0.0.1:22085",
        bearer_token=f"tok-{role}",
        ephemeral=ephemeral,
        transport=httpx.MockTransport(handler),
        env={
            "PEERS_ROLE": "admin",
            "AGY_EPHEMERAL": "1" if ephemeral else "0",
        },
    )
    server = build_server(client)
    tools = await server.list_tools()
    advertised = {t.name for t in tools}

    expected = set(compute_mcp_tool_surface(role, ephemeral=ephemeral)["tools"])
    assert advertised == expected
    assert len(advertised) == expected_count

    # Every advertised tool must carry an inline JSON Example:
    for tool in tools:
        assert tool.description and "Example:" in tool.description, (
            f"Missing Example: on {tool.name}"
        )

    # Verify calling a disallowed tool is rejected locally before hitting Gateway
    disallowed = set(ALL_UNIFIED_MCP_TOOLS) - advertised
    if disallowed:
        blocked_name = sorted(disallowed)[0]
        before = len(seen_requests)
        with pytest.raises(ToolError, match="not permitted"):
            await server.call_tool(blocked_name, {})
        assert len(seen_requests) == before


@pytest.mark.asyncio
async def test_unified_mcp_fail_closed_when_gateway_unreachable() -> None:
    def failing_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=req)

    client = UnifiedGatewayClient(
        base_url="http://127.0.0.1:22085",
        bearer_token="tok-admin",
        transport=httpx.MockTransport(failing_handler),
    )
    server = build_server(client)
    assert await server.list_tools() == []
    with pytest.raises(ToolError, match="unreachable"):
        await server.call_tool("principal_gateway_health", {})


@pytest.mark.asyncio
async def test_unified_mcp_end_to_end_dispatch_all_tool_planes() -> None:
    calls: list[tuple[str, str, dict[str, Any] | None, dict[str, str]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8")) if req.content else None
        hdrs = {k.lower(): v for k, v in req.headers.items()}
        calls.append((req.method, req.url.path, body, hdrs))
        assert hdrs.get("authorization") == "Bearer tok-admin"
        assert "x-mypai-peers-role" not in hdrs

        if req.url.path == "/v1/mcp/capabilities":
            return httpx.Response(200, json=compute_mcp_tool_surface("admin", ephemeral=False))
        if req.url.path == "/health":
            return httpx.Response(200, json={"ok": True, "db": True})
        if req.url.path == "/v1/informs":
            return httpx.Response(200, json={"ok": True, "inform_id": "IN-01"})
        if req.url.path == "/v1/asks":
            return httpx.Response(200, json={"id": "AK-01", "status": "answered"})
        if req.url.path == "/v1/approvals" and req.method == "POST":
            return httpx.Response(200, json={"id": "AP-01", "status": "approved"})
        if req.url.path == "/v1/approvals" and req.method == "GET":
            return httpx.Response(200, json={"approvals": [{"id": "AP-01"}]})
        if req.url.path == "/v1/reactions":
            return httpx.Response(200, json={"ok": True, "emoji": "👀"})
        if req.url.path == "/v1/board/cards" and req.method == "GET":
            return httpx.Response(200, json={"cards": [{"id": "WK-1"}]})
        if req.url.path == "/v1/board/cards" and req.method == "POST":
            return httpx.Response(200, json={"id": "WK-2", "status": "ideas"})
        if req.url.path == "/v1/board/cards/WK-1" and req.method == "GET":
            return httpx.Response(200, json={"id": "WK-1"})
        if req.url.path == "/v1/board/cards/WK-1" and req.method == "PATCH":
            return httpx.Response(200, json={"id": "WK-1", "priority": 200})
        if req.url.path == "/v1/board/cards/WK-1/promote":
            return httpx.Response(200, json={"id": "WK-1", "status": "backlog"})
        if req.url.path == "/v1/board/cards/WK-2/merge":
            return httpx.Response(200, json={"ok": True, "target_id": "WK-2"})
        if req.url.path == "/v1/board/cards/WK-1/plan":
            return httpx.Response(200, json={"card_id": "WK-1", "plan": "# Plan"})
        if req.url.path == "/v1/peers/policy":
            return httpx.Response(200, json={"role": "admin", "mesh_connected": True})
        if req.url.path == "/v1/peers":
            return httpx.Response(200, json={"caller": {"role": "admin"}, "agents": []})
        if req.url.path == "/v1/peers/send":
            return httpx.Response(200, json={"status": "done", "text": "peer reply"})
        if req.url.path == "/v1/peers/inbox":
            return httpx.Response(200, json={"source": "omp-daemon-mesh", "messages": []})
        if req.url.path in ("/v1/peers/start", "/v1/peers/abort", "/v1/peers/stop"):
            return httpx.Response(200, json={"ok": True, "path": req.url.path})
        if req.url.path.startswith("/v1/workflows/"):
            op = req.url.path.rsplit("/", 1)[-1]
            return httpx.Response(
                200, json={"ok": True, "tool": f"dagu_{op}", "result": {"echo": body}}
            )
        if req.url.path == "/v1/media/models":
            return httpx.Response(200, json={"models": ["stt", "tts"]})
        if req.url.path == "/v1/media/stt":
            return httpx.Response(200, json={"text": "transcribed"})
        if req.url.path == "/v1/media/tts":
            return httpx.Response(200, json={"output_path": "/tmp/a.wav", "bytes": 12})
        if req.url.path == "/v1/media/embedding":
            return httpx.Response(200, json={"dimensions": 4, "embeddings": [[0.1, 0.2, 0.3, 0.4]]})
        if req.url.path == "/v1/media/image":
            return httpx.Response(200, json={"files": ["/tmp/i.png"]})
        if req.url.path == "/v1/media/extract-document":
            return httpx.Response(200, json={"text": "pdf body", "truncated": False})
        if req.url.path == "/v1/media/desktop-sound":
            return httpx.Response(
                200, json={"ok": True, "played": body.get("sound") if body else None}
            )
        if req.url.path == "/v1/media/desktop-banner":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "displayed": True,
                    "text": body.get("text") if body else None,
                    "level": body.get("level") if body else None,
                },
            )
        if req.url.path == "/v1/media/mpris":
            return httpx.Response(
                200, json={"ok": True, "action": body.get("action") if body else None}
            )
        if req.url.path == "/v1/privileged/run":
            return httpx.Response(
                202, json={"ok": True, "profile": body.get("profile") if body else None}
            )
        if req.url.path == "/v1/system/upgrade":
            return httpx.Response(202, json={"ok": True, "approval_id": "AP-UPG"})
        if req.url.path == "/v1/system/restart":
            return httpx.Response(202, json={"ok": True, "approval_id": "AP-RST"})
        return httpx.Response(404, json={"error": f"unhandled {req.url.path}"})

    client = UnifiedGatewayClient(
        base_url="http://127.0.0.1:22085",
        bearer_token="tok-admin",
        transport=httpx.MockTransport(handler),
        env={
            "PEERS_ROLE": "admin",
            "MYPAI_CALLER_LLM": "cloud",
            "MYPAI_CLOUD_HARNESS": "1",
            "SANDBOX_NAME": "antigravity-gui",
        },
    )
    server = build_server(client)

    # Human I/O
    assert _tool_data(await server.call_tool("principal_gateway_health", {}))["ok"] is True
    assert (
        _tool_data(await server.call_tool("principal_inform", {"body": "hi"}))["inform_id"]
        == "IN-01"
    )
    assert (
        _tool_data(await server.call_tool("principal_ask_question", {"question": "Go?"}))["id"]
        == "AK-01"
    )
    assert (
        _tool_data(
            await server.call_tool("principal_request_approval", {"title": "T", "summary": "S"})
        )["id"]
        == "AP-01"
    )
    assert (
        len(
            _tool_data(await server.call_tool("principal_list_approvals", {"status": "pending"}))[
                "approvals"
            ]
        )
        == 1
    )
    assert _tool_data(await server.call_tool("principal_react", {"emoji": "👀"}))["ok"] is True

    # Work Board
    assert len(_tool_data(await server.call_tool("board_list", {}))["cards"]) == 1
    assert _tool_data(await server.call_tool("board_get", {"card_id": "WK-1"}))["id"] == "WK-1"
    assert (
        _tool_data(await server.call_tool("board_create", {"title": "T", "description": "D"}))["id"]
        == "WK-2"
    )
    assert (
        _tool_data(await server.call_tool("board_update", {"card_id": "WK-1", "priority": 200}))[
            "priority"
        ]
        == 200
    )
    assert (
        _tool_data(
            await server.call_tool("board_action", {"card_id": "WK-1", "action": "promote"})
        )["status"]
        == "backlog"
    )
    assert (
        _tool_data(
            await server.call_tool("board_merge", {"source_id": "WK-1", "target_id": "WK-2"})
        )["ok"]
        is True
    )
    assert _tool_data(await server.call_tool("board_plan", {"card_id": "WK-1"}))["plan"] == "# Plan"

    # Peers
    assert _tool_data(await server.call_tool("peers_policy", {}))["role"] == "admin"
    assert _tool_data(await server.call_tool("list_peers", {}))["caller"]["role"] == "admin"
    assert (
        _tool_data(
            await server.call_tool("send_peer", {"target": "session:lifeos-ops", "message": "hi"})
        )["text"]
        == "peer reply"
    )
    assert (
        _tool_data(await server.call_tool("read_inbox", {"clear": False}))["source"]
        == "omp-daemon-mesh"
    )
    assert (
        _tool_data(await server.call_tool("start_peer", {"peer_id": "session:lifeos-ops"}))["ok"]
        is True
    )
    assert (
        _tool_data(await server.call_tool("abort_peer", {"peer_id": "session:lifeos-ops"}))["ok"]
        is True
    )
    assert (
        _tool_data(await server.call_tool("stop_peer", {"peer_id": "session:lifeos-ops"}))["ok"]
        is True
    )

    # Workflows (and verify cloud privacy boundary headers propagated!)
    assert (
        _tool_data(await server.call_tool("dagu_read", {"target": "dags"}))["tool"] == "dagu_read"
    )
    assert (
        _tool_data(
            await server.call_tool(
                "dagu_change", {"type": "upsert_dag", "name": "demo", "spec": "steps: []"}
            )
        )["tool"]
        == "dagu_change"
    )
    assert (
        _tool_data(await server.call_tool("dagu_execute", {"action": "start", "name": "demo"}))[
            "tool"
        ]
        == "dagu_execute"
    )
    assert (
        _tool_data(
            await server.call_tool(
                "dagu_watch", {"target": "run", "name": "demo", "dagRunId": "r1"}
            )
        )["tool"]
        == "dagu_watch"
    )

    # Media & Documents
    assert _tool_data(await server.call_tool("list_media_models", {}))["models"] == ["stt", "tts"]
    assert (
        _tool_data(await server.call_tool("transcribe_audio", {"audio_path": "/tmp/v.wav"}))["text"]
        == "transcribed"
    )
    assert (
        _tool_data(await server.call_tool("speak_text", {"text": "hello"}))["output_path"]
        == "/tmp/a.wav"
    )
    assert _tool_data(await server.call_tool("embed_text", {"texts": ["a"]}))["dimensions"] == 4
    assert _tool_data(await server.call_tool("generate_image", {"prompt": "icon"}))["files"] == [
        "/tmp/i.png"
    ]
    assert (
        _tool_data(await server.call_tool("extract_document", {"document_path": "/tmp/a.pdf"}))[
            "text"
        ]
        == "pdf body"
    )

    # Desktop Sound, MPRIS+ & Bauchbinde Banner
    assert (
        _tool_data(
            await server.call_tool("desktop_play_sound", {"sound": "complete", "volume": 0.8})
        )["played"]
        == "complete"
    )
    assert (
        _tool_data(await server.call_tool("desktop_mpris", {"action": "play_pause"}))["action"]
        == "play_pause"
    )
    assert (
        _tool_data(await server.call_tool("desktop_mpris", {"action": "players"}))["action"]
        == "players"
    )
    banner_res = _tool_data(
        await server.call_tool(
            "desktop_banner",
            {"text": "Logged headache", "title": "BioFeedback", "level": "success"},
        )
    )
    assert banner_res["ok"] is True
    assert banner_res["text"] == "Logged headache"
    assert banner_res["level"] == "success"

    # Privileged Run (+ client-side kpxc:// URI guard)
    priv = _tool_data(
        await server.call_tool(
            "privileged_run",
            {"profile": "git-push", "args": ["origin", "main"], "reason": "Push verified branch"},
        )
    )
    assert priv["profile"] == "git-push"
    with pytest.raises(ToolError, match="kpxc://"):
        await server.call_tool(
            "privileged_run", {"profile": "git-push", "args": ["kpxc://secret/x"]}
        )

    # Admin Host Ops
    assert (
        _tool_data(await server.call_tool("gateway_system_upgrade", {"target": "mypai"}))[
            "approval_id"
        ]
        == "AP-UPG"
    )
    assert (
        _tool_data(
            await server.call_tool("gateway_system_restart", {"target": "mypai-gateway.service"})
        )["approval_id"]
        == "AP-RST"
    )

    # Verify cloud-harness provenance headers were forwarded to Gateway on every request
    wf_calls = [c for c in calls if c[1].startswith("/v1/workflows/")]
    assert len(wf_calls) == 4
    for _, _, _, hdrs in wf_calls:
        assert hdrs.get("x-mypai-caller-llm") == "cloud"
        assert hdrs.get("x-mypai-cloud-harness") == "1"
        assert hdrs.get("x-mypai-sandbox") == "antigravity-gui"
        assert "x-mypai-peers-role" not in hdrs


@pytest.mark.asyncio
async def test_unified_mcp_full_vertical_slice_against_mcp_bridge_asgi(tmp_path: Path) -> None:
    """End-to-end test: UnifiedMcpServer -> ASGITransport -> build_mcp_bridge_routes -> MeshHub & Bridge."""
    from mypai.gateway.mesh_client import GatewayMeshHub
    from tests.unit.test_gateway_mcp_bridge import (
        _build_test_app,
        _FakeDesktopBridge,
        _FakeGatewayContext,
        _FakeSessionManager,
        _start_mock_daemon_sock,
    )

    daemon_dir = tmp_path / "daemon"
    server_sock, _, _ = await _start_mock_daemon_sock(
        daemon_dir,
        initial_peers=[{"pid": 62001, "cwd": str(tmp_path), "title": "omp-term", "status": "idle"}],
        auto_reply="Pong",
    )
    sessions = _FakeSessionManager()
    bridge = _FakeDesktopBridge()
    ctx = _FakeGatewayContext(daemon_dir=daemon_dir, sessions=sessions, desktop_bridge=bridge)
    hub = GatewayMeshHub(daemon_dir, host_process_scanner=lambda: _async_empty())
    app = _build_test_app(ctx, mesh_hub=hub)
    try:
        await hub.start()
        transport = httpx.ASGITransport(app=app)

        # Coordinator token gets 45 tools (incl. 11 local PIM + desktop_banner, no gateway_system_*)
        coord_client = UnifiedGatewayClient(
            base_url="http://gateway",
            bearer_token="tok-coordinator",
            transport=transport,
        )
        coord_mcp = build_server(coord_client)
        coord_tools = {t.name for t in await coord_mcp.list_tools()}
        assert len(coord_tools) == 45
        assert "gateway_system_upgrade" not in coord_tools
        assert "desktop_mpris" in coord_tools
        assert "desktop_banner" in coord_tools

        peers = _tool_data(await coord_mcp.call_tool("list_peers", {}))
        assert peers["caller"]["role"] == "coordinator"
        assert any(a["id"] == "pid:62001" for a in peers["agents"])
        assert any(a["id"] == "session:lifeos-ops" for a in peers["agents"])

        reply = _tool_data(
            await coord_mcp.call_tool(
                "send_peer",
                {"target": "pid:62001", "message": "hello vertical", "wait_reply": True},
            )
        )
        assert reply["text"] == "Pong: hello vertical"

        mpris = _tool_data(await coord_mcp.call_tool("desktop_mpris", {"action": "status"}))
        assert mpris["ok"] is True
        assert mpris["action"] == "status"

        snd = _tool_data(await coord_mcp.call_tool("desktop_play_sound", {"sound": "ping"}))
        assert snd["ok"] is True
        assert snd["played"] == "ping"

        # Limited token gets strictly 9 tools and cannot call send_peer or desktop_mpris
        lim_client = UnifiedGatewayClient(
            base_url="http://gateway",
            bearer_token="tok-limited",
            transport=transport,
        )
        lim_mcp = build_server(lim_client)
        lim_tools = {t.name for t in await lim_mcp.list_tools()}
        assert len(lim_tools) == 9
        with pytest.raises(ToolError, match="not permitted"):
            await lim_mcp.call_tool("desktop_mpris", {"action": "play_pause"})
    finally:
        await hub.stop()
        server_sock.close()
        await server_sock.wait_closed()


async def _async_empty() -> list[dict[str, Any]]:
    return []
