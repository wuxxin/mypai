"""Multi-perspective pipeline unit tests for peers-mcp.

Covers every cross-harness pipeline (excluding interactive Antigravity GUI):
1. 4-tier monotonic role policy (limited | peer | coordinator | admin, ~/agent-shared vs ~/agent-private).
2. Live daemon.sock mesh visibility, steering, receipts, wait_reply, and async inbox
   (both limited and peer/admin perspectives).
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

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mypai.mcp.peers import (
    ManagedPeerManager,
    OmpMeshClient,
    PeersPolicy,
    create_server,
    parse_agy_stream_json_stdout,
    parse_args,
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


def test_policy_monotonic_role_ladder_and_parse_args(tmp_path: Path) -> None:
    home = tmp_path / "home"
    shared_dir = home / "agent-shared" / "research"
    private_dir = home / "agent-private" / "lifeos"
    other_dir = home / "outside"
    for d in (shared_dir, private_dir, other_dir):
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
        assert p_default.check_cwd(str(shared_dir)) == shared_dir.resolve()
        with pytest.raises(ToolError, match="Requires --role=peer, coordinator, or admin"):
            p_default.check_cwd(str(private_dir))
        with pytest.raises(ToolError, match="blocked for role 'limited'"):
            p_default.check_peer_target_cwd(str(private_dir))
        with pytest.raises(ToolError, match="outside allowed_cwds"):
            p_default.check_cwd(str(other_dir))

    # Peer role: allows ~/agent-private & arbitrary mounted cwds, cannot manage gateway sessions or signal external peers
    p_peer = PeersPolicy.load(role="peer", home_dir=home, environ={})
    assert p_peer.role == "peer"
    assert p_peer.is_lifeos_allowed() is True
    assert p_peer.can_manage_gateway_sessions() is False
    assert p_peer.can_signal_external() is False
    assert p_peer.can_message_cwd(str(private_dir)) is True
    assert p_peer.check_cwd(str(private_dir)) == private_dir.resolve()
    assert p_peer.check_cwd(str(other_dir)) == other_dir.resolve()
    p_peer.check_peer_target_cwd(str(private_dir))

    # Coordinator role: allows ~/agent-private + gateway sessions & Dagu runs, no raw os.kill on terminals
    p_coord = PeersPolicy.load(role="coordinator", home_dir=home, environ={})
    assert p_coord.role == "coordinator"
    assert p_coord.is_lifeos_allowed() is True
    assert p_coord.can_manage_gateway_sessions() is True
    assert p_coord.can_signal_external() is False
    assert p_coord.check_cwd(str(private_dir)) == private_dir.resolve()
    p_coord.check_peer_target_cwd(str(private_dir))

    # Admin role: full access including external peer signaling
    p_admin = PeersPolicy.load(role="admin", home_dir=home, environ={})
    assert p_admin.role == "admin"
    assert p_admin.is_lifeos_allowed() is True
    assert p_admin.can_manage_gateway_sessions() is True
    assert p_admin.can_signal_external() is True
    assert p_admin.check_cwd(str(private_dir)) == private_dir.resolve()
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

    # CLI argument parsing: 4 valid tiers, default None (-> limited), rejects removed flags & 'normal'
    assert parse_args([]).role is None
    for valid_role in ("limited", "peer", "coordinator", "admin"):
        assert parse_args(["--role", valid_role]).role == valid_role
    for bad_argv in (
        ["--role", "normal"],
        ["--scope", "local"],
        ["--scope", "sanitized"],
        ["--allow-lifeos-delegate"],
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
        # Sees both peers in roster, can steer shared coding peer, blocked from lifeos peer
        policy_lim = PeersPolicy.load(home_dir=home, environ={})
        mesh_san = OmpMeshClient(daemon_dir=daemon_dir, title="antigravity-bridge", my_pid=50001)
        mgr_san = ManagedPeerManager()
        srv_san = create_server(policy=policy_lim, mesh=mesh_san, manager=mgr_san)

        listed = await srv_san.call_tool("list_peers", {})
        assert listed is not None
        assert 42001 in mesh_san.peers and 42002 in mesh_san.peers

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

        # Ownership gate: external terminal PID cannot be aborted or stopped
        with pytest.raises(ToolError, match="external terminal sessions are protected"):
            await mgr_san.abort("42001")
        with pytest.raises(ToolError, match="external terminal sessions are protected"):
            await mgr_san.stop("42001")

        await mesh_san.close()
        mesh_san = None

        # Perspective 2: Peer role -> lifeos peer
        policy_loc = PeersPolicy.load(
            role="peer",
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
    assert reply["target"] == worker.peer_id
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
    assert reply["target"] == worker.peer_id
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

    policy = PeersPolicy.load(home_dir=home, environ={})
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


def _tool_data(result: Any) -> dict[str, Any]:
    if getattr(result, "structured_content", None) is not None:
        return dict(result.structured_content)
    return dict(json.loads(result.content[0].text))


@pytest.mark.asyncio
async def test_omp_rpc_large_frame_over_64kib(tmp_path: Path) -> None:
    home = tmp_path / "home"
    work_dir = home / "agent-shared" / "proj"
    work_dir.mkdir(parents=True)

    fake_omp = _write_exec(
        tmp_path / "fake-omp-large",
        """#!/usr/bin/env python3
