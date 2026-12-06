"""peers-mcp: unified cross-harness agent-to-agent visibility, steering & worker MCP server.

Replaces harness-mcp with a single native protocol hub over Arch system Python 3.14:
- Already-running omp / lifeos terminals: attaches directly to ~/.omp/run/daemon/daemon.sock
  (global `agents` room v3, LF-delimited JSON) for live roster pushes, mid-turn steering,
  delivery receipts, and two-way replies.
- Spawned persistent omp workers: `omp --mode rpc` (also joins daemon.sock natively;
  supports prompt / steer / follow_up / abort).
- Spawned persistent agy workers: `agy acp` (standard JSON-RPC 2.0 Agent Client Protocol;
  supports initialize / session/new / session/prompt / session/cancel).
- Single-shot runs: `omp -p --mode=json` and `agy -p --output-format stream-json`, both
  parsed into one uniform structured result.

Safety & Privacy:
- Roles (`--role=peer|resident|admin`, env `PEERS_ROLE`, default `peer`):
  * `peer` (default, e.g. cloud `agy`/`gemini`): respects `--scope` (`sanitized` blocks
    `~/agent-private` unless `--allow-lifeos-delegate` / `PEERS_ALLOW_LIFEOS_DELEGATE=1`)
    and can only `abort_peer` / `stop_peer` its own managed workers.
  * `resident` (e.g. local `omp`/`lifeos`): full local visibility and `~/agent-private`
    access, but still only aborts/stops its own managed workers.
  * `admin`: unrestricted — can interact with, start, abort, and stop ALL listed agents
    (including external daemon peers and `~/agent-private`).
- No hidden config files: all policy is explicit via CLI flags and env vars.
- No recursion: spawned `omp` children receive `--only-mcp=local-tools`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

Scope = Literal["local", "sanitized"]
Role = Literal["peer", "resident", "admin"]

DEFAULT_PULSE_BASE_URL = "http://127.0.0.1:31337"
DEFAULT_DAGU_BASE_URL = "http://127.0.0.1:22080"
DEFAULT_GATEWAY_BASE_URL = "http://127.0.0.1:22085"
DEFAULT_OMP_DAEMON_DIR = "~/.omp/run/daemon"
TRUTHY_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
PEER_ADDR_RE = re.compile(r"^(?:pid:)?(\d+)(?:/([A-Za-z0-9_.-]+))?$")
_LLM_STEP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("lifeos", re.compile(r"\b(?:ephemeral-lifeos|lifeos)\b")),
    ("omp", re.compile(r"\b(?:ephemeral-omp|omp)\b")),
    ("agy", re.compile(r"\b(?:ephemeral-agy|agy)\b")),
    ("llm", re.compile(r"/v1/chat/completions|local-router")),
)


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


@dataclass(frozen=True)
class PeersPolicy:
    """Explicit role- and scope-based delegation and steering policy for peers-mcp."""

    scope: Scope
    allow_lifeos_delegate: bool
    allowed_cwds: tuple[Path, ...]
    private_root: Path
    home_dir: Path
    role: Role = "peer"

    def is_lifeos_allowed(self) -> bool:
        """Return whether LifeOS delegation/messaging is permitted."""
        return (
            self.role in ("resident", "admin")
            or self.scope == "local"
            or self.allow_lifeos_delegate
        )

    def can_control_external(self) -> bool:
        """Return whether abort_peer/stop_peer may signal external (non-managed) peers."""
        return self.role == "admin"

    @classmethod
    def load(
        cls,
        *,
        scope: Scope,
        role: Role | None = None,
        cli_allow_lifeos: bool = False,
        home_dir: Path | None = None,
        environ: dict[str, str] | os._Environ[str] | None = None,
    ) -> PeersPolicy:
        env = os.environ if environ is None else environ
        home = (home_dir or Path.home()).resolve()
        private_root = (home / "agent-private").resolve()

        raw_role = (role or env.get("PEERS_ROLE", "peer")).strip().lower()
        resolved_role: Role = (
            raw_role if raw_role in ("peer", "resident", "admin") else "peer"  # type: ignore[assignment]
        )

        env_allow = env.get("PEERS_ALLOW_LIFEOS_DELEGATE", "").strip().lower() in TRUTHY_VALUES
        allow_lifeos = (
            resolved_role in ("resident", "admin")
            or scope == "local"
            or cli_allow_lifeos
            or env_allow
        )
        allowed_cwds = ((home / "agent-shared").resolve(),)

        return cls(
            scope=scope,
            allow_lifeos_delegate=allow_lifeos,
            allowed_cwds=allowed_cwds,
            private_root=private_root,
            home_dir=home,
            role=resolved_role,
        )

    def check_cwd(self, raw_cwd: str, *, require_exists: bool = True) -> Path:
        """Validate target cwd against role, scope, and LifeOS gate."""
        if not raw_cwd or not raw_cwd.strip():
            raise ToolError("cwd is required")
        resolved = Path(raw_cwd).expanduser().resolve()
        if require_exists and not resolved.is_dir():
            raise ToolError(f"Target cwd does not exist or is not a directory: {resolved}")

        if self.role in ("resident", "admin") or self.scope == "local":
            return resolved

        if _is_relative_to(resolved, self.private_root):
            if self.is_lifeos_allowed():
                return resolved
            raise ToolError(
                f"Access denied in sanitized scope (role={self.role}): {resolved} is under "
                f"{self.private_root}. Pass --allow-lifeos-delegate, PEERS_ALLOW_LIFEOS_DELEGATE=1, "
                "or run with --role=resident|admin to permit."
            )

        if any(_is_relative_to(resolved, root) for root in self.allowed_cwds):
            return resolved

        allowed_str = ", ".join(str(r) for r in self.allowed_cwds)
        raise ToolError(
            f"Access denied in sanitized scope: {resolved} is outside allowed_cwds ({allowed_str})."
        )

    def check_peer_target_cwd(self, peer_cwd: str | None) -> None:
        """Gate messaging an external mesh peer whose cwd is under ~/agent-private."""
        if self.is_lifeos_allowed() or not peer_cwd:
            return
        resolved = Path(peer_cwd).expanduser().resolve()
        if _is_relative_to(resolved, self.private_root):
            raise ToolError(
                f"Messaging private peer ({resolved}) is blocked in sanitized scope (role={self.role}). "
                "Pass --allow-lifeos-delegate or --role=resident|admin to talk to LifeOS peers."
            )


class OmpMeshClient:
    """Async Unix-socket client for omp's daemon.sock global `agents` room (v3)."""

    def __init__(
        self,
        *,
        daemon_dir: Path | None = None,
        title: str = "peers-mcp",
        project: str | None = None,
        my_pid: int | None = None,
    ) -> None:
        self.daemon_dir = (daemon_dir or Path(DEFAULT_OMP_DAEMON_DIR).expanduser()).resolve()
        self.title = title
        self.project = project or str(Path.cwd())
        self.my_pid = my_pid if my_pid is not None else os.getpid()

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._connect_lock = asyncio.Lock()

        self.connected: bool = False
        self.daemon_info: dict[str, Any] | None = None
        self.last_error: str | None = None
        self.peers: dict[int, dict[str, Any]] = {}
        self.inbox: list[dict[str, Any]] = []

        self._receipt_waiters: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._reply_waiters: dict[int, list[asyncio.Future[dict[str, Any]]]] = {}

    async def ensure_connected(self) -> bool:
        if self.connected and self._writer is not None and not self._writer.is_closing():
            return True
        async with self._connect_lock:
            if self.connected and self._writer is not None and not self._writer.is_closing():
                return True
            return await self._connect()

    async def _connect(self) -> bool:
        sock_path = self.daemon_dir / "daemon.sock"
        token_path = self.daemon_dir / "token"
        if not sock_path.exists() or not token_path.is_file():
            self.last_error = f"omp daemon socket/token not found in {self.daemon_dir}"
            self.connected = False
            return False

        try:
            token = token_path.read_text(encoding="utf-8").strip()
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(sock_path)),
                timeout=3.0,
            )
            hello = {
                "v": 1,
                "token": token,
                "client": {
                    "pid": self.my_pid,
                    "build": "peers-mcp",
                    "exe": [],
                    "project": self.project,
                },
            }
            writer.write((json.dumps(hello) + "\n").encode("utf-8"))
            await writer.drain()

            raw_welcome = await asyncio.wait_for(reader.readline(), timeout=3.0)
            welcome = json.loads(raw_welcome.decode("utf-8"))
            if "error" in welcome:
                raise RuntimeError(str(welcome["error"]))
            self.daemon_info = welcome.get("daemon")

            attach_req = {
                "id": "1",
                "op": "attach",
                "unit": {"kind": "agents", "scope": {"kind": "global"}, "key": "room"},
            }
            writer.write((json.dumps(attach_req) + "\n").encode("utf-8"))
            await writer.drain()
            raw_ack = await asyncio.wait_for(reader.readline(), timeout=3.0)
            ack = json.loads(raw_ack.decode("utf-8"))
            if not ack.get("ok"):
                # Room unit might not be opened yet; open it then attach.
                open_req = {
                    "id": "2",
                    "op": "open",
                    "kind": "agents",
                    "scope": {"kind": "global"},
                    "key": "room",
                    "label": "agent mesh",
                }
                writer.write((json.dumps(open_req) + "\n").encode("utf-8"))
                await writer.drain()
                raw_open = await asyncio.wait_for(reader.readline(), timeout=3.0)
                open_ack = json.loads(raw_open.decode("utf-8"))
                if not open_ack.get("ok"):
                    raise RuntimeError(f"daemon open failed: {open_ack}")
                attach_req["id"] = "3"
                writer.write((json.dumps(attach_req) + "\n").encode("utf-8"))
                await writer.drain()
                raw_ack = await asyncio.wait_for(reader.readline(), timeout=3.0)
                ack = json.loads(raw_ack.decode("utf-8"))
                if not ack.get("ok"):
                    raise RuntimeError(f"daemon attach failed: {ack}")

            self._reader = reader
            self._writer = writer
            self.connected = True
            self.last_error = None

            # Advertise ourselves so live omp/lifeos terminals see us in agent://peers
            state_msg = {
                "t": "state",
                "state": {
                    "project": self.project,
                    "cwd": self.project,
                    "sessionFile": None,
                    "status": "idle",
                    "lastActivity": int(time.time() * 1000),
                    "agents": [],
                    "title": self.title,
                },
            }
            writer.write((json.dumps(state_msg) + "\n").encode("utf-8"))
            await writer.drain()

            # Drain initial roster push if immediately available
            self._reader_task = asyncio.create_task(self._reader_loop())
            await asyncio.sleep(0.05)
            return True
        except Exception as exc:
            self.last_error = str(exc)
            self.connected = False
            return False

    async def _reader_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                raw = await self._reader.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict):
                    await self._handle_mesh_down(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = str(exc)
        finally:
            self.connected = False
            for fut in self._receipt_waiters.values():
                if not fut.done():
                    fut.set_exception(RuntimeError("omp daemon mesh disconnected"))
            self._receipt_waiters.clear()

    async def _handle_mesh_down(self, msg: dict[str, Any]) -> None:
        t = msg.get("t")
        if t == "roster":
            peers_list = msg.get("peers")
            if isinstance(peers_list, list):
                self.peers = {
                    int(p["pid"]): p
                    for p in peers_list
                    if isinstance(p, dict) and isinstance(p.get("pid"), int)
                }
        elif t == "peer":
            peer = msg.get("peer")
            if isinstance(peer, dict) and isinstance(peer.get("pid"), int):
                self.peers[int(peer["pid"])] = peer
        elif t == "receipt":
            req_id = str(msg.get("id", ""))
            fut = self._receipt_waiters.pop(req_id, None)
            if fut is not None and not fut.done():
                fut.set_result(msg.get("receipt", {}))
        elif t == "deliver":
            deliver_id = str(msg.get("id", ""))
            from_pid = int(msg.get("fromPid", 0) or 0)
            entry = {
                "id": deliver_id,
                "from_pid": from_pid,
                "from": str(msg.get("from", "")),
                "to": str(msg.get("to", "")),
                "body": str(msg.get("body", "")),
                "ts": time.time(),
            }
            self.inbox.append(entry)
            # Acknowledge delivery immediately so sender gets a receipt
            if self._writer is not None and not self._writer.is_closing() and deliver_id:
                ack = {
                    "t": "receipt",
                    "id": deliver_id,
                    "receipt": {"to": entry["to"], "outcome": "delivered"},
                }
                self._writer.write((json.dumps(ack) + "\n").encode("utf-8"))
                await self._writer.drain()
            waiters = self._reply_waiters.pop(from_pid, [])
            for w in waiters:
                if not w.done():
                    w.set_result(entry)

    async def send(
        self,
        *,
        to_pid: int,
        body: str,
        subagent: str | None = None,
        wait_reply: bool = True,
        timeout_s: float = 60.0,
    ) -> dict[str, Any]:
        if not await self.ensure_connected():
            raise ToolError(f"Cannot connect to omp daemon mesh: {self.last_error}")
        assert self._writer is not None

        req_id = str(uuid.uuid4())
        # omp's mesh-link.ts addresses the target instance's main agent as "Main"
        # (`to: to.id ?? MAIN_AGENT_ID`), not the PID string.
        to_agent = subagent or "Main"
        display_target = f"{to_pid}/{to_agent}"
        loop = asyncio.get_running_loop()

        receipt_fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._receipt_waiters[req_id] = receipt_fut

        reply_fut: asyncio.Future[dict[str, Any]] | None = None
        if wait_reply:
            reply_fut = loop.create_future()
            self._reply_waiters.setdefault(to_pid, []).append(reply_fut)

        payload = {
            "t": "send",
            "id": req_id,
            "toPid": to_pid,
            "to": to_agent,
            "from": self.title,
            "body": body,
        }
        self._writer.write((json.dumps(payload) + "\n").encode("utf-8"))
        await self._writer.drain()

        try:
            receipt = await asyncio.wait_for(receipt_fut, timeout=min(30.0, timeout_s))
        except TimeoutError as exc:
            self._receipt_waiters.pop(req_id, None)
            if reply_fut is not None:
                waiters = self._reply_waiters.get(to_pid, [])
                if reply_fut in waiters:
                    waiters.remove(reply_fut)
            raise ToolError(
                f"Timed out waiting for mesh delivery receipt from pid {to_pid}"
            ) from exc

        result: dict[str, Any] = {
            "transport": "omp-daemon-mesh",
            "target": display_target,
            "receipt": receipt,
        }
        if receipt.get("outcome") == "failed":
            if reply_fut is not None:
                waiters = self._reply_waiters.get(to_pid, [])
                if reply_fut in waiters:
                    waiters.remove(reply_fut)
            return result

        if reply_fut is not None:
            try:
                reply = await asyncio.wait_for(reply_fut, timeout=timeout_s)
                result["reply"] = reply
            except TimeoutError:
                waiters = self._reply_waiters.get(to_pid, [])
                if reply_fut in waiters:
                    waiters.remove(reply_fut)
                result["reply"] = None
                result["reply_timed_out"] = True
        return result

    def read_inbox(self, *, clear: bool = True) -> list[dict[str, Any]]:
        items = list(self.inbox)
        if clear:
            self.inbox.clear()
        return items

    async def close(self) -> None:
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass
            self._reader_task = None
        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except Exception:
                pass
            self._writer = None
        self.connected = False


@dataclass
class ManagedWorker:
    """A persistent omp-rpc or agy-acp worker spawned and owned by this peers-mcp."""

    peer_id: str
    harness: Literal["omp-rpc", "agy-acp"]
    cwd: str
    session_id: str
    title: str
    proc: asyncio.subprocess.Process
    created_at: float = field(default_factory=time.time)
    status: str = "idle"
    last_text: str = ""
    acp_session_id: str | None = None
    messages: list[dict[str, Any]] = field(default_factory=list)
    _reader_task: asyncio.Task[None] | None = None
    _rpc_seq: int = 0
    _pending_rpc: dict[int, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    _turn_done: asyncio.Future[dict[str, Any]] | None = None
    _stream_chunks: list[str] = field(default_factory=list)

    def snapshot(self) -> dict[str, Any]:
        return {
            "peer_id": self.peer_id,
            "harness": self.harness,
            "pid": self.proc.pid,
            "cwd": self.cwd,
            "session_id": self.session_id,
            "acp_session_id": self.acp_session_id,
            "title": self.title,
            "status": "exited" if self.proc.returncode is not None else self.status,
            "returncode": self.proc.returncode,
            "uptime_s": round(time.time() - self.created_at, 1),
            "last_text_preview": self.last_text[:200],
        }


class ManagedPeerManager:
    """Spawns, steers, aborts, and stops owned `omp --mode rpc` and `agy acp` workers."""

    def __init__(
        self,
        *,
        omp_bin: str | None = None,
        agy_bin: str | None = None,
    ) -> None:
        self._omp_bin = omp_bin
        self._agy_bin = agy_bin
        self.workers: dict[str, ManagedWorker] = {}

    def _resolve_omp(self) -> str:
        path = self._omp_bin or shutil.which("omp")
        if not path:
            raise ToolError("omp executable not found on PATH")
        return path

    def _resolve_ephemeral_omp(self) -> str:
        """Return executable for Tier B one-shot omp runs (canonical ephemeral-omp wrapper)."""
        path = self._omp_bin or shutil.which("ephemeral-omp")
        if not path:
            raise ToolError("ephemeral-omp executable not found on PATH")
        return path

    def _resolve_agy(self) -> str:
        path = self._agy_bin or shutil.which("agy") or os.environ.get("PI_AGY_PATH", "/usr/bin/agy")
        if not path or not Path(path).exists():
            raise ToolError(f"agy executable not found: {path}")
        return path

    def _resolve_ephemeral_agy(self) -> str:
        """Return executable for Tier B one-shot agy runs (canonical ephemeral-agy wrapper)."""
        path = self._agy_bin or shutil.which("ephemeral-agy")
        if not path:
            raise ToolError("ephemeral-agy executable not found on PATH")
        return path

    async def spawn(
        self,
        *,
        harness: Literal["omp-rpc", "agy-acp"],
        cwd: Path,
        model: str = "",
        thinking: str = "",
        session_id: str = "",
        title: str = "",
    ) -> ManagedWorker:
        sid = session_id.strip() or str(uuid.uuid4())
        peer_id = f"{harness}-{sid[:8]}"
        while peer_id in self.workers:
            peer_id = f"{harness}-{uuid.uuid4().hex[:8]}"

        if harness == "omp-rpc":
            cmd = [
                self._resolve_omp(),
                "--mode",
                "rpc",
                "--no-session",
                "--no-title",
                "--no-judge",
                "--no-spotlight",
                "--only-mcp=local-tools",
                f"--session-id={sid}",
                "--cwd",
                str(cwd),
            ]
            if model.strip():
                cmd.append(f"--model={model.strip()}")
            if thinking.strip():
                cmd.append(f"--thinking={thinking.strip()}")
        else:
            cmd = [self._resolve_agy(), "acp"]

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        worker = ManagedWorker(
            peer_id=peer_id,
            harness=harness,
            cwd=str(cwd),
            session_id=sid,
            title=title.strip() or peer_id,
            proc=proc,
        )
        worker._reader_task = asyncio.create_task(self._read_worker_stdout(worker))
        self.workers[peer_id] = worker

        if harness == "agy-acp":
            await self._init_acp(worker)
        return worker

    async def _init_acp(self, worker: ManagedWorker) -> None:
        await self._acp_call(
            worker,
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "peers-mcp", "version": "1.0.0"},
            },
            timeout_s=15.0,
        )
        res = await self._acp_call(
            worker,
            "session/new",
            {"cwd": worker.cwd, "mcpServers": []},
            timeout_s=15.0,
        )
        acp_sid = res.get("sessionId")
        if not acp_sid:
            raise ToolError(f"agy acp session/new returned no sessionId: {res}")
        worker.acp_session_id = str(acp_sid)

    async def _acp_call(
        self,
        worker: ManagedWorker,
        method: str,
        params: dict[str, Any],
        *,
        timeout_s: float = 60.0,
    ) -> dict[str, Any]:
        assert worker.proc.stdin is not None
        worker._rpc_seq += 1
        req_id = worker._rpc_seq
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        worker._pending_rpc[req_id] = fut

        frame = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        worker.proc.stdin.write((json.dumps(frame) + "\n").encode("utf-8"))
        await worker.proc.stdin.drain()
        try:
            resp = await asyncio.wait_for(fut, timeout=timeout_s)
        except TimeoutError as exc:
            worker._pending_rpc.pop(req_id, None)
            raise ToolError(f"ACP {method} timed out after {timeout_s}s") from exc
        if "error" in resp:
            raise ToolError(f"ACP {method} error: {resp['error']}")
        result = resp.get("result")
        return result if isinstance(result, dict) else {"value": result}

    async def _read_worker_stdout(self, worker: ManagedWorker) -> None:
        assert worker.proc.stdout is not None
        try:
            while True:
                raw = await worker.proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if worker.harness == "agy-acp":
                    self._handle_acp_frame(worker, msg)
                else:
                    self._handle_omp_rpc_frame(worker, msg)
        except asyncio.CancelledError:
            raise
        finally:
            worker.status = "exited"
            for fut in worker._pending_rpc.values():
                if not fut.done():
                    fut.set_exception(RuntimeError(f"worker {worker.peer_id} exited"))
            worker._pending_rpc.clear()
            if worker._turn_done is not None and not worker._turn_done.done():
                worker._turn_done.set_result(
                    {
                        "text": worker.last_text,
                        "status": "exited",
                        "returncode": worker.proc.returncode,
                    }
                )

    def _handle_acp_frame(self, worker: ManagedWorker, msg: dict[str, Any]) -> None:
        if "id" in msg and ("result" in msg or "error" in msg):
            req_id = msg["id"]
            if isinstance(req_id, int):
                fut = worker._pending_rpc.pop(req_id, None)
                if fut is not None and not fut.done():
                    fut.set_result(msg)
            return
        if msg.get("method") == "session/update":
            params = msg.get("params") or {}
            update = params.get("update") if isinstance(params, dict) else None
            if isinstance(update, dict):
                content = update.get("content")
                if (
                    isinstance(content, dict)
                    and content.get("type") == "text"
                    and content.get("text")
                ):
                    worker._stream_chunks.append(str(content["text"]))
                    worker.last_text = "".join(worker._stream_chunks)

    def _handle_omp_rpc_frame(self, worker: ManagedWorker, msg: dict[str, Any]) -> None:
        ev_type = msg.get("type")
        if ev_type == "message_end":
            m = msg.get("message")
            if isinstance(m, dict) and m.get("role") == "assistant":
                text = _extract_assistant_text(m.get("content"))
                if text:
                    worker.last_text = text
        elif ev_type == "agent_end":
            worker.status = "idle"
            entry = {"text": worker.last_text, "ts": time.time()}
            worker.messages.append(entry)
            if worker._turn_done is not None and not worker._turn_done.done():
                worker._turn_done.set_result(entry)

    async def send(
        self,
        *,
        peer_id: str,
        message: str,
        mode: Literal["prompt", "steer", "follow_up"] = "steer",
        wait_reply: bool = True,
        timeout_s: float = 120.0,
    ) -> dict[str, Any]:
        worker = self.workers.get(peer_id)
        if worker is None:
            raise ToolError(f"Unknown managed worker: {peer_id}")
        if worker.proc.returncode is not None or worker.proc.stdin is None:
            raise ToolError(f"Worker {peer_id} is no longer running")

        if worker.harness == "agy-acp":
            if not worker.acp_session_id:
                raise ToolError(f"ACP worker {peer_id} has no active session")
            worker.status = "running"
            worker._stream_chunks.clear()
            worker.last_text = ""
            res = await self._acp_call(
                worker,
                "session/prompt",
                {
                    "sessionId": worker.acp_session_id,
                    "prompt": [{"type": "text", "text": message}],
                },
                timeout_s=timeout_s,
            )
            worker.status = "idle"
            text = worker.last_text or str(res.get("text", ""))
            worker.messages.append({"text": text, "ts": time.time()})
            return {
                "transport": "agy-acp",
                "peer_id": peer_id,
                "stop_reason": res.get("stopReason", "end_turn"),
                "text": text,
            }

        # omp-rpc
        rpc_type = mode if worker.status == "running" else "prompt"
        if mode == "prompt":
            rpc_type = "prompt"
        worker.status = "running"
        if wait_reply:
            worker._turn_done = asyncio.get_running_loop().create_future()

        cmd = {"type": rpc_type, "message": message}
        worker.proc.stdin.write((json.dumps(cmd) + "\n").encode("utf-8"))
        await worker.proc.stdin.drain()

        if not wait_reply:
            return {"transport": "omp-rpc", "peer_id": peer_id, "dispatched": rpc_type}

        assert worker._turn_done is not None
        try:
            done = await asyncio.wait_for(worker._turn_done, timeout=timeout_s)
            return {
                "transport": "omp-rpc",
                "peer_id": peer_id,
                "dispatched": rpc_type,
                "text": done.get("text", ""),
            }
        except TimeoutError as exc:
            raise ToolError(
                f"Timed out waiting for omp-rpc worker {peer_id} after {timeout_s}s"
            ) from exc

    async def abort(self, peer_id: str) -> dict[str, Any]:
        worker = self.workers.get(peer_id)
        if worker is None:
            raise ToolError(
                f"Cannot abort '{peer_id}': only managed workers spawned by this peers-mcp "
                "instance can be aborted (external terminal sessions are protected)."
            )
        if worker.proc.returncode is not None or worker.proc.stdin is None:
            return {"peer_id": peer_id, "aborted": False, "reason": "already exited"}

        if worker.harness == "agy-acp":
            if worker.acp_session_id:
                frame = {
                    "jsonrpc": "2.0",
                    "method": "session/cancel",
                    "params": {"sessionId": worker.acp_session_id},
                }
                worker.proc.stdin.write((json.dumps(frame) + "\n").encode("utf-8"))
                await worker.proc.stdin.drain()
            return {"peer_id": peer_id, "transport": "agy-acp", "aborted": True}

        worker.proc.stdin.write((json.dumps({"type": "abort"}) + "\n").encode("utf-8"))
        await worker.proc.stdin.drain()
        return {"peer_id": peer_id, "transport": "omp-rpc", "aborted": True}

    async def stop(self, peer_id: str) -> dict[str, Any]:
        worker = self.workers.pop(peer_id, None)
        if worker is None:
            raise ToolError(
                f"Cannot stop '{peer_id}': only managed workers spawned by this peers-mcp "
                "instance can be stopped (external terminal sessions are protected)."
            )
        if worker._reader_task is not None:
            worker._reader_task.cancel()
            try:
                await worker._reader_task
            except asyncio.CancelledError:
                pass
        if worker.proc.returncode is None:
            worker.proc.terminate()
            try:
                await asyncio.wait_for(worker.proc.wait(), timeout=3.0)
            except TimeoutError:
                worker.proc.kill()
                await worker.proc.wait()
        return {"peer_id": peer_id, "stopped": True, "returncode": worker.proc.returncode}

    def read_worker_messages(self, peer_id: str, *, clear: bool = True) -> list[dict[str, Any]]:
        worker = self.workers.get(peer_id)
        if worker is None:
            raise ToolError(f"Unknown managed worker: {peer_id}")
        items = list(worker.messages)
        if clear:
            worker.messages.clear()
        return items


