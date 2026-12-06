"""Multi-perspective pipeline unit tests for peers-mcp.

Covers every cross-harness pipeline (excluding interactive Antigravity GUI):
1. Switchable privacy policy (sanitized vs local, ~/agent-shared vs ~/agent-private).
2. Live daemon.sock mesh visibility, steering, receipts, wait_reply, and async inbox
   (both sanitized agy perspective and local omp perspective).
3. Persistent spawned `omp-rpc` worker pipeline (`spawn_peer` -> `send_peer` -> `abort_peer` -> `stop_peer`).
4. Persistent spawned `agy-acp` JSON-RPC 2.0 worker pipeline (`initialize` -> `session/new` -> `session/prompt` + `session/update` -> `session/cancel`).
5. Single-shot `run_once` for both `omp -p --mode=json` and `agy -p --output-format stream-json`.
6. Strict ownership gating: `abort_peer` and `stop_peer` refuse external terminal PIDs.
"""

from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mypai.mcp.peers import (
    ManagedPeerManager,
    OmpMeshClient,
    PeersPolicy,
    create_server,
    parse_agy_stream_json_stdout,
    parse_omp_json_stdout,
)


def _write_exec(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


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
            # Immediately push initial roster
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
                    # Confirm delivery receipt
                    receipt = {
                        "t": "receipt",
                        "id": msg["id"],
                        "receipt": {"to": msg["to"], "outcome": "delivered"},
                    }
                    writer.write((json.dumps(receipt) + "\n").encode("utf-8"))
                    await writer.drain()
                    # Optionally send a peer reply back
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


def test_policy_sanitized_vs_local_and_switchable_gate(tmp_path: Path) -> None:
    home = tmp_path / "home"
    shared_dir = home / "agent-shared" / "research"
    private_dir = home / "agent-private" / "lifeos"
    other_dir = home / "outside"
    for d in (shared_dir, private_dir, other_dir):
        d.mkdir(parents=True)

    # Default sanitized peer: ~/agent-shared allowed, ~/agent-private blocked
    p_default = PeersPolicy.load(
        scope="sanitized",
        role="peer",
        home_dir=home,
        environ={},
    )
    assert p_default.role == "peer"
    assert p_default.allow_lifeos_delegate is False
    assert p_default.can_control_external() is False
    assert p_default.check_cwd(str(shared_dir)) == shared_dir.resolve()
    with pytest.raises(ToolError, match="allow-lifeos-delegate"):
        p_default.check_cwd(str(private_dir))
    with pytest.raises(ToolError, match="blocked in sanitized scope"):
        p_default.check_peer_target_cwd(str(private_dir))
    with pytest.raises(ToolError, match="outside allowed_cwds"):
        p_default.check_cwd(str(other_dir))

    # Resident role: allows ~/agent-private, still cannot kill external peers
    p_resident = PeersPolicy.load(scope="sanitized", role="resident", home_dir=home, environ={})
    assert p_resident.is_lifeos_allowed() is True
    assert p_resident.can_control_external() is False
    assert p_resident.check_cwd(str(private_dir)) == private_dir.resolve()
    p_resident.check_peer_target_cwd(str(private_dir))

    # Admin role: full access including external peer control
    p_admin = PeersPolicy.load(scope="sanitized", role="admin", home_dir=home, environ={})
    assert p_admin.is_lifeos_allowed() is True
    assert p_admin.can_control_external() is True

    # Switched on via env
    p_env = PeersPolicy.load(
        scope="sanitized",
        home_dir=home,
        environ={"PEERS_ALLOW_LIFEOS_DELEGATE": "1"},
    )
    assert p_env.allow_lifeos_delegate is True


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
        # Perspective 1: Sanitized agy (allow_lifeos_delegate=False)
        # Sees both peers in roster, can steer shared coding peer, blocked from lifeos peer
        policy_san = PeersPolicy.load(scope="sanitized", home_dir=home, environ={})
        mesh_san = OmpMeshClient(daemon_dir=daemon_dir, title="antigravity-bridge", my_pid=50001)
        mgr_san = ManagedPeerManager()
        srv_san = create_server(policy=policy_san, mesh=mesh_san, manager=mgr_san)

        listed = await srv_san.call_tool("list_peers", {})
        assert listed is not None
        assert 42001 in mesh_san.peers and 42002 in mesh_san.peers

        # Messaging lifeos peer is blocked in sanitized scope when switch is OFF
        with pytest.raises(Exception, match="blocked in sanitized scope"):
            await srv_san.call_tool("send_peer", {"target": "pid:42001", "message": "hello lifeos"})

        # Messaging shared coding omp peer succeeds with receipt + live reply
        res_coding = await mesh_san.send(
            to_pid=42002, body="status?", wait_reply=True, timeout_s=5.0
        )
        assert res_coding["receipt"]["outcome"] == "delivered"
        assert res_coding["reply"]["body"] == "Ack from lifeos peer: status?"
        await asyncio.sleep(0.02)
        assert any(m.get("t") == "receipt" and m.get("id") == "reply-1" for m in received)

        # Ownership gate: external terminal PID cannot be aborted or stopped
        with pytest.raises(ToolError, match="external terminal sessions are protected"):
            await mgr_san.abort("42001")
        with pytest.raises(ToolError, match="external terminal sessions are protected"):
            await mgr_san.stop("42001")

        await mesh_san.close()
        mesh_san = None

        # Perspective 2: Local omp (or sanitized with allow_lifeos_delegate=True) -> lifeos peer
        policy_loc = PeersPolicy.load(
            scope="sanitized",
            cli_allow_lifeos=True,
            home_dir=home,
            environ={},
        )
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
async def test_pipeline_spawned_omp_rpc_worker(tmp_path: Path) -> None:
    work_dir = tmp_path / "agent-shared" / "proj"
    work_dir.mkdir(parents=True)
    args_log = tmp_path / "omp_rpc_args.json"

    fake_omp = _write_exec(
        tmp_path / "fake-omp",
        f"""#!/usr/bin/env python3
import json, pathlib, sys
pathlib.Path({str(args_log)!r}).write_text(json.dumps(sys.argv[1:]))
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    cmd = json.loads(line)
    t = cmd.get("type")
    if t in ("prompt", "steer", "follow_up"):
        msg = cmd.get("message", "")
        print(json.dumps({{
            "type": "message_end",
            "message": {{"role": "assistant", "content": [{{"type": "text", "text": f"omp-rpc({{t}}): {{msg}}"}}]}}
        }}), flush=True)
        print(json.dumps({{"type": "agent_end"}}), flush=True)
    elif t == "abort":
        print(json.dumps({{"type": "aborted"}}), flush=True)
""",
    )

    mgr = ManagedPeerManager(omp_bin=str(fake_omp))
    worker = await mgr.spawn(
        harness="omp-rpc",
        cwd=work_dir,
        model="llama.cpp/qwen3.8-flash-next",
        thinking="medium",
        session_id="rpc-sid-001",
    )
    assert worker.peer_id.startswith("omp-rpc-")

    reply = await mgr.send(
        peer_id=worker.peer_id, message="run check", mode="prompt", wait_reply=True
    )
    assert reply["transport"] == "omp-rpc"
    assert reply["text"] == "omp-rpc(prompt): run check"

    # Verify recursion guard & session id propagation
    recorded_args = json.loads(args_log.read_text(encoding="utf-8"))
    assert "--mode" in recorded_args and "rpc" in recorded_args
    assert "--only-mcp=local-tools" in recorded_args
    assert "--session-id=rpc-sid-001" in recorded_args

    aborted = await mgr.abort(worker.peer_id)
    assert aborted["aborted"] is True

    stopped = await mgr.stop(worker.peer_id)
    assert stopped["stopped"] is True
    assert worker.peer_id not in mgr.workers


@pytest.mark.asyncio
async def test_pipeline_spawned_agy_acp_worker(tmp_path: Path) -> None:
    work_dir = tmp_path / "agent-shared" / "proj"
    work_dir.mkdir(parents=True)

    fake_agy = _write_exec(
        tmp_path / "fake-agy",
        """#!/usr/bin/env python3
import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    method = req.get("method")
    req_id = req.get("id")
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": 1}}), flush=True)
    elif method == "session/new":
        print(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": "acp-sess-42"}}), flush=True)
    elif method == "session/prompt":
        txt = req["params"]["prompt"][0]["text"]
        print(json.dumps({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": "acp-sess-42", "update": {"content": {"type": "text", "text": "ACP: "}}}
        }), flush=True)
        print(json.dumps({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": "acp-sess-42", "update": {"content": {"type": "text", "text": txt}}}
        }), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}}), flush=True)
    elif method == "session/cancel":
        pass
""",
    )

    mgr = ManagedPeerManager(agy_bin=str(fake_agy))
    worker = await mgr.spawn(harness="agy-acp", cwd=work_dir)
    assert worker.acp_session_id == "acp-sess-42"

    reply = await mgr.send(peer_id=worker.peer_id, message="refactor module", wait_reply=True)
    assert reply["transport"] == "agy-acp"
    assert reply["text"] == "ACP: refactor module"
    assert reply["stop_reason"] == "end_turn"

    aborted = await mgr.abort(worker.peer_id)
    assert aborted["aborted"] is True
    stopped = await mgr.stop(worker.peer_id)
    assert stopped["stopped"] is True


def test_parsers_uniform_omp_and_agy() -> None:
    omp_raw = json.dumps(
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "provider": "llama.cpp",
                "model": "qwen3.8-flash-next",
                "content": [{"type": "text", "text": "local answer"}],
                "stopReason": "stop",
                "usage": {"input": 100, "output": 20, "cacheRead": 50},
            },
        }
    )
    p_omp = parse_omp_json_stdout(omp_raw)
    assert p_omp["text"] == "local answer"
    assert p_omp["model"] == "llama.cpp/qwen3.8-flash-next"
    assert p_omp["usage"] == {"input": 100, "output": 20, "cache_read": 50}

    agy_raw = "\n".join(
        [
            json.dumps(
                {
                    "type": "system",
                    "subtype": "init",
                    "session_id": "agy-1",
                    "model": "gemini-4-neon",
                }
            ),
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "cloud answer"}],
                    },
                }
            ),
            json.dumps(
                {
                    "type": "result",
                    "is_error": False,
                    "result": "cloud answer",
                    "stop_reason": "end_turn",
                    "usage": {
                        "input_tokens": 80,
                        "output_tokens": 15,
                        "cache_read_input_tokens": 30,
                    },
                }
            ),
        ]
    )
    p_agy = parse_agy_stream_json_stdout(agy_raw)
    assert p_agy["text"] == "cloud answer"
    assert p_agy["model"] == "gemini-4-neon"
    assert p_agy["session_id"] == "agy-1"
    assert p_agy["usage"] == {"input": 80, "output": 15, "cache_read": 30}