import json, sys
big_commands = [{"name": f"cmd-{i}", "description": "x" * 200} for i in range(450)]
big_frame = json.dumps({"type": "available_commands_update", "commands": big_commands})
assert len(big_frame.encode("utf-8")) > 100 * 1024
print(big_frame, flush=True)
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    cmd = json.loads(line)
    if cmd.get("type") in ("prompt", "steer", "follow_up"):
        print(json.dumps({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "large-ok"}]},
        }), flush=True)
        print(json.dumps({"type": "prompt_result", "id": cmd.get("id"), "status": "completed"}), flush=True)
""",
    )

    policy = PeersPolicy.load(home_dir=home, environ={})
    mesh = OmpMeshClient(daemon_dir=tmp_path / "no-daemon")
    mgr = ManagedPeerManager(omp_bin=str(fake_omp))
    srv = create_server(policy=policy, mesh=mesh, manager=mgr)

    spawned = _tool_data(
        await srv.call_tool("spawn_peer", {"harness": "omp-rpc", "cwd": str(work_dir)})
    )
    peer_id = spawned["peer_id"]

    reply = _tool_data(
        await srv.call_tool(
            "send_peer",
            {"target": peer_id, "message": "hello", "mode": "prompt", "wait_reply": True},
        )
    )
    assert reply["target"] == peer_id
    assert reply["text"] == "large-ok"

    stopped = _tool_data(await srv.call_tool("stop_peer", {"peer_id": peer_id}))
    assert stopped["stopped"] is True


@pytest.mark.asyncio
async def test_spawn_peer_lifeos_rpc_flags_env_and_turn(tmp_path: Path) -> None:
    home = tmp_path / "home"
    lifeos_dir = home / "agent-private" / "lifeos"
    lifeos_dir.mkdir(parents=True)
    record_path = tmp_path / "lifeos_invocation.json"

    fake_lifeos = _write_exec(
        tmp_path / "fake-lifeos",
        f"""#!/usr/bin/env python3
import json, os, pathlib, sys
frames = []
record_path = pathlib.Path({str(record_path)!r})
record_path.write_text(json.dumps({{
    "argv": sys.argv[1:],
    "LIFEOS_NOTIFICATION_CHANNEL": os.environ.get("LIFEOS_NOTIFICATION_CHANNEL"),
    "OMP_VOICE": os.environ.get("OMP_VOICE"),
    "frames": frames,
}}))
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    cmd = json.loads(line)
    frames.append(cmd)
    record_path.write_text(json.dumps({{
        "argv": sys.argv[1:],
        "LIFEOS_NOTIFICATION_CHANNEL": os.environ.get("LIFEOS_NOTIFICATION_CHANNEL"),
        "OMP_VOICE": os.environ.get("OMP_VOICE"),
        "frames": frames,
    }}))
    if cmd.get("type") in ("prompt", "steer", "follow_up"):
        print(json.dumps({{
            "type": "message_end",
            "message": {{"role": "assistant", "content": [{{"type": "text", "text": f"lifeos-reply: {{cmd.get('message')}}" }}]}},
        }}), flush=True)
        print(json.dumps({{"type": "prompt_result", "id": cmd.get("id"), "status": "completed"}}), flush=True)