def _extract_assistant_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(p.get("text", ""))
            for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        )
    return ""


def parse_omp_json_stdout(raw_stdout: str) -> dict[str, Any]:
    """Parse `omp -p --mode=json` NDJSON into a uniform result."""
    assistant_text = ""
    model_name = ""
    stop_reason = ""
    error_message = ""
    usage_totals = {"input": 0, "output": 0, "cache_read": 0}

    for line in raw_stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        ev_type = ev.get("type")
        if ev_type == "error":
            error_message = str(ev.get("error") or ev.get("message") or "Unknown error")
        elif ev_type == "message_end":
            msg = ev.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                text = _extract_assistant_text(msg.get("content"))
                if text:
                    assistant_text = text
                prov = msg.get("provider", "")
                mod = msg.get("model", "")
                if prov and mod and "/" not in mod:
                    model_name = f"{prov}/{mod}"
                elif mod:
                    model_name = str(mod)
                if msg.get("stopReason"):
                    stop_reason = str(msg["stopReason"])
                usage = msg.get("usage")
                if isinstance(usage, dict):
                    usage_totals["input"] += int(usage.get("input", 0) or 0)
                    usage_totals["output"] += int(usage.get("output", 0) or 0)
                    usage_totals["cache_read"] += int(usage.get("cacheRead", 0) or 0)

    return {
        "text": assistant_text,
        "model": model_name,
        "stop_reason": stop_reason,
        "error": error_message,
        "usage": usage_totals,
    }


