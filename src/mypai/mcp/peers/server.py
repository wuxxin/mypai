"""MCP tool handlers and CLI entrypoint for peers-mcp."""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from mypai.defaults import (
    DEFAULT_DAGU_BASE_URL,
    DEFAULT_PULSE_BASE_URL,
)
from mypai.defaults import (
    DEFAULT_GATEWAY_URL as DEFAULT_GATEWAY_BASE_URL,
)
from mypai.mcp.peers import discovery
from mypai.mcp.peers.mesh import DEFAULT_OMP_DAEMON_DIR, OmpMeshClient
from mypai.mcp.peers.policy import (
    DAGU_ADDR_RE,
    PEER_ADDR_RE,
    SESSION_ADDR_RE,
    VALID_ROLES,
    PeersPolicy,
    _validate_path_segment,
)
from mypai.mcp.peers.workers import (
    ManagedPeerManager,
    parse_agy_stream_json_stdout,
    parse_omp_json_stdout,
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
    manager: ManagedPeerManager,
    pulse_url: str = DEFAULT_PULSE_BASE_URL,
    pulse_transport: httpx.AsyncBaseTransport | None = None,
    dagu_url: str = DEFAULT_DAGU_BASE_URL,
    dagu_username: str = "",
    dagu_password: str = "",
    dagu_transport: httpx.AsyncBaseTransport | None = None,
    gateway_url: str = DEFAULT_GATEWAY_BASE_URL,
    gateway_token: str = "",
    gateway_transport: httpx.AsyncBaseTransport | None = None,
) -> MCPServer:
    @asynccontextmanager
    async def _lifespan(_server: MCPServer) -> AsyncGenerator[None]:
        # Eagerly join daemon.sock on startup so peers (e.g. antigravity-bridge) appear immediately.
        try:
            await mesh.ensure_connected()
        except Exception:
            pass
        try:
            yield
        finally:
            await manager.stop_all()
            await mesh.close()

    server = MCPServer(
        name="peers-mcp",
        instructions=(
            "Unified cross-harness peer visibility (`list_peers` returns a flat ps-like `agents[]` "
            "list with role-computed `actions[]`), live steering (omp daemon.sock mesh, gateway "
            "named sessions, omp-rpc/lifeos-rpc/agy-acp workers), and single-shot delegation."
        ),
        lifespan=_lifespan,
    )

    def _peer_sender_identity() -> str:
        pid = mesh.my_pid if getattr(mesh, "my_pid", None) else os.getpid()
        title = (getattr(mesh, "title", "") or "peers-mcp").strip() or "peers-mcp"
        return f"{pid}/{title}"

    async def _gateway_request_raw(
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> tuple[int, dict[str, Any]]:
        url = f"{gateway_url.rstrip('/')}{path}"
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if gateway_token:
            headers["Authorization"] = f"Bearer {gateway_token}"
        if extra_headers:
            headers.update(extra_headers)
        async with httpx.AsyncClient(timeout=timeout, transport=gateway_transport) as client:
            try:
                resp = await client.request(method, url, json=json_body, headers=headers)
            except httpx.HTTPError as exc:
                raise ToolError(f"Principal gateway unreachable at {url}: {exc}") from exc
        if resp.status_code >= 400:
            detail = resp.text.strip()[:400]
            raise ToolError(f"Principal gateway HTTP {resp.status_code}: {detail}")
        payload = resp.json() if resp.content else {"ok": True}
        return resp.status_code, payload if isinstance(payload, dict) else {"result": payload}

    async def _gateway_request(
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        _, payload = await _gateway_request_raw(
            method,
            path,
            json_body=json_body,
            extra_headers=extra_headers,
            timeout=timeout,
        )
        return payload

    async def _dagu_stop_run(dag_name: str, run_id: str) -> dict[str, Any]:
        encoded_dag = _validate_path_segment(dag_name, "dag name")
        encoded_run = _validate_path_segment(run_id, "run id")
        url = f"{dagu_url.rstrip('/')}/api/v1/dag-runs/{encoded_dag}/{encoded_run}/stop"
        auth = (
            httpx.BasicAuth(dagu_username, dagu_password)
            if dagu_username and dagu_password
            else None
        )
        async with httpx.AsyncClient(timeout=15.0, auth=auth, transport=dagu_transport) as client:
            try:
                resp = await client.post(url)
            except httpx.HTTPError as exc:
                raise ToolError(f"Dagu unreachable at {url}: {exc}") from exc
        if resp.status_code >= 400:
            raise ToolError(f"Dagu stop failed HTTP {resp.status_code}: {resp.text.strip()[:300]}")
        return {
            "peer_id": f"dagu:{dag_name}/{run_id}",
            "stopped": True,
            "dag": dag_name,
            "run_id": run_id,
        }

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
            "managed_workers": len(manager.workers),
        }

    @server.tool(
        name="list_peers",
        description=(
            "Unified ps-like operational visibility across ALL agents: live omp/lifeos terminals, "
            "managed omp-rpc/lifeos-rpc/agy-acp workers, gateway named sessions (`session:<name>`), "
            "running Dagu workflow LLM steps (`dagu:<dag>/<run>/<step>`), Pulse, and antigravity-gui. "
            "Each entry includes role-computed `actions[]`.\n"
            "Example: {}"
        ),
    )
    async def list_peers() -> dict[str, Any]:
        scanner = _get_host_process_scanner()
        (
            mesh_ok,
            workflow_llm_calls,
            gateway_res,
            host_processes,
            pulse_health,
        ) = await asyncio.gather(
            mesh.ensure_connected(),
            discovery._query_running_dagu_llm_calls_async(
                dagu_url,
                username=dagu_username,
                password=dagu_password,
                transport=dagu_transport,
            ),
            discovery._query_gateway_sessions_async(
                gateway_url,
                gateway_token=gateway_token,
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
            managed_workers=list(manager.workers.values()),
            gateway_reachable=gw_reachable,
            gateway_sessions=gw_sessions,
            gateway_auth_error=gw_auth_err,
            workflow_llm_calls=workflow_llm_calls,
            host_processes=host_processes,
            pulse_health=pulse_health,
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
            "Send a live message/steer to a peer: a live terminal (`pid:<N>` or `<N>/<subagent>`), "
            "a managed worker (`<peer_id>`), or a gateway named session (`session:<name>`).\n"
            'Example: {"target": "pid:165036", "message": "Summarize test status", "mode": "steer", "wait_reply": true}'
        ),
    )
    async def send_peer(
        target: str,
        message: str,
        mode: Literal["prompt", "steer", "follow_up"] = "steer",
        wait_reply: bool = True,
        timeout_s: int = 60,
    ) -> dict[str, Any]:
        if not message.strip():
            raise ToolError("message must not be empty")
        target = target.strip()
        bounded_timeout = float(max(5, min(timeout_s, 1800)))

        if target in manager.workers:
            return await manager.send(
                peer_id=target,
                message=message,
                mode=mode,
                wait_reply=wait_reply,
                timeout_s=bounded_timeout,
            )

        sess_match = SESSION_ADDR_RE.match(target)
        if sess_match:
            if not policy.is_lifeos_allowed():
                raise ToolError(
                    f"Messaging gateway session '{target}' is blocked for role '{policy.role}'. "
                    "Requires --role=peer, coordinator, or admin."
                )
            sess_name = _validate_path_segment(sess_match.group(1), "session name")
            sender_id = _peer_sender_identity()
            status_code, data = await _gateway_request_raw(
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
            if status_code == 202 or data.get("status") == "running":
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
                f"Unknown peer target '{target}'. Pass a managed peer_id, gateway session "
                "('session:<name>'), or live omp PID ('pid:<N>' / '<N>')."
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
            "Read incoming mesh replies (default), buffered messages from a managed worker, "
            "or tracked turn results from a gateway named session (`session:<name>`, optional `turn_id`).\n"
            'Example: {"peer_id": "session:lifeos-ops", "turn_id": "TN-019..."}'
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
            if sess_match:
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
                    f"/v1/sessions/{sess_name}/turns?limit={bounded_limit}",
                    timeout=15.0,
                )
                turns = data.get("turns", []) if isinstance(data, dict) else []
                return {
                    "source": target,
                    "session": sess_name,
                    "turns": turns,
                    "messages": turns,
                }
            msgs = manager.read_worker_messages(target, clear=clear)
            return {"source": target, "messages": msgs}
        return {"source": "omp-daemon-mesh", "messages": mesh.read_inbox(clear=clear)}

    @server.tool(
        name="spawn_peer",
        description=(
            "Spawn a persistent steerable worker: `omp-rpc` (`omp --mode rpc`), "
            "`lifeos-rpc` (`lifeos --rpc`), or `agy-acp` (`agy acp`).\n"
            'Example: {"harness": "lifeos-rpc", "cwd": "/home/wuxxin/agent-private/lifeos", "title": "lifeos-audit"}'
        ),
    )
    async def spawn_peer(
        harness: Literal["omp-rpc", "agy-acp", "lifeos-rpc"],
        cwd: str,
        model: str = "",
        thinking: str = "",
        session_id: str = "",
        title: str = "",
    ) -> dict[str, Any]:
        if harness == "lifeos-rpc" and not policy.is_lifeos_allowed():
            raise ToolError(
                f"Spawning 'lifeos-rpc' is blocked for role '{policy.role}'. "
                "Requires --role=peer, coordinator, or admin."
            )
        target_cwd = policy.check_cwd(cwd)
        worker = await manager.spawn(
            harness=harness,
            cwd=target_cwd,
            model=model,
            thinking=thinking,
            session_id=session_id,
            title=title,
        )
        return worker.snapshot()

    @server.tool(
        name="start_peer",
        description=(
            "Start a configured gateway named session (`session:<name>`) via authenticated "
            "POST :22085/v1/sessions/{name}/start (requires role `coordinator` or `admin`).\n"
            'Example: {"peer_id": "session:principal-chat"}'
        ),
    )
    async def start_peer(peer_id: str) -> dict[str, Any]:
        target = peer_id.strip()
        sess_match = SESSION_ADDR_RE.match(target)
        if not sess_match:
            raise ToolError(
                f"start_peer only supports gateway sessions ('session:<name>'), got '{target}'. "
                "Use spawn_peer to launch a new managed worker."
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
                f"Unknown managed peer_id '{target}'. Role '{policy.role}' cannot signal external "
                "OS processes; use --role=admin to abort/stop external peers."
            )
        m = PEER_ADDR_RE.match(target)
        if not m:
            raise ToolError(
                f"Cannot signal '{target}': pass a managed peer_id, gateway session "
                "('session:<name>'), or external PID ('pid:<N>' / '<N>')."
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
            "Cancel an in-flight turn on an owned managed worker, a gateway named session "
            "(`session:<name>`, role `coordinator`/`admin`), or send SIGINT to an external "
            "PID (`pid:<N>`, role `admin`).\n"
            'Example: {"peer_id": "session:principal-chat"}'
        ),
    )
    async def abort_peer(peer_id: str) -> dict[str, Any]:
        target = peer_id.strip()
        if target in manager.workers:
            return await manager.abort(target)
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
            "Gracefully stop an owned managed worker, a gateway named session (`session:<name>`, "
            "role `coordinator`/`admin`), a running Dagu workflow (`dagu:<dag>/<run>`, role "
            "`coordinator`/`admin`), `pulse`, or send SIGTERM to an external PID (`pid:<N>`, role `admin`).\n"
            'Example: {"peer_id": "session:principal-chat"}'
        ),
    )
    async def stop_peer(peer_id: str) -> dict[str, Any]:
        target = peer_id.strip()
        if target in manager.workers:
            return await manager.stop(target)
        sess_match = SESSION_ADDR_RE.match(target)
        if sess_match:
            if not policy.can_manage_gateway_sessions():
                raise ToolError(
                    f"Role '{policy.role}' cannot stop gateway session '{target}'; "
                    "requires --role=coordinator or --role=admin."
                )
            sess_name = _validate_path_segment(sess_match.group(1), "session name")
            return await _gateway_request("POST", f"/v1/sessions/{sess_name}/stop", timeout=30.0)
        dagu_match = DAGU_ADDR_RE.match(target)
        if dagu_match:
            if not policy.can_manage_gateway_sessions():
                raise ToolError(
                    f"Role '{policy.role}' cannot stop Dagu workflow '{target}'; "
                    "requires --role=coordinator or --role=admin."
                )
            return await _dagu_stop_run(dagu_match.group(1), dagu_match.group(2))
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

    @server.tool(
        name="run_once",
        description=(
            "Run a clean single-shot structured JSON task on `omp` (`omp-call --local --ephemeral -p --mode=json`) "
            "or `agy` (`agy-call --ephemeral --output-format stream-json`).\n"
            'Example: {"harness": "omp", "cwd": "/path/to/repo", "prompt": "Summarize git log -n 5"}'
        ),
    )
    async def run_once(
        harness: Literal["omp", "agy"],
        prompt: str,
        cwd: str,
        model: str = "",
        thinking: str = "",
        session_id: str = "",
        timeout_s: int = 300,
    ) -> dict[str, Any]:
        if not prompt.strip():
            raise ToolError("prompt must not be empty")
        target_cwd = policy.check_cwd(cwd)
        sid = session_id.strip() or str(uuid.uuid4())
        bounded_timeout = float(max(10, min(timeout_s, 1800)))

        if harness == "omp":
            cmd = [
                *manager._resolve_ephemeral_omp_cmd(),
                "-p",
                "--mode=json",
                f"--session-id={sid}",
                "--cwd",
                str(target_cwd),
            ]
            if model.strip():
                cmd.append(f"--model={model.strip()}")
            if thinking.strip():
                cmd.append(f"--thinking={thinking.strip()}")
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                out_b, err_b = await asyncio.wait_for(
                    proc.communicate(prompt.encode("utf-8")),
                    timeout=bounded_timeout,
                )
            except TimeoutError as exc:
                proc.kill()
                await proc.wait()
                raise ToolError(f"run_once(omp) timed out after {timeout_s}s") from exc
            except BaseException:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                raise

            parsed = parse_omp_json_stdout(out_b.decode("utf-8", errors="replace"))
            if proc.returncode != 0 and not parsed["text"]:
                raise ToolError(
                    parsed["error"]
                    or err_b.decode("utf-8", errors="replace").strip()
                    or f"omp exited {proc.returncode}"
                )
            return {
                "harness": "omp",
                "session_id": sid,
                "cwd": str(target_cwd),
                "returncode": proc.returncode,
                **parsed,
            }

        cmd = [*manager._resolve_ephemeral_agy_cmd(), "--output-format", "stream-json"]
        if model.strip():
            cmd += ["--model", model.strip()]
        cmd += ["-p", prompt]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(target_cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=bounded_timeout)
        except TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise ToolError(f"run_once(agy) timed out after {timeout_s}s") from exc
        except BaseException:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise

        parsed = parse_agy_stream_json_stdout(out_b.decode("utf-8", errors="replace"))
        if proc.returncode != 0 and not parsed["text"]:
            raise ToolError(
                parsed["error"]
                or err_b.decode("utf-8", errors="replace").strip()
                or f"agy exited {proc.returncode}"
            )
        return {
            "harness": "agy",
            "cwd": str(target_cwd),
            "returncode": proc.returncode,
            **parsed,
        }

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
        help="LifeOS Pulse base URL (default: http://127.0.0.1:31337).",
    )
    parser.add_argument(
        "--dagu-url",
        default=os.environ.get("DAGU_BASE_URL", DEFAULT_DAGU_BASE_URL),
        help="Dagu REST API base URL for running workflow LLM visibility (default: http://127.0.0.1:22080/dagu).",
    )
    parser.add_argument(
        "--gateway-url",
        default=os.environ.get("PRINCIPAL_GATEWAY_URL", DEFAULT_GATEWAY_BASE_URL),
        help="Principal gateway base URL for named session visibility & control (default: http://127.0.0.1:22085).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    policy = PeersPolicy.load(role=args.role)
    mesh = OmpMeshClient(
        daemon_dir=Path(args.daemon_dir).expanduser(),
        title=args.title,
    )
    manager = ManagedPeerManager()
    server = create_server(
        policy=policy,
        mesh=mesh,
        manager=manager,
        pulse_url=args.pulse_url,
        dagu_url=args.dagu_url,
        dagu_username=os.environ.get("DAGU_AUTH_BASIC_USERNAME", "mypai"),
        dagu_password=os.environ.get("DAGU_AUTH_BASIC_PASSWORD", ""),
        gateway_url=args.gateway_url,
        gateway_token=os.environ.get("PRINCIPAL_GATEWAY_TOKEN", ""),
    )
    server.run(transport="stdio")