""",
    )

    policy = PeersPolicy.load(role="admin", home_dir=home, environ={})
    mesh = OmpMeshClient(daemon_dir=tmp_path / "no-daemon")
    mgr = ManagedPeerManager(lifeos_bin=str(fake_lifeos))
    srv = create_server(policy=policy, mesh=mesh, manager=mgr)

    spawned = _tool_data(
        await srv.call_tool(
            "spawn_peer",
            {
                "harness": "lifeos-rpc",
                "cwd": str(lifeos_dir),
                "model": "claude-opus-4-6",
                "thinking": "high",
                "session_id": "lifeos-sid-001",
                "title": "lifeos-worker",
            },
        )
    )
    peer_id = spawned["peer_id"]
    assert peer_id.startswith("lifeos-rpc-")

    reply = _tool_data(
        await srv.call_tool(
            "send_peer",
            {"target": peer_id, "message": "daily brief", "mode": "prompt", "wait_reply": True},
        )
    )
    assert reply["target"] == peer_id
    assert reply["text"] == "lifeos-reply: daily brief"

    recorded = json.loads(record_path.read_text(encoding="utf-8"))
    argv = recorded["argv"]
    assert argv[:12] == [
        "--rpc",
        "--quiet",
        "--cwd",
        str(lifeos_dir.resolve()),
        "--session-id",
        "lifeos-sid-001",
        "--peers-role",
        "peer",
        "--no-session",
        "--no-title",
        "--no-judge",
        "--no-spotlight",
    ]
    assert "--only-mcp=local-tools" in argv
    assert "--name" in argv and argv[argv.index("--name") + 1] == "lifeos-worker"
    assert "--model=claude-opus-4-6" in argv
    assert "--thinking=high" in argv
    assert recorded["LIFEOS_NOTIFICATION_CHANNEL"] == "headless"
    assert recorded["OMP_VOICE"] == "0"
    assert recorded["frames"][0]["id"].startswith("req-")
    assert recorded["frames"][0]["type"] == "prompt"

    stopped = _tool_data(await srv.call_tool("stop_peer", {"peer_id": peer_id}))
    assert stopped["stopped"] is True


@pytest.mark.asyncio
async def test_omp_rpc_non_terminal_agent_end_and_stop_after_reader_failure(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    work_dir = home / "agent-shared" / "proj"
    work_dir.mkdir(parents=True)

    fake_omp = _write_exec(
        tmp_path / "fake-omp-nonterminal",
        """#!/usr/bin/env python3
import json, sys, time
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    cmd = json.loads(line)
    if cmd.get("type") in ("prompt", "steer", "follow_up"):
        print(json.dumps({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "intermediate"}]},
        }), flush=True)
        print(json.dumps({"type": "agent_end", "isTerminal": False}), flush=True)
        time.sleep(0.05)
        print(json.dumps({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "final-answer"}]},
        }), flush=True)
        print(json.dumps({"type": "prompt_result", "id": cmd.get("id"), "status": "completed"}), flush=True)