def parse_agy_stream_json_stdout(raw_stdout: str) -> dict[str, Any]:
    """Parse `agy -p --output-format stream-json` NDJSON into the same uniform result."""
    chunks: list[str] = []
    final_text = ""
    model_name = ""
    stop_reason = ""
    error_message = ""
    session_id = ""
    usage_totals = {"input": 0, "output": 0, "cache_read": 0}

    for line in raw_stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        ev_type = ev.get("type")
        if ev.get("session_id"):
            session_id = str(ev["session_id"])
        if ev_type == "system" and ev.get("model"):
            model_name = str(ev["model"])
        elif ev_type == "assistant":
            msg = ev.get("message")
            if isinstance(msg, dict):
                if msg.get("model"):
                    model_name = str(msg["model"])
                text = _extract_assistant_text(msg.get("content"))
                if text:
                    chunks.append(text)
        elif ev_type == "result":
            if ev.get("is_error"):
                error_message = str(ev.get("error") or ev.get("result") or "agy error")
            elif ev.get("result"):
                final_text = str(ev["result"])
            if ev.get("stop_reason"):
                stop_reason = str(ev["stop_reason"])
            usage = ev.get("usage")
            if isinstance(usage, dict):
                usage_totals["input"] = int(usage.get("input_tokens", 0) or 0)
                usage_totals["output"] = int(usage.get("output_tokens", 0) or 0)
                usage_totals["cache_read"] = int(usage.get("cache_read_input_tokens", 0) or 0)
        elif ev_type == "error":
            error_message = str(ev.get("error") or ev.get("message") or "agy error")

    return {
        "text": final_text or "".join(chunks),
        "model": model_name,
        "stop_reason": stop_reason or ("error" if error_message else "end_turn"),
        "error": error_message,
        "session_id": session_id,
        "usage": usage_totals,
    }