@pytest.mark.asyncio
async def test_pipeline_run_once_omp_and_agy(tmp_path: Path) -> None:
    home = tmp_path / "home"
    shared = home / "agent-shared" / "code"
    shared.mkdir(parents=True)

    fake_omp = _write_exec(
        tmp_path / "fake-omp-once",
        """#!/usr/bin/env python3
import json, sys
prompt = sys.stdin.read().strip()
print(json.dumps({
    "type": "message_end",
    "message": {
        "role": "assistant",
        "provider": "llama.cpp",
        "model": "qwen3.8-flash-next",
        "content": [{"type": "text", "text": f"omp-once: {prompt}"}],
        "stopReason": "stop",
        "usage": {"input": 10, "output": 5, "cacheRead": 0},
    },
}), flush=True)
""",
    )
    fake_agy = _write_exec(
        tmp_path / "fake-agy-once",
        """#!/usr/bin/env python3
import json, sys
idx = sys.argv.index("-p")
prompt = sys.argv[idx + 1]
print(json.dumps({"type": "system", "subtype": "init", "session_id": "s-1", "model": "gemini-4-neon"}))
print(json.dumps({"type": "result", "is_error": False, "result": f"agy-once: {prompt}", "stop_reason": "end_turn"}))
""",
    )

    policy = PeersPolicy.load(scope="sanitized", home_dir=home, environ={})
    mesh = OmpMeshClient(daemon_dir=tmp_path / "no-daemon")
    mgr = ManagedPeerManager(omp_bin=str(fake_omp), agy_bin=str(fake_agy))
    srv = create_server(policy=policy, mesh=mesh, manager=mgr)

    # Call both single-shot pipelines through MCPServer
    omp_res = await srv.call_tool(
        "run_once", {"harness": "omp", "prompt": "ping local", "cwd": str(shared)}
    )
    agy_res = await srv.call_tool(
        "run_once", {"harness": "agy", "prompt": "ping cloud", "cwd": str(shared)}
    )
    assert "omp-once: ping local" in str(omp_res)
    assert "agy-once: ping cloud" in str(agy_res)