""",
    )

    policy = PeersPolicy.load(home_dir=home, environ={})
    mesh = OmpMeshClient(daemon_dir=tmp_path / "no-daemon")
    mgr = ManagedPeerManager(omp_bin=str(fake_omp))
    srv = create_server(policy=policy, mesh=mesh, manager=mgr)

    spawned = _tool_data(
        await srv.call_tool("spawn_peer", {"harness": "omp-rpc", "cwd": str(work_dir)})
    )
    peer_id = spawned["peer_id"]

    reply = _tool_data(
        await srv.call_tool(
            "send_peer",
            {"target": peer_id, "message": "go", "mode": "prompt", "wait_reply": True},
        )
    )
    assert reply["text"] == "final-answer"

    # Simulate a failed transport stdout reader task while the child process is still alive
    worker = mgr.workers[peer_id]
    worker.transport._closing_expected = True
    if worker.transport._stdout_task is not None:
        worker.transport._stdout_task.cancel()
        try:
            await worker.transport._stdout_task
        except asyncio.CancelledError:
            pass
    worker.transport._closing_expected = False

    async def _failing_reader() -> None:
        raise RuntimeError("simulated reader failure")

    worker.transport._stdout_task = asyncio.create_task(_failing_reader())
    await asyncio.sleep(0.02)
    assert worker.transport._stdout_task.done()
    assert worker.proc is not None and worker.proc.returncode is None

    stopped = _tool_data(await srv.call_tool("stop_peer", {"peer_id": peer_id}))
    assert stopped["stopped"] is True
    assert stopped["returncode"] is not None
    assert worker.transport.is_running is False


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
            # Duplicate PID already owned by gateway session principal-chat -> must be deduplicated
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
    gw_calls: list[tuple[str, str]] = []
    dagu_calls: list[tuple[str, str]] = []

    def gw_handler(req: httpx.Request) -> httpx.Response:
        gw_calls.append((req.method, req.url.path))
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

    def dagu_handler(req: httpx.Request) -> httpx.Response:
        dagu_calls.append((req.method, req.url.path))
        if req.method == "GET" and req.url.path == "/dagu/api/v1/dag-runs":
            return httpx.Response(
                200,
                json={
                    "dagRuns": [
                        {"name": "brief", "dagRunId": "run-1", "startedAt": "2026-12-07T18:00:00Z"}
                    ]
                },
            )
        if req.method == "GET" and req.url.path == "/dagu/api/v1/dag-runs/brief/run-1":
            return httpx.Response(
                200,
                json={
                    "dagRunDetails": {
                        "nodes": [
                            {
                                "statusLabel": "running",
                                "startedAt": "2026-12-07T18:00:01Z",
                                "step": {"name": "summarize", "script": "ephemeral-omp -p hi"},
                            }
                        ]
                    }
                },
            )
        if req.method == "POST" and req.url.path == "/dagu/api/v1/dag-runs/brief/run-1/stop":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    def pulse_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "ok", "uptime": 120})

    try:
        # 1. Limited (default): sees ALL agents, can only send to shared coding terminal
        mesh_lim = OmpMeshClient(daemon_dir=daemon_dir, title="lim", my_pid=61001)
        srv_lim = create_server(
            policy=PeersPolicy.load(home_dir=home, environ={}),
            mesh=mesh_lim,
            manager=ManagedPeerManager(),
            gateway_token="gw-tok",
            gateway_transport=httpx.MockTransport(gw_handler),
            dagu_transport=httpx.MockTransport(dagu_handler),
            pulse_transport=httpx.MockTransport(pulse_handler),
        )
        pol = _tool_data(await srv_lim.call_tool("peers_policy", {}))
        assert "scope" not in pol
        assert "allow_lifeos_delegate" not in pol
        assert "can_control_external" not in pol
        assert pol["role"] == "limited"
        assert pol["can_talk_to_lifeos"] is False
        assert pol["can_manage_gateway_sessions"] is False
        assert pol["can_signal_external"] is False

        listed_lim = _tool_data(await srv_lim.call_tool("list_peers", {}))
        assert listed_lim["caller"]["role"] == "limited"
        assert listed_lim["caller"]["can_talk_to_lifeos"] is False
        by_id = {a["id"]: a for a in listed_lim["agents"]}
        assert "pid:60003" not in by_id  # deduplicated into session:principal-chat
        assert by_id["session:principal-chat"]["type"] == "headless-harness"
        assert by_id["session:principal-chat"]["llm"] == "local"
        assert by_id["session:principal-chat"]["source"] == "60003/omp"
        assert by_id["session:principal-chat"]["meta"]["mesh_registered"] is True
        assert by_id["session:principal-chat"]["actions"] == []
        assert by_id["pid:60001"]["type"] == "interactive-terminal"
        assert by_id["pid:60001"]["source"] == "60001/omp"
        assert by_id["pid:60001"]["llm"] == "local"
        assert by_id["pid:60001"]["meta"]["legacy_type"] == "lifeos-terminal"
        assert by_id["pid:60001"]["actions"] == []
        assert by_id["pid:60002"]["type"] == "interactive-terminal"
        assert by_id["pid:60002"]["source"] == "60002/omp"
        assert by_id["pid:60002"]["meta"]["legacy_type"] == "omp-terminal"
        assert by_id["pid:60002"]["actions"] == ["send"]
        assert by_id["dagu:brief/run-1/summarize"]["type"] == "workflow"
        assert by_id["dagu:brief/run-1/summarize"]["source"] == "run-1/dagu"
        assert by_id["dagu:brief/run-1/summarize"]["llm"] == "local"
        assert by_id["dagu:brief/run-1/summarize"]["actions"] == []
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
            manager=ManagedPeerManager(),
            gateway_token="gw-tok",
            gateway_transport=httpx.MockTransport(gw_handler),
            dagu_transport=httpx.MockTransport(dagu_handler),
            pulse_transport=httpx.MockTransport(pulse_handler),
        )
        pol_peer = _tool_data(await srv_peer.call_tool("peers_policy", {}))
        assert pol_peer["role"] == "peer"
        assert pol_peer["can_talk_to_lifeos"] is True
        assert pol_peer["can_manage_gateway_sessions"] is False
        assert pol_peer["can_signal_external"] is False

        listed_peer = _tool_data(await srv_peer.call_tool("list_peers", {}))
        assert listed_peer["caller"]["role"] == "peer"
        assert listed_peer["caller"]["can_talk_to_lifeos"] is True
        by_id_p = {a["id"]: a for a in listed_peer["agents"]}
        assert by_id_p["session:principal-chat"]["actions"] == ["send"]
        assert by_id_p["pid:60001"]["actions"] == ["send"]
        assert by_id_p["pid:60002"]["actions"] == ["send"]
        assert by_id_p["dagu:brief/run-1/summarize"]["actions"] == []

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
        with pytest.raises(Exception, match="requires --role=coordinator or --role=admin"):
            await srv_peer.call_tool("stop_peer", {"peer_id": "dagu:brief/run-1/summarize"})
        with pytest.raises(Exception, match="cannot signal external"):
            await srv_peer.call_tool("stop_peer", {"peer_id": "pid:60001"})
        await mesh_peer.close()

        # 3. Coordinator: manages gateway sessions & Dagu runs, cannot os.kill terminals
        mesh_coord = OmpMeshClient(daemon_dir=daemon_dir, title="coord", my_pid=61002)
        srv_coord = create_server(
            policy=PeersPolicy.load(role="coordinator", home_dir=home, environ={}),
            mesh=mesh_coord,
            manager=ManagedPeerManager(),
            gateway_token="gw-tok",
            gateway_transport=httpx.MockTransport(gw_handler),
            dagu_transport=httpx.MockTransport(dagu_handler),
            pulse_transport=httpx.MockTransport(pulse_handler),
        )
        pol_coord = _tool_data(await srv_coord.call_tool("peers_policy", {}))
        assert pol_coord["role"] == "coordinator"
        assert pol_coord["can_talk_to_lifeos"] is True
        assert pol_coord["can_manage_gateway_sessions"] is True
        assert pol_coord["can_signal_external"] is False

        listed_coord = _tool_data(await srv_coord.call_tool("list_peers", {}))
        by_id_c = {a["id"]: a for a in listed_coord["agents"]}
        assert set(by_id_c["session:principal-chat"]["actions"]) == {
            "start",
            "stop",
            "abort",
            "send",
        }
        assert by_id_c["dagu:brief/run-1/summarize"]["actions"] == ["stop"]
        assert by_id_c["pid:60001"]["actions"] == ["send"]  # no abort/stop on interactive terminal

        started = _tool_data(
            await srv_coord.call_tool("start_peer", {"peer_id": "session:principal-chat"})
        )
        assert started["active"] is True
        sent = _tool_data(
            await srv_coord.call_tool(
                "send_peer",
                {"target": "session:principal-chat", "message": "hello"},
            )
        )
        assert sent["text"] == "gw-ok"
        aborted = _tool_data(
            await srv_coord.call_tool("abort_peer", {"peer_id": "session:principal-chat"})
        )
        assert aborted["aborted"] is True
        stopped = _tool_data(
            await srv_coord.call_tool("stop_peer", {"peer_id": "session:principal-chat"})
        )
        assert stopped["closed"] is True
        dagu_stopped = _tool_data(
            await srv_coord.call_tool("stop_peer", {"peer_id": "dagu:brief/run-1/summarize"})
        )
        assert dagu_stopped["stopped"] is True
        assert ("POST", "/dagu/api/v1/dag-runs/brief/run-1/stop") in dagu_calls

        with pytest.raises(Exception, match="cannot signal external"):
            await srv_coord.call_tool("stop_peer", {"peer_id": "pid:60001"})
        await mesh_coord.close()

        # 4. Admin: full access including abort/stop actions on external terminals
        mesh_admin = OmpMeshClient(daemon_dir=daemon_dir, title="admin", my_pid=61003)
        srv_admin = create_server(
            policy=PeersPolicy.load(role="admin", home_dir=home, environ={}),
            mesh=mesh_admin,
            manager=ManagedPeerManager(),
            gateway_token="gw-tok",
            gateway_transport=httpx.MockTransport(gw_handler),
            dagu_transport=httpx.MockTransport(dagu_handler),
            pulse_transport=httpx.MockTransport(pulse_handler),
        )
        pol_admin = _tool_data(await srv_admin.call_tool("peers_policy", {}))
        assert pol_admin["role"] == "admin"
        assert pol_admin["can_talk_to_lifeos"] is True
        assert pol_admin["can_manage_gateway_sessions"] is True
        assert pol_admin["can_signal_external"] is True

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
        assert by_id_a["dagu:brief/run-1/summarize"]["actions"] == ["stop"]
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
        manager=ManagedPeerManager(),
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
async def test_limited_blocks_spawn_lifeos_rpc_and_fail_closed_send_peer(tmp_path: Path) -> None:
    """D3-1 & D3-2: limited role cannot spawn lifeos-rpc or message lifeos/outside/unknown peers."""
    home = tmp_path / "home"
    shared_dir = home / "agent-shared" / "proj"
    outside_dir = home / "outside"
    shared_dir.mkdir(parents=True)
    outside_dir.mkdir(parents=True)

    daemon_dir = tmp_path / "daemon"
    initial_peers = [
        {
            # Arbitrary-CWD lifeos peer (cwd is under agent-shared, but title contains 'lifeos')
            "pid": 71001,
            "project": str(shared_dir),
            "cwd": str(shared_dir),
            "status": "idle",
            "title": "lifeos-arbitrary",
        },
        {
            # Peer working outside allowed_cwds
            "pid": 71002,
            "project": str(outside_dir),
            "cwd": str(outside_dir),
            "status": "idle",
            "title": "outside-omp",
        },
        {
            # Peer with empty cwd
            "pid": 71003,
            "project": "",
            "cwd": "",
            "status": "idle",
            "title": "no-cwd-omp",
        },
        {
            # Legitimate shared coding peer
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
        srv = create_server(policy=policy, mesh=mesh, manager=ManagedPeerManager())

        # D3-1: limited cannot spawn lifeos-rpc even with cwd under ~/agent-shared
        with pytest.raises(Exception, match="Spawning 'lifeos-rpc' is blocked for role 'limited'"):
            await srv.call_tool("spawn_peer", {"harness": "lifeos-rpc", "cwd": str(shared_dir)})

        # D3-2: list_peers actions[] fail closed for lifeos title, outside cwd, and missing cwd
        listed = _tool_data(await srv.call_tool("list_peers", {}))
        by_id = {a["id"]: a for a in listed["agents"]}
        assert by_id["pid:71001"]["actions"] == []
        assert by_id["pid:71002"]["actions"] == []
        assert by_id["pid:71003"]["actions"] == []
        assert by_id["pid:71004"]["actions"] == ["send"]

        # D3-2: send_peer rejects arbitrary-CWD lifeos, outside cwd, missing cwd, and unknown PID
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
    """D3-4 & D3-9: stop_peer('pulse') resolves live PID and admin cannot signal unlisted PIDs."""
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
        manager=ManagedPeerManager(),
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
        manager=ManagedPeerManager(),
    )
    with pytest.raises(Exception, match="requires --role=admin"):
        await srv_coord.call_tool("stop_peer", {"peer_id": "pulse"})


@pytest.mark.asyncio
async def test_malformed_session_and_dagu_ids_rejected(tmp_path: Path) -> None:
    """D3-3: path traversal and malformed session:/dagu: IDs are rejected before HTTP dispatch."""
    http_calls: list[str] = []

    def _fail_handler(req: httpx.Request) -> httpx.Response:
        http_calls.append(str(req.url))
        return httpx.Response(200, json={"ok": True})

    srv = create_server(
        policy=PeersPolicy.load(role="coordinator", home_dir=tmp_path, environ={}),
        mesh=OmpMeshClient(daemon_dir=tmp_path / "no-daemon"),
        manager=ManagedPeerManager(),
        gateway_transport=httpx.MockTransport(_fail_handler),
        dagu_transport=httpx.MockTransport(_fail_handler),
    )

    for bad_session in ("session:.", "session:..", "session:foo/bar", "session:foo%2fbar"):
        with pytest.raises(Exception):
            await srv.call_tool("start_peer", {"peer_id": bad_session})
        with pytest.raises(Exception):
            await srv.call_tool("stop_peer", {"peer_id": bad_session})
        with pytest.raises(Exception):
            await srv.call_tool("send_peer", {"target": bad_session, "message": "hi"})

    for bad_dagu in ("dagu:../run-1", "dagu:./run-1", "dagu:dag/..", "dagu:dag%2f1/run-1"):
        with pytest.raises(Exception):
            await srv.call_tool("stop_peer", {"peer_id": bad_dagu})

    assert http_calls == []


@pytest.mark.asyncio
async def test_mesh_disconnect_unblocks_reply_waiters(tmp_path: Path) -> None:
    """D3-5: dropping daemon.sock connection fails pending _reply_waiters immediately."""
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
                    # Disconnect immediately without sending a reply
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


@pytest.mark.asyncio
async def test_managed_worker_send_serializes_concurrent_turns(tmp_path: Path) -> None:
    """D3-5: per-worker lock serializes concurrent send() calls without clobbering state."""
    work_dir = tmp_path / "agent-shared" / "proj"
    work_dir.mkdir(parents=True)

    fake_omp = _write_exec(
        tmp_path / "fake-omp-serial",
        """#!/usr/bin/env python3