def _scan_host_processes() -> list[dict[str, Any]]:
    """Scan non-mesh host processes (antigravity-gui, lifeos-pulse) for complete visibility."""
    try:
        proc = subprocess.run(
            ["ps", "-eo", "pid=,rss=,etime=,comm=,args="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except OSError:
        return []
    if proc.returncode != 0:
        return []

    found: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        parts = line.strip().split(None, 4)
        if len(parts) < 5:
            continue
        pid_s, rss_s, etime, comm, args = parts
        if "systemd-run" in args or "peers-mcp" in args:
            continue
        kind: str | None = None
        if "pulse.ts" in args and comm != "bash":
            kind = "lifeos-pulse"
        elif "/opt/Antigravity/antigravity" in args and "--type=" not in args:
            kind = "antigravity-gui"
        if not kind:
            continue
        try:
            pid = int(pid_s)
            rss_mib = round(int(rss_s) / 1024.0, 1)
        except ValueError:
            continue
        try:
            cwd: str | None = os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            cwd = None
        found.append({"pid": pid, "kind": kind, "rss_mib": rss_mib, "uptime": etime, "cwd": cwd})
    return found


def _query_pulse_health(pulse_url: str) -> dict[str, Any]:
    try:
        with httpx.Client(timeout=2.0) as client:
            resp = client.get(f"{pulse_url.rstrip('/')}/healthz")
            if resp.status_code == 200:
                try:
                    payload = resp.json()
                    if isinstance(payload, dict):
                        return {
                            "reachable": True,
                            "status": payload.get("status", "ok"),
                            "uptime_s": payload.get("uptime"),
                        }
                except ValueError:
                    pass
                return {"reachable": True, "status": "ok"}
            return {"reachable": False, "status_code": resp.status_code}
    except Exception as exc:
        return {"reachable": False, "error": str(exc)}


def _detect_llm_harness(text: str) -> str | None:
    """Detect whether a Dagu step command/script invokes an LLM harness."""
    for harness, pattern in _LLM_STEP_PATTERNS:
        if pattern.search(text):
            return harness
    return None


def _query_running_dagu_llm_calls(
    dagu_url: str,
    *,
    username: str = "",
    password: str = "",
    transport: httpx.BaseTransport | None = None,
) -> list[dict[str, Any]]:
    """Query Dagu for currently running LLM workflow steps (read-only visibility)."""
    base = dagu_url.rstrip("/")
    auth = (username, password) if username and password else None
    try:
        with httpx.Client(timeout=1.5, auth=auth, transport=transport) as client:
            resp = client.get(f"{base}/api/v1/dag-runs", params={"status": 1})
            if resp.status_code != 200:
                return []
            payload = resp.json()
            runs = payload.get("dagRuns", []) if isinstance(payload, dict) else []
            llm_calls: list[dict[str, Any]] = []
            for run in runs:
                if not isinstance(run, dict):
                    continue
                dag_name = str(run.get("name") or "")
                run_id = str(run.get("dagRunId") or "")
                if not dag_name or not run_id:
                    continue
                detail_resp = client.get(f"{base}/api/v1/dag-runs/{dag_name}/{run_id}")
                if detail_resp.status_code != 200:
                    continue
                detail = detail_resp.json()
                run_detail = (
                    detail.get("dagRunDetails")
                    if isinstance(detail, dict) and isinstance(detail.get("dagRunDetails"), dict)
                    else detail
                )
                nodes = run_detail.get("nodes", []) if isinstance(run_detail, dict) else []
                for node in nodes:
                    if not isinstance(node, dict):
                        continue
                    status_label = str(node.get("statusLabel") or "").lower()
                    if status_label != "running" and node.get("status") != 1:
                        continue
                    step = node.get("step") if isinstance(node.get("step"), dict) else {}
                    step_name = str(step.get("id") or step.get("name") or "step")
                    cmd_blob = " ".join(
                        str(step.get(k) or "") for k in ("command", "cmdWithArgs", "script", "run")
                    )
                    harness = _detect_llm_harness(cmd_blob)
                    if not harness:
                        continue
                    llm_calls.append(
                        {
                            "id": f"{run_id}/workflow:{dag_name}:{step_name}",
                            "source": "dagu",
                            "actable": False,
                            "dag_name": dag_name,
                            "run_id": run_id,
                            "step": step_name,
                            "harness": harness,
                            "started_at": str(node.get("startedAt") or run.get("startedAt") or ""),
                        }
                    )
            return llm_calls
    except Exception:
        return []


def _normalize_gateway_session(raw: dict[str, Any]) -> dict[str, Any]:
    state = str(raw.get("state") or "IDLE")
    lifecycle = str(raw.get("lifecycle") or state.lower())
    return {
        "name": str(raw.get("name") or "principal-chat"),
        "kind": str(raw.get("kind") or "chat"),
        "enabled": bool(raw.get("enabled", True)),
        "start": str(raw.get("start") or "on_demand"),
        "unload_on_idle": raw.get("unload_on_idle"),
        "peers_role": str(raw.get("peers_role") or "admin"),
        "source": "principal-gateway",
        "gateway_reachable": True,
        "state": state,
        "lifecycle": lifecycle,
        "active": bool(raw.get("active", False)),
        "busy": bool(raw.get("busy", False)),
        "pid": raw.get("pid"),
        "session_id": raw.get("session_id"),
        "turn_count": int(raw.get("turn_count") or 0),
        "idle_remaining_s": raw.get("idle_remaining_s"),
    }


def _query_gateway_sessions(
    gateway_url: str,
    *,
    gateway_token: str = "",
    transport: httpx.BaseTransport | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Query authenticated mypai-principal-gateway GET /v1/sessions for named sessions."""
    base = gateway_url.rstrip("/")
    unreachable_entry: dict[str, Any] = {
        "name": "principal-chat",
        "kind": "chat",
        "enabled": True,
        "start": "on_demand",
        "unload_on_idle": None,
        "peers_role": "admin",
        "source": "principal-gateway",
        "gateway_reachable": False,
        "state": "IDLE",
        "lifecycle": "stopped",
        "active": False,
        "busy": False,
        "pid": None,
        "session_id": None,
        "turn_count": 0,
        "idle_remaining_s": None,
    }
    headers: dict[str, str] = {}
    if gateway_token:
        headers["Authorization"] = f"Bearer {gateway_token}"
    try:
        with httpx.Client(timeout=1.5, transport=transport) as client:
            resp = client.get(f"{base}/v1/sessions", headers=headers)
            if resp.status_code in (401, 403, 503):
                return {
                    **unreachable_entry,
                    "gateway_reachable": True,
                    "auth_error": resp.status_code,
                }, []
            if resp.status_code != 200:
                return unreachable_entry, []
            payload = resp.json()
            if not isinstance(payload, dict):
                return None, []
            raw_sessions = payload.get("sessions")
            named = (
                [
                    _normalize_gateway_session(item)
                    for item in raw_sessions
                    if isinstance(item, dict)
                ]
                if isinstance(raw_sessions, list)
                else []
            )
            if not named:
                return None, []
            chat_entry = next(
                (s for s in named if s.get("kind") == "chat"),
                None,
            )
            return chat_entry, named
    except Exception:
        return unreachable_entry, []


def _query_principal_chat_status(
    gateway_url: str,
    *,
    gateway_token: str = "",
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any] | None:
    """Query mypai-principal-gateway /v1/sessions for the configured chat session status."""
    chat_entry, _ = _query_gateway_sessions(
        gateway_url,
        gateway_token=gateway_token,
        transport=transport,
    )
    return chat_entry


def create_server(
    *,
    policy: PeersPolicy,
    mesh: OmpMeshClient,
    manager: ManagedPeerManager,
    pulse_url: str = DEFAULT_PULSE_BASE_URL,
    dagu_url: str = DEFAULT_DAGU_BASE_URL,
    dagu_username: str = "",
    dagu_password: str = "",
    dagu_transport: httpx.BaseTransport | None = None,
    gateway_url: str = DEFAULT_GATEWAY_BASE_URL,
    gateway_token: str = "",
    gateway_transport: httpx.BaseTransport | None = None,
) -> MCPServer:
    server = MCPServer(
        name="peers-mcp",
        instructions=(
            "Unified cross-harness peer visibility, live steering (omp daemon.sock mesh, "
            "omp --mode rpc, agy acp), and single-shot delegation."
        ),
    )

    @server.tool(
        name="peers_policy",
        description="Inspect active peers-mcp role, scope, LifeOS gate, allowed_cwds, and mesh status.",
    )
    async def peers_policy() -> dict[str, Any]:
        mesh_ok = await mesh.ensure_connected()
        return {
            "role": policy.role,
            "scope": policy.scope,
            "allow_lifeos_delegate": policy.is_lifeos_allowed(),
            "can_control_external": policy.can_control_external(),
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
            "Operational visibility across ALL peers: live omp/lifeos terminals from daemon.sock "
            "mesh roster, managed omp-rpc/agy-acp workers, running Dagu workflow LLM calls "
            "(read-only), antigravity-gui, and Pulse health."
        ),
    )
    async def list_peers() -> dict[str, Any]:
        mesh_ok = await mesh.ensure_connected()
        mesh_peers = [p for pid, p in sorted(mesh.peers.items()) if pid != mesh.my_pid]
        workflow_llm_calls = _query_running_dagu_llm_calls(
            dagu_url,
            username=dagu_username,
            password=dagu_password,
            transport=dagu_transport,
        )
        principal_chat, named_sessions = _query_gateway_sessions(
            gateway_url,
            gateway_token=gateway_token,
            transport=gateway_transport,
        )
        return {
            "role": policy.role,
            "scope": policy.scope,
            "allow_lifeos_delegate": policy.is_lifeos_allowed(),
            "mesh_connected": mesh_ok,
            "mesh_peers": mesh_peers,
            "managed_workers": [w.snapshot() for w in manager.workers.values()],
            "principal_chat": principal_chat,
            "named_sessions": named_sessions,
            "workflow_llm_calls": workflow_llm_calls,
            "host_processes": _scan_host_processes(),
            "pulse": _query_pulse_health(pulse_url),
            "inbox_count": len(mesh.inbox),
        }

    @server.tool(
        name="send_peer",
        description=(
            "Send a live message/steer to a peer: either a live omp/lifeos terminal (`pid:<N>` or `<N>` "
            "or `<N>/<subagent>` over daemon.sock mesh) or a managed `omp-rpc`/`agy-acp` worker (`peer_id`)."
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
        if target in manager.workers:
            return await manager.send(
                peer_id=target,
                message=message,
                mode=mode,
                wait_reply=wait_reply,
                timeout_s=float(max(5, min(timeout_s, 1800))),
            )

        m = PEER_ADDR_RE.match(target)
        if not m:
            raise ToolError(
                f"Unknown peer target '{target}'. Pass a managed peer_id or live omp PID ('pid:<N>' / '<N>')."
            )
        to_pid = int(m.group(1))
        subagent = m.group(2)

        await mesh.ensure_connected()
        peer_info = mesh.peers.get(to_pid)
        if peer_info is not None:
            policy.check_peer_target_cwd(peer_info.get("cwd") or peer_info.get("project"))

        return await mesh.send(
            to_pid=to_pid,
            body=message,
            subagent=subagent,
            wait_reply=wait_reply,
            timeout_s=float(max(5, min(timeout_s, 1800))),
        )

    @server.tool(
        name="read_inbox",
        description="Read incoming mesh replies (default) or buffered messages from a managed worker.",
    )
    async def read_inbox(peer_id: str = "", clear: bool = True) -> dict[str, Any]:
        if peer_id.strip():
            msgs = manager.read_worker_messages(peer_id.strip(), clear=clear)
            return {"source": peer_id.strip(), "messages": msgs}
        return {"source": "omp-daemon-mesh", "messages": mesh.read_inbox(clear=clear)}

    @server.tool(
        name="spawn_peer",
        description=(
            "Spawn a persistent steerable worker: `omp-rpc` (`omp --mode rpc`, joins daemon.sock) "
            "or `agy-acp` (`agy acp`, JSON-RPC 2.0)."
        ),
    )
    async def spawn_peer(
        harness: Literal["omp-rpc", "agy-acp"],
        cwd: str,
        model: str = "",
        thinking: str = "",
        session_id: str = "",
        title: str = "",
    ) -> dict[str, Any]:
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

    def _signal_external_peer(target: str, sig: signal.Signals) -> dict[str, Any]:
        if not policy.can_control_external():
            raise ToolError(
                f"Unknown managed peer_id '{target}'. Role '{policy.role}' can only control "
                "managed workers it spawned; use --role=admin to abort/stop external peers."
            )
        m = PEER_ADDR_RE.match(target)
        if not m:
            raise ToolError(
                f"Cannot signal '{target}': pass a managed peer_id or external PID ('pid:<N>' / '<N>')."
            )
        pid = int(m.group(1))
        if pid <= 1 or pid == os.getpid():
            raise ToolError(f"Refusing to signal protected PID {pid}.")
        try:
            os.kill(pid, sig)
        except ProcessLookupError as exc:
            raise ToolError(f"External peer PID {pid} is not running.") from exc
        except PermissionError as exc:
            raise ToolError(f"Permission denied signaling PID {pid}.") from exc
        return {
            "peer_id": target,
            "pid": pid,
            "status": "signaled",
            "signal": sig.name,
            "role": "admin",
        }

    @server.tool(
        name="abort_peer",
        description=(
            "Cancel an in-flight turn on a managed worker owned by this peers-mcp "
            "(or send SIGINT to any listed external peer when running with --role=admin)."
        ),
    )
    async def abort_peer(peer_id: str) -> dict[str, Any]:
        target = peer_id.strip()
        if target in manager.workers:
            return await manager.abort(target)
        return _signal_external_peer(target, signal.SIGINT)

    @server.tool(
        name="stop_peer",
        description=(
            "Shut down a managed worker owned by this peers-mcp "
            "(or send SIGTERM to any listed external peer when running with --role=admin)."
        ),
    )
    async def stop_peer(peer_id: str) -> dict[str, Any]:
        target = peer_id.strip()
        if target in manager.workers:
            return await manager.stop(target)
        return _signal_external_peer(target, signal.SIGTERM)

    @server.tool(
        name="run_once",
        description=(
            "Run a clean single-shot structured JSON task on `omp` (`omp -p --mode=json`) "
            "or `agy` (`agy -p --output-format stream-json`)."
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
                manager._resolve_ephemeral_omp(),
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

        # harness == "agy"
        cmd = [manager._resolve_ephemeral_agy(), "--output-format", "stream-json"]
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
        choices=("peer", "resident", "admin"),
        default=None,
        help="Trust role: peer, resident, or admin (default: PEERS_ROLE env, else resident for --scope=local / peer for sanitized).",
    )
    parser.add_argument(
        "--scope",
        choices=("local", "sanitized"),
        default="sanitized",
        help="Execution scope: sanitized (default, fail-closed for agy) or local (for omp).",
    )
    parser.add_argument(
        "--allow-lifeos-delegate",
        action="store_true",
        default=False,
        help="Allow sanitized peer role to steer/spawn peers under ~/agent-private.",
    )
    parser.add_argument(
        "--title",
        default=None,
        help="Mesh peer title advertised on daemon.sock (default: antigravity-bridge or omp-peers).",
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
        help="Dagu REST API base URL for running workflow LLM visibility (default: http://127.0.0.1:22080).",
    )
    parser.add_argument(
        "--gateway-url",
        default=os.environ.get("PRINCIPAL_GATEWAY_URL", DEFAULT_GATEWAY_BASE_URL),
        help="Principal gateway base URL for principal-chat visibility (default: http://127.0.0.1:22085).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    env_role = os.environ.get("PEERS_ROLE", "").strip().lower()
    resolved_role = (
        args.role
        or (env_role if env_role in ("peer", "resident", "admin") else None)
        or ("resident" if args.scope == "local" else "peer")
    )
    policy = PeersPolicy.load(
        scope=args.scope,
        role=resolved_role,
        cli_allow_lifeos=args.allow_lifeos_delegate,
    )
    title = args.title or ("antigravity-bridge" if args.scope == "sanitized" else "omp-peers")
    mesh = OmpMeshClient(
        daemon_dir=Path(args.daemon_dir).expanduser(),
        title=title,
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


if __name__ == "__main__":
    main()
