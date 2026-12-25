"""MCP tool handlers and CLI entrypoint for peers-mcp (live conversational peers only)."""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from mypai.defaults import (
    DEFAULT_PULSE_BASE_URL,
    resolve_gateway_token,
    resolve_gateway_url,
)
from mypai.http_clients import GatewayClient
from mypai.mcp.peers import discovery
from mypai.mcp.peers.mesh import DEFAULT_OMP_DAEMON_DIR, OmpMeshClient
from mypai.mcp.peers.policy import (
    PEER_ADDR_RE,
    SESSION_ADDR_RE,
    VALID_ROLES,
    PeersPolicy,
    _validate_path_segment,
)


def _get_host_process_scanner() -> Callable[[], Awaitable[list[dict[str, Any]]]]:
    """Resolve host process scanner, honoring monkeypatches on either package root or discovery."""
    pkg = sys.modules.get("mypai.mcp.peers")
    if pkg is not None:
        override = getattr(pkg, "_scan_host_processes_async", None)
        if callable(override) and override is not discovery._scan_host_processes_async:
            return override
    return discovery._scan_host_processes_async


def create_server(
    *,
    policy: PeersPolicy,
    mesh: OmpMeshClient,
    pulse_url: str = DEFAULT_PULSE_BASE_URL,
    pulse_transport: httpx.AsyncBaseTransport | None = None,
    gateway_url: str | None = None,
    gateway_token: str | None = None,
    gateway_transport: httpx.AsyncBaseTransport | None = None,
) -> MCPServer:
    resolved_gateway_url = resolve_gateway_url(gateway_url)
    resolved_gateway_token = gateway_token if gateway_token is not None else resolve_gateway_token()

    @asynccontextmanager
    async def _lifespan(_server: MCPServer) -> AsyncGenerator[None]:
        # Eagerly join daemon.sock on startup and keep reconnecting if daemon.sock restarts.
        try:
            await mesh.ensure_connected()
        except Exception:
            pass

        async def _mesh_keepalive() -> None:
            while True:
                await asyncio.sleep(15.0)
                try:
                    await mesh.ensure_connected()
                except Exception:
                    pass

        keepalive_task = asyncio.create_task(_mesh_keepalive(), name="peers-mcp-mesh-keepalive")
        try:
            yield
        finally:
            keepalive_task.cancel()
            try:
                await keepalive_task
            except asyncio.CancelledError:
                pass
            await mesh.close()

    server = MCPServer(
        name="peers-mcp",
        instructions=(
            "Live cross-harness conversational peer visibility (`list_peers` returns a flat "
            "ps-like `agents[]` list with role-computed `actions[]`) and steering across live "
            "omp/lifeos terminals (`pid:<N>` via daemon.sock) and mypai-gateway named sessions "
            "(`session:<name>`). Durable/background one-shots belong on workflow-mcp."
        ),
        lifespan=_lifespan,
    )

    def _peer_sender_identity() -> str:
        pid = mesh.my_pid if getattr(mesh, "my_pid", None) else os.getpid()
        title = (getattr(mesh, "title", "") or "peers-mcp").strip() or "peers-mcp"
        return f"{pid}/{title}"

    async def _gateway_request(
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        try:
            async with GatewayClient(
                base_url=resolved_gateway_url,
                bearer_token=resolved_gateway_token,
                peers_role=policy.role,
                timeout=timeout,
                transport=gateway_transport,
            ) as client:
                return await client.request(
                    method,
                    path,
                    json_body=json_body,
                    params=params,
                    headers=extra_headers,
                    timeout=timeout,
                )
        except httpx.HTTPStatusError as exc:
            detail = exc.response.text.strip()[:400]
            raise ToolError(f"mypai-gateway HTTP {exc.response.status_code}: {detail}") from exc
        except httpx.HTTPError as exc:
            url = f"{resolved_gateway_url}/{path.lstrip('/')}"
            raise ToolError(f"mypai-gateway unreachable at {url}: {exc}") from exc

    @server.tool(
        name="peers_policy",
        description=(
            "Inspect active peers-mcp role, capabilities, allowed_cwds, and mesh status.\n"
            "Example: {}"
        ),
    )
    async def peers_policy() -> dict[str, Any]:
        mesh_ok = await mesh.ensure_connected()
        return {
            "role": policy.role,
            "can_talk_to_lifeos": policy.is_lifeos_allowed(),
            "can_manage_gateway_sessions": policy.can_manage_gateway_sessions(),
            "can_signal_external": policy.can_signal_external(),
            "allowed_cwds": [str(p) for p in policy.allowed_cwds],
            "private_root": str(policy.private_root),
            "mesh_connected": mesh_ok,
            "mesh_pid": mesh.my_pid,
            "mesh_name": mesh.title,
            "mesh_error": mesh.last_error,
        }

    @server.tool(
        name="list_peers",
        description=(
            "Unified ps-like operational visibility across live conversational peers: "
            "live omp/lifeos/antigravity-bridge terminals (`pid:<N>` on daemon.sock), "
            "mypai-gateway named sessions (`session:<name>`), and Pulse. Each entry includes "
            "role-computed `actions[]`.\n"
            "Example: {}"
        ),
    )
    async def list_peers() -> dict[str, Any]:
        scanner = _get_host_process_scanner()
        mesh_ok, gateway_res, active_gui_turns, host_processes, pulse_health = await asyncio.gather(
            mesh.ensure_connected(),
            discovery._query_gateway_sessions_async(
                resolved_gateway_url,
                gateway_token=resolved_gateway_token,
                transport=gateway_transport,
            ),
            discovery._query_gateway_active_gui_turns_async(
                resolved_gateway_url,
                gateway_token=resolved_gateway_token,
                transport=gateway_transport,
            ),
            scanner(),
            discovery._query_pulse_health_async(pulse_url, transport=pulse_transport),
        )
        mesh_peers = [p for pid, p in sorted(mesh.peers.items()) if pid != mesh.my_pid]
        gw_reachable, gw_sessions, gw_auth_err = gateway_res
        agents = discovery._build_unified_agents(
            policy=policy,
            mesh_peers=mesh_peers,
            gateway_reachable=gw_reachable,
            gateway_sessions=gw_sessions,
            gateway_auth_error=gw_auth_err,
            host_processes=host_processes,
            pulse_health=pulse_health,
            active_gui_turns=active_gui_turns,
        )
        return {
            "caller": {
                "role": policy.role,
                "can_talk_to_lifeos": policy.is_lifeos_allowed(),
                "mesh_connected": mesh_ok,
                "mesh_pid": mesh.my_pid,
                "mesh_name": mesh.title,
                "inbox_count": len(mesh.inbox),
            },
            "agents": agents,
        }

    @server.tool(
        name="send_peer",
        description=(
            "Send a live message/steer to a live peer: an omp/lifeos terminal (`pid:<N>` or "
            "`<N>/<subagent>`) or a mypai-gateway named session (`session:<name>`). "
            '`mode` defaults to `"prompt"` (normal turn; use `"steer"` to interrupt an active turn '
            'or `"follow_up"` to queue after the current turn). `timeout_s` is bounded to 5..1800s.\n'
            'Example: {"target": "session:lifeos-ops", "message": "Summarize PIM status", "mode": "prompt", "wait_reply": true}\n'
            'Steer example: {"target": "session:lifeos-ops", "message": "Focus only on unread mail", "mode": "steer", "wait_reply": false}\n'
            'Terminal example: {"target": "pid:42002", "message": "Report test status", "wait_reply": true, "timeout_s": 60}'
        ),
    )
    async def send_peer(
        target: str,
        message: str,
        mode: Literal["prompt", "steer", "follow_up"] = "prompt",
        wait_reply: bool = True,
        timeout_s: int = 60,
    ) -> dict[str, Any]:
        if not message.strip():
            raise ToolError("message must not be empty")
        target = target.strip()
        bounded_timeout = float(max(5, min(timeout_s, 1800)))

        sess_match = SESSION_ADDR_RE.match(target)
        if sess_match:
            if not policy.is_lifeos_allowed():
                raise ToolError(
                    f"Messaging gateway session '{target}' is blocked for role '{policy.role}'. "
                    "Requires --role=peer, coordinator, or admin."
                )
            sess_name = _validate_path_segment(sess_match.group(1), "session name")
            sender_id = _peer_sender_identity()
            data = await _gateway_request(
                "POST",
                f"/v1/sessions/{sess_name}/send",
                json_body={
                    "message": message,
                    "mode": mode,
                    "wait_reply": wait_reply,
                    "timeout_seconds": int(bounded_timeout),
                    "sender": sender_id,
                },
                extra_headers={"X-MyPAI-Peer-Sender": sender_id},
                timeout=bounded_timeout + 15.0 if wait_reply else 30.0,
            )
            if data.get("status") == "running":
                result = dict(data)
                result["status"] = "running"
                result.setdefault("session", result.get("name") or sess_name)
                result.setdefault("name", result["session"])
                result.setdefault("turn_id", None)
                partial = result.get("partial_text")
                if partial is None:
                    partial = result.get("text", "")
                result["partial_text"] = partial
                result.setdefault("text", partial)
                return result
            return data

        m = PEER_ADDR_RE.match(target)
        if not m:
            raise ToolError(
                f"Unknown peer target '{target}'. Pass a gateway named session "
                "('session:<name>') or live omp PID ('pid:<N>' / '<N>')."
            )
        to_pid = int(m.group(1))
        subagent = m.group(2)

        await mesh.ensure_connected()
        peer_info = mesh.peers.get(to_pid)
        policy.check_peer_target(peer_info, target=target)

        return await mesh.send(
            to_pid=to_pid,
            body=message,
            subagent=subagent,
            wait_reply=wait_reply,
            timeout_s=bounded_timeout,
        )

    @server.tool(
        name="read_inbox",
        description=(
            "Read peer messages in one of three modes:\n"
            '1. Mesh inbox (`peer_id=""`, default): read incoming daemon.sock replies (`clear=true` drains, `clear=false` peeks).\n'
            '2. Session turn list (`peer_id="session:<name>"`, empty `turn_id`): list up to `limit` (1..100) recent tracked turns.\n'
            '3. Single tracked turn (`peer_id="session:<name>"`, `turn_id="TN-..."`): fetch exact turn status and result.\n'
            'Example: {"peer_id": "session:lifeos-ops", "turn_id": "TN-019..."}\n'
            'Mesh example: {"clear": false}'
        ),
    )
    async def read_inbox(
        peer_id: str = "",
        clear: bool = True,
        turn_id: str = "",
        limit: int = 20,
    ) -> dict[str, Any]:
        target = peer_id.strip()
        tid = turn_id.strip()
        if target:
            sess_match = SESSION_ADDR_RE.match(target)
            if not sess_match:
                raise ToolError(
                    f"read_inbox only supports daemon.sock mesh (empty peer_id) or gateway "
                    f"sessions ('session:<name>'), got '{target}'."
                )
            if not policy.is_lifeos_allowed():
                raise ToolError(
                    f"Reading turns for gateway session '{target}' is blocked for role '{policy.role}'. "
                    "Requires --role=peer, coordinator, or admin."
                )
            sess_name = _validate_path_segment(sess_match.group(1), "session name")
            if tid:
                encoded_tid = _validate_path_segment(tid, "turn id")
                turn = await _gateway_request(
                    "GET",
                    f"/v1/sessions/{sess_name}/turns/{encoded_tid}",
                    timeout=15.0,
                )
                return {
                    "source": target,
                    "session": sess_name,
                    "turn": turn,
                    "messages": [turn],
                }
            bounded_limit = max(1, min(int(limit), 100))
            data = await _gateway_request(
                "GET",
                f"/v1/sessions/{sess_name}/turns",
                params={"limit": bounded_limit},
                timeout=15.0,
            )
            turns = data.get("turns", []) if isinstance(data, dict) else []
            return {
                "source": target,
                "session": sess_name,
                "turns": turns,
                "messages": turns,
            }
        return {"source": "omp-daemon-mesh", "messages": mesh.read_inbox(clear=clear)}

    @server.tool(
        name="start_peer",
        description=(
            "Start a configured mypai-gateway named session (`session:<name>`) via authenticated "
            "POST /v1/sessions/{name}/start (requires role `coordinator` or `admin`).\n"
            'Example: {"peer_id": "session:principal-chat"}'
        ),
    )
    async def start_peer(peer_id: str) -> dict[str, Any]:
        target = peer_id.strip()
        sess_match = SESSION_ADDR_RE.match(target)
        if not sess_match:
            raise ToolError(
                f"start_peer only supports gateway named sessions ('session:<name>'), got '{target}'."
            )
        if not policy.can_manage_gateway_sessions():
            raise ToolError(
                f"Role '{policy.role}' cannot start gateway session '{target}'; "
                "requires --role=coordinator or --role=admin."
            )
        sess_name = _validate_path_segment(sess_match.group(1), "session name")
        return await _gateway_request("POST", f"/v1/sessions/{sess_name}/start", timeout=30.0)

    async def _known_external_pids() -> set[int]:
        await mesh.ensure_connected()
        pids: set[int] = {pid for pid in mesh.peers if pid != mesh.my_pid}
        scanner = _get_host_process_scanner()
        for proc in await scanner():
            pid = proc.get("pid")
            if isinstance(pid, int):
                pids.add(pid)
        return pids

    def _signal_external_peer(
        target: str,
        sig: signal.Signals,
        *,
        known_pids: set[int] | None = None,
        peer_id_override: str | None = None,
    ) -> dict[str, Any]:
        if not policy.can_signal_external():
            raise ToolError(
                f"Role '{policy.role}' cannot signal external OS processes ('{target}'); "
                "use --role=admin to abort/stop external peers."
            )
        m = PEER_ADDR_RE.match(target)
        if not m:
            raise ToolError(
                f"Cannot signal '{target}': pass a gateway session ('session:<name>') "
                "or external PID ('pid:<N>' / '<N>')."
            )
        pid = int(m.group(1))
        if pid <= 1 or pid == os.getpid():
            raise ToolError(f"Refusing to signal protected PID {pid}.")
        if known_pids is not None and pid not in known_pids:
            raise ToolError(
                f"Refusing to signal unlisted external PID {pid}. "
                "Only peers visible in list_peers may be signaled."
            )
        try:
            os.kill(pid, sig)
        except ProcessLookupError as exc:
            raise ToolError(f"External peer PID {pid} is not running.") from exc
        except PermissionError as exc:
            raise ToolError(f"Permission denied signaling PID {pid}.") from exc
        return {
            "peer_id": peer_id_override or target,
            "pid": pid,
            "status": "signaled",
            "signal": sig.name,
            "role": policy.role,
        }

    @server.tool(
        name="abort_peer",
        description=(
            "Cancel an in-flight turn on a mypai-gateway named session (`session:<name>`, "
            "role `coordinator`/`admin`), or send SIGINT to an external PID (`pid:<N>`, role `admin`).\n"
            'Example: {"peer_id": "session:principal-chat"}'
        ),
    )
    async def abort_peer(peer_id: str) -> dict[str, Any]:
        target = peer_id.strip()
        sess_match = SESSION_ADDR_RE.match(target)
        if sess_match:
            if not policy.can_manage_gateway_sessions():
                raise ToolError(
                    f"Role '{policy.role}' cannot abort gateway session '{target}'; "
                    "requires --role=coordinator or --role=admin."
                )
            sess_name = _validate_path_segment(sess_match.group(1), "session name")
            return await _gateway_request("POST", f"/v1/sessions/{sess_name}/abort", timeout=15.0)
        known = await _known_external_pids() if policy.can_signal_external() else None
        return _signal_external_peer(target, signal.SIGINT, known_pids=known)

    @server.tool(
        name="stop_peer",
        description=(
            "Gracefully stop a live peer or service. Supported `peer_id` targets:\n"
            "- `session:<name>`: stop a mypai-gateway named session (requires role `coordinator` or `admin`).\n"
            '- `"pulse"`: send SIGTERM to the running `lifeos-pulse` service process (requires role `admin`).\n'
            "- `pid:<N>` (or `<N>`): send SIGTERM to an external peer PID listed in `list_peers` (requires role `admin`).\n"
            'Example: {"peer_id": "session:principal-chat"} or {"peer_id": "pulse"}'
        ),
    )
    async def stop_peer(peer_id: str) -> dict[str, Any]:
        target = peer_id.strip()
        sess_match = SESSION_ADDR_RE.match(target)
        if sess_match:
            if not policy.can_manage_gateway_sessions():
                raise ToolError(
                    f"Role '{policy.role}' cannot stop gateway session '{target}'; "
                    "requires --role=coordinator or --role=admin."
                )
            sess_name = _validate_path_segment(sess_match.group(1), "session name")
            return await _gateway_request("POST", f"/v1/sessions/{sess_name}/stop", timeout=30.0)
        if target == "pulse":
            if not policy.can_signal_external():
                raise ToolError(
                    f"Role '{policy.role}' cannot stop external service 'pulse'; "
                    "requires --role=admin."
                )
            scanner = _get_host_process_scanner()
            host_procs = await scanner()
            pulse_proc = next((p for p in host_procs if p.get("kind") == "pulse"), None)
            if pulse_proc is None:
                raise ToolError("External service 'pulse' is not running.")
            pulse_pid = int(pulse_proc["pid"])
            return _signal_external_peer(
                f"pid:{pulse_pid}",
                signal.SIGTERM,
                known_pids={pulse_pid},
                peer_id_override="pulse",
            )
        known = await _known_external_pids() if policy.can_signal_external() else None
        return _signal_external_peer(target, signal.SIGTERM, known_pids=known)

    return server


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="peers-mcp cross-harness stdio MCP server")
    parser.add_argument(
        "--role",
        choices=VALID_ROLES,
        default=None,
        help=(
            "Monotonic trust role: limited, peer, coordinator, or admin "
            "(default: PEERS_ROLE env, else limited)."
        ),
    )
    parser.add_argument(
        "--title",
        default="peers-mcp",
        help="Mesh peer title advertised on daemon.sock (default: peers-mcp).",
    )
    parser.add_argument(
        "--daemon-dir",
        default=os.environ.get("OMP_DAEMON_DIR", DEFAULT_OMP_DAEMON_DIR),
        help="Path to omp daemon runtime directory (default: ~/.omp/run/daemon).",
    )
    parser.add_argument(
        "--pulse-url",
        default=os.environ.get("LIFEOS_PULSE_URL", DEFAULT_PULSE_BASE_URL),
        help="LifeOS Pulse base URL (default: $LIFEOS_PULSE_URL or configured loopback default).",
    )
    parser.add_argument(
        "--gateway-url",
        default=None,
        help="mypai-gateway base URL (default: $PRINCIPAL_GATEWAY_URL or configured loopback default).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    policy = PeersPolicy.load(role=args.role)
    mesh = OmpMeshClient(
        daemon_dir=Path(args.daemon_dir).expanduser(),
        title=args.title,
    )
    server = create_server(
        policy=policy,
        mesh=mesh,
        pulse_url=args.pulse_url,
        gateway_url=args.gateway_url,
    )
    server.run(transport="stdio")