import json, sys, time
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    cmd = json.loads(line)
    if cmd.get("type") in ("prompt", "steer", "follow_up"):
        time.sleep(0.05)
        msg = cmd.get("message", "")
        print(json.dumps({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": f"reply:{msg}"}]},
        }), flush=True)
        print(json.dumps({"type": "prompt_result", "id": cmd.get("id"), "status": "completed"}), flush=True)
""",
    )

    mgr = ManagedPeerManager(omp_bin=str(fake_omp))
    worker = await mgr.spawn(harness="omp-rpc", cwd=work_dir)
    try:
        r1, r2 = await asyncio.gather(
            mgr.send(peer_id=worker.peer_id, message="first", mode="prompt", wait_reply=True),
            mgr.send(peer_id=worker.peer_id, message="second", mode="prompt", wait_reply=True),
        )
        assert r1["text"] == "reply:first"
        assert r2["text"] == "reply:second"
    finally:
        await mgr.stop(worker.peer_id)


def test_peers_package_split_and_shared_omp_mesh() -> None:
    """Verify peers-mcp is a modular package delegating daemon.sock transport to mypai.omp_mesh."""
    import mypai.mcp.peers as peers_pkg
    from mypai.mcp.peers import discovery, mesh, policy, server, workers
    from mypai.omp_mesh import OmpMeshClient as SharedOmpMeshClient

    assert peers_pkg.__file__ is not None
    assert Path(peers_pkg.__file__).name == "__init__.py"
    assert issubclass(mesh.OmpMeshClient, SharedOmpMeshClient)
    assert peers_pkg.PeersPolicy is policy.PeersPolicy
    assert peers_pkg.OmpMeshClient is mesh.OmpMeshClient
    assert peers_pkg.ManagedPeerManager is workers.ManagedPeerManager
    assert peers_pkg._build_unified_agents is discovery._build_unified_agents
    assert peers_pkg.create_server is server.create_server
    assert peers_pkg.main is server.main


@pytest.mark.asyncio
async def test_send_peer_session_timeout_seconds_sender_202_and_read_inbox(tmp_path: Path) -> None:
    """Phase 12 T5: timeout_seconds key, X-MyPAI-Peer-Sender + sender, 202 Accepted, read_inbox turns."""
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
        manager=ManagedPeerManager(),
        gateway_token="gw-tok",
        gateway_transport=httpx.MockTransport(gw_handler),
    )

    # HTTP 202 Accepted returns structured non-error payload with turn_id & partial_text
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

    # read_inbox(peer_id="session:lifeos-ops", turn_id=...) fetches single tracked turn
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

    # read_inbox(peer_id="session:lifeos-ops") fetches recent turns list
    listed = _tool_data(
        await srv.call_tool(
            "read_inbox",
            {"peer_id": "session:lifeos-ops", "limit": 5},
        )
    )
    assert listed["session"] == "lifeos-ops"
    assert len(listed["turns"]) == 1
    assert listed["turns"][0]["turn_id"] == turn_id

    # Path traversal in turn_id is rejected before HTTP dispatch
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
        manager=ManagedPeerManager(),
        gateway_token="gw-tok",
        gateway_transport=httpx.MockTransport(gw_handler),
    )
    with pytest.raises(Exception, match="blocked for role 'limited'"):
        await srv_lim.call_tool("read_inbox", {"peer_id": "session:lifeos-ops"})


@pytest.mark.asyncio
async def test_managed_worker_timeout_does_not_wedge_and_delivers_to_inbox(tmp_path: Path) -> None:
    """Managed omp-rpc worker timeout returns status=running and delivers final text to inbox."""
    work_dir = tmp_path / "agent-shared" / "proj"
    work_dir.mkdir(parents=True)

    slow_omp = _write_exec(
        tmp_path / "fake-omp-slow",
        """#!/usr/bin/env python3
import json, sys, time
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    cmd = json.loads(line)
    if cmd.get("type") in ("prompt", "steer", "follow_up"):
        msg = cmd.get("message", "")
        print(json.dumps({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "partial"}]},
        }), flush=True)
        time.sleep(0.25)
        print(json.dumps({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": f"done:{msg}"}]},
        }), flush=True)
        print(json.dumps({"type": "prompt_result", "id": cmd.get("id"), "status": "completed"}), flush=True)
""",
    )

    mgr = ManagedPeerManager(omp_bin=str(slow_omp))
    worker = await mgr.spawn(harness="omp-rpc", cwd=work_dir)
    try:
        res = await mgr.send(
            peer_id=worker.peer_id,
            message="slow-job",
            mode="prompt",
            wait_reply=True,
            timeout_s=0.08,
        )
        assert res["status"] == "running"
        assert worker.status == "running"

        for _ in range(30):
            if worker.status == "idle":
                break
            await asyncio.sleep(0.03)
        assert worker.status == "idle"
        msgs = mgr.read_worker_messages(worker.peer_id, clear=True)
        assert msgs and msgs[-1]["text"] == "done:slow-job"
    finally:
        await mgr.stop(worker.peer_id)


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
    mgr = ManagedPeerManager()
    policy = PeersPolicy.load(role="admin", home_dir=home, environ={})
    srv = create_server(policy=policy, mesh=mesh, manager=mgr)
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
