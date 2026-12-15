"""peers-mcp: unified cross-harness agent-to-agent visibility, steering & worker MCP server.

Native protocol hub over Arch system Python:
- Live omp / lifeos terminals: attaches directly to ~/.omp/run/daemon/daemon.sock
  (global `agents` room v3, LF-delimited JSON) for live roster pushes, mid-turn steering,
  delivery receipts, and two-way replies.
- Spawned persistent omp / lifeos workers: `omp --mode rpc` / `lifeos --rpc` using the
  shared `mypai.rpc.OmpRpcTransport` (16 MiB frame buffer, async stderr drain, EOF cleanup).
- Spawned persistent agy workers: `agy acp` (JSON-RPC 2.0 Agent Client Protocol).
- Gateway named sessions (`session:<name>`): graceful start/stop/abort/send via
  authenticated `:22085/v1/sessions/{name}/...`.
- Single-shot runs: `omp-call --local --ephemeral -p --mode=json` and `agy-call --ephemeral --output-format stream-json`.

Safety & Privacy:
- Single monotonic role ladder (`--role=limited|peer|coordinator|admin`, env `PEERS_ROLE`, default `limited`):
  * `limited`: read-only inspection (`list_peers`, `peers_policy`) and `~/agent-shared`
    only; cannot message `lifeos` / `session:*` peers or spawn outside `~/agent-shared`.
  * `peer`: everything `limited` has PLUS messaging `lifeos` / `session:*` peers and
    spawning workers in any mounted `cwd`; controls only its own managed workers.
  * `coordinator` (e.g. `principal-chat`): everything `peer` has PLUS graceful
    start/stop/abort of configured gateway named sessions (`:22085/v1/sessions/...`)
    and stopping runaway Dagu workflow runs (`:22080/dagu/api/v1/dag-runs/.../stop`),
    without raw `os.kill` on interactive user terminals.
  * `admin` (interactive `antigravity` GUI & interactive `omp`/`lifeos` terminals):
    everything `coordinator` has PLUS raw `SIGINT`/`SIGTERM` on listed external processes.
- `list_peers` ALWAYS returns the complete flat `ps`-like `agents[]` list; caller role
  determines each entry's `actions[]`.
- No recursion: spawned `omp`/`lifeos` children receive `--only-mcp=local-tools`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import signal
import time
import urllib.parse
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from mypai.defaults import (
    DEFAULT_DAGU_BASE_URL,
    DEFAULT_PULSE_BASE_URL,
    default_omp_daemon_dir,
)
from mypai.defaults import (
    DEFAULT_GATEWAY_URL as DEFAULT_GATEWAY_BASE_URL,
)
from mypai.rpc.process import (
    RPC_STREAM_LIMIT_BYTES,
    OmpRpcTransport,
    extract_assistant_text,
    extract_session_id_from_file,
    iso_utc,
    read_omp_session_titles,
)

Role = Literal["limited", "peer", "coordinator", "admin"]
VALID_ROLES: tuple[Role, ...] = ("limited", "peer", "coordinator", "admin")

DEFAULT_OMP_DAEMON_DIR = str(default_omp_daemon_dir())
_SAFE_PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
PEER_ADDR_RE = re.compile(r"^(?:pid:)?(\d+)(?:/([A-Za-z0-9_.-]+))?$")
SESSION_ADDR_RE = re.compile(r"^session:([A-Za-z0-9_.-]+)$")
DAGU_ADDR_RE = re.compile(r"^dagu:([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)(?:/(.+))?$")
_LLM_STEP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("lifeos", re.compile(r"\b(?:omp-call\b[^\n]*--lifeos|lifeos)\b")),
    ("omp", re.compile(r"\b(?:omp-call|omp)\b")),
    ("agy", re.compile(r"\b(?:agy-call|agy)\b")),
    ("llm", re.compile(r"/v1/chat/completions|local-router")),
)


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _validate_path_segment(value: str, label: str) -> str:
    """Validate and URL-encode a single path segment, rejecting traversal or special chars."""
    if not _SAFE_PATH_SEGMENT_RE.match(value) or value in (".", ".."):
        raise ToolError(f"Invalid {label}: {value!r}")
    return urllib.parse.quote(value, safe="")


def _epoch_to_iso(ts: float | int | None) -> str | None:
    if ts is None:
        return None
    val = float(ts)
    if val <= 0:
        return None
    # Handle millisecond timestamps (e.g. omp daemon lastActivity)
    if val > 1e11:
        val /= 1000.0
    return iso_utc(datetime.fromtimestamp(val, tz=timezone.utc))


def _normalize_status(raw: Any, *, default: str = "idle") -> str:
    text = str(raw or "").strip().lower()
    if not text:
        return default
    mapping = {
        "ok": "active",
        "healthy": "active",
        "busy": "running",
        "working": "running",
        "streaming": "running",
        "in_progress": "running",
        "crashed": "exited",
    }
    return mapping.get(text, text)


@dataclass(frozen=True)
class PeersPolicy:
    """Explicit 4-tier monotonic role policy for peers-mcp (limited < peer < coordinator < admin)."""

    allowed_cwds: tuple[Path, ...]
    private_root: Path
    home_dir: Path
    role: Role = "limited"

    def is_lifeos_allowed(self) -> bool:
        """Return whether talking to LifeOS / gateway sessions and arbitrary mounted cwds is permitted."""
        return self.role in ("peer", "coordinator", "admin")

    def can_manage_gateway_sessions(self) -> bool:
        """Return whether this caller may gracefully start/stop/abort gateway sessions & Dagu runs."""
        return self.role in ("coordinator", "admin")

    def can_signal_external(self) -> bool:
        """Return whether this caller may send SIGINT/SIGTERM to external OS processes."""
        return self.role == "admin"

    def can_message_cwd(self, peer_cwd: str | None) -> bool:
        """Return whether messaging a peer working in peer_cwd is permitted."""
        if self.is_lifeos_allowed() or not peer_cwd:
            return True
        resolved = Path(peer_cwd).expanduser().resolve()
        return not _is_relative_to(resolved, self.private_root)

    def can_message_peer(self, peer_info: dict[str, Any] | None) -> bool:
        """Fail-closed check for whether messaging a live mesh peer is permitted."""
        if self.is_lifeos_allowed():
            return True
        if peer_info is None:
            return False
        raw_cwd = peer_info.get("cwd") or peer_info.get("project")
        if not isinstance(raw_cwd, str) or not raw_cwd.strip():
            return False
        title = str(peer_info.get("title") or peer_info.get("name") or "")
        resolved = Path(raw_cwd).expanduser().resolve()
        is_lifeos = _is_relative_to(resolved, self.private_root) or ("lifeos" in title.lower())
        if is_lifeos:
            return False
        return any(_is_relative_to(resolved, root) for root in self.allowed_cwds)

    @classmethod
    def load(
        cls,
        *,
        role: Role | None = None,
        home_dir: Path | None = None,
        environ: dict[str, str] | os._Environ[str] | None = None,
    ) -> PeersPolicy:
        env = os.environ if environ is None else environ
        home = (home_dir or Path.home()).resolve()
        private_root = (home / "agent-private").resolve()

        raw_role = (role or env.get("PEERS_ROLE", "")).strip().lower()
        if raw_role in VALID_ROLES:
            resolved_role: Role = raw_role  # type: ignore[assignment]
        else:
            resolved_role = "limited"

        allowed_cwds = ((home / "agent-shared").resolve(),)

        return cls(
            allowed_cwds=allowed_cwds,
            private_root=private_root,
            home_dir=home,
            role=resolved_role,
        )

    def check_cwd(self, raw_cwd: str, *, require_exists: bool = True) -> Path:
        """Validate target cwd against the monotonic role ladder."""
        if not raw_cwd or not raw_cwd.strip():
            raise ToolError("cwd is required")
        resolved = Path(raw_cwd).expanduser().resolve()
        if require_exists and not resolved.is_dir():
            raise ToolError(f"Target cwd does not exist or is not a directory: {resolved}")

        if self.is_lifeos_allowed():
            return resolved

        if _is_relative_to(resolved, self.private_root):
            raise ToolError(
                f"Access denied for role '{self.role}': {resolved} is under {self.private_root}. "
                "Requires --role=peer, coordinator, or admin."
            )

        if any(_is_relative_to(resolved, root) for root in self.allowed_cwds):
            return resolved

        allowed_str = ", ".join(str(r) for r in self.allowed_cwds)
        raise ToolError(
            f"Access denied for role '{self.role}': {resolved} is outside allowed_cwds ({allowed_str})."
        )

    def check_peer_target_cwd(self, peer_cwd: str | None) -> None:
        """Gate messaging an external mesh peer whose cwd is under ~/agent-private."""
        if self.can_message_cwd(peer_cwd):
            return
        resolved = Path(str(peer_cwd)).expanduser().resolve()
        raise ToolError(
            f"Messaging private peer ({resolved}) is blocked for role '{self.role}'. "
            "Requires --role=peer, coordinator, or admin."
        )

    def check_peer_target(self, peer_info: dict[str, Any] | None, *, target: str = "") -> None:
        """Fail-closed gate for messaging an external mesh peer."""
        if self.can_message_peer(peer_info):
            return
        label = target or "peer"
        if peer_info is None:
            raise ToolError(
                f"Messaging unknown peer ({label}) is blocked for role '{self.role}'. "
                "Requires --role=peer, coordinator, or admin."
            )
        raise ToolError(
            f"Messaging peer ({label}) is blocked for role '{self.role}'. "
            "Requires --role=peer, coordinator, or admin."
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

        writer: asyncio.StreamWriter | None = None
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

            self._reader_task = asyncio.create_task(self._reader_loop())
            await asyncio.sleep(0.05)
            return True
        except BaseException as exc:
            if writer is not None and self._writer is not writer:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
            if isinstance(exc, Exception):
                self.last_error = str(exc)
                self.connected = False
                return False
            raise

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
            for waiters in self._reply_waiters.values():
                for fut in waiters:
                    if not fut.done():
                        fut.set_exception(RuntimeError("omp daemon mesh disconnected"))
            self._reply_waiters.clear()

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
                "received_at": iso_utc(datetime.now(timezone.utc)),
            }
            self.inbox.append(entry)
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
        # omp's mesh-link.ts addresses the target instance's main agent as "Main".
        to_agent = subagent or "Main"
        display_target = f"pid:{to_pid}/{to_agent}" if subagent else f"pid:{to_pid}"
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
            "target": display_target,
            "status": str(receipt.get("outcome") or "delivered").lower(),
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
                result["text"] = reply.get("body", "")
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
    """A persistent omp-rpc, lifeos-rpc, or agy-acp worker spawned and owned by this peers-mcp."""

    peer_id: str
    harness: Literal["omp-rpc", "agy-acp", "lifeos-rpc"]
    cwd: str
    session_id: str
    title: str
    transport: OmpRpcTransport
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    status: str = "idle"
    last_text: str = ""
    last_error: str | None = None
    acp_session_id: str | None = None
    messages: list[dict[str, Any]] = field(default_factory=list)
    _rpc_seq: int = 0
    _pending_rpc: dict[int, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    _turn_done: asyncio.Future[dict[str, Any]] | None = None
    _turn_req_id: str | None = None
    _stream_chunks: list[str] = field(default_factory=list)
    _send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def proc(self) -> asyncio.subprocess.Process | None:
        return self.transport.proc

    def snapshot(self) -> dict[str, Any]:
        rc = self.transport.returncode
        effective_status = "exited" if rc is not None else self.status
        snap: dict[str, Any] = {
            "peer_id": self.peer_id,
            "harness": self.harness,
            "pid": self.transport.pid,
            "cwd": self.cwd,
            "session_id": self.session_id,
            "acp_session_id": self.acp_session_id,
            "title": self.title,
            "status": effective_status,
            "returncode": rc,
            "started_at": iso_utc(self.created_at),
            "uptime_s": round((datetime.now(timezone.utc) - self.created_at).total_seconds(), 1),
            "last_text_preview": self.last_text[:200],
        }
        err = self.last_error or self.transport.last_error
        if err:
            snap["last_error"] = err
        return snap


class ManagedPeerManager:
    """Spawns, steers, aborts, and stops owned `omp --mode rpc`, `lifeos --rpc`, and `agy acp` workers."""

    def __init__(
        self,
        *,
        omp_bin: str | None = None,
        agy_bin: str | None = None,
        lifeos_bin: str | None = None,
    ) -> None:
        self._omp_bin = omp_bin
        self._agy_bin = agy_bin
        self._lifeos_bin = lifeos_bin
        self.workers: dict[str, ManagedWorker] = {}

    def _resolve_omp(self) -> str:
        path = self._omp_bin or shutil.which("omp")
        if not path:
            raise ToolError("omp executable not found on PATH")
        return path

    def _resolve_lifeos(self) -> str:
        path = (
            self._lifeos_bin
            or os.environ.get("MYPAI_LIFEOS_BIN", "").strip()
            or shutil.which("lifeos")
        )
        if not path:
            candidate = Path.home() / ".local" / "bin" / "lifeos"
            if candidate.is_file():
                path = str(candidate)
        if not path:
            raise ToolError("lifeos executable not found on PATH")
        return path

    def _resolve_ephemeral_omp_cmd(self) -> list[str]:
        """Return command prefix for one-shot omp runs (`omp-call --local --ephemeral`)."""
        if self._omp_bin:
            return [self._omp_bin]
        path = shutil.which("omp-call")
        if not path:
            raise ToolError("omp-call executable not found on PATH")
        return [path, "--local", "--ephemeral"]

    def _resolve_agy(self) -> str:
        path = self._agy_bin or shutil.which("agy") or os.environ.get("PI_AGY_PATH", "/usr/bin/agy")
        if not path or not Path(path).exists():
            raise ToolError(f"agy executable not found: {path}")
        return path

    def _resolve_ephemeral_agy_cmd(self) -> list[str]:
        """Return command prefix for one-shot agy runs (`agy-call --ephemeral`)."""
        if self._agy_bin:
            return [self._agy_bin]
        path = shutil.which("agy-call")
        if not path:
            raise ToolError("agy-call executable not found on PATH")
        return [path, "--ephemeral"]

    async def spawn(
        self,
        *,
        harness: Literal["omp-rpc", "agy-acp", "lifeos-rpc"],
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

        env = dict(os.environ)
        env["LIFEOS_NOTIFICATION_CHANNEL"] = "headless"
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
        elif harness == "lifeos-rpc":
            cmd = [
                self._resolve_lifeos(),
                "--rpc",
                "--quiet",
                "--cwd",
                str(cwd),
                "--session-id",
                sid,
                "--peers-role",
                "peer",
                "--no-session",
                "--no-title",
                "--no-judge",
                "--no-spotlight",
                "--only-mcp=local-tools",
            ]
            if title.strip():
                cmd.extend(["--name", title.strip()])
            if model.strip():
                cmd.append(f"--model={model.strip()}")
            if thinking.strip():
                cmd.append(f"--thinking={thinking.strip()}")
            env["OMP_VOICE"] = "0"
        else:
            cmd = [self._resolve_agy(), "acp"]

        worker_ref: list[ManagedWorker] = []

        def _on_frame(msg: dict[str, Any]) -> None:
            if not worker_ref:
                return
            w = worker_ref[0]
            if w.harness == "agy-acp":
                self._handle_acp_frame(w, msg)
            else:
                self._handle_omp_rpc_frame(w, msg)

        def _on_exit(rc: int | None, reader_error: str | None) -> None:
            if not worker_ref:
                return
            w = worker_ref[0]
            if reader_error:
                w.last_error = reader_error
            w.status = "exited"
            for fut in w._pending_rpc.values():
                if not fut.done():
                    fut.set_exception(RuntimeError(f"worker {w.peer_id} exited"))
            w._pending_rpc.clear()
            if w._turn_done is not None and not w._turn_done.done():
                exit_result: dict[str, Any] = {
                    "text": w.last_text,
                    "status": "exited",
                    "returncode": rc,
                }
                if w.last_error:
                    exit_result["error"] = w.last_error
                w._turn_done.set_result(exit_result)

        transport = OmpRpcTransport(
            name=peer_id,
            on_frame=_on_frame,
            on_exit=_on_exit,
            stream_limit_bytes=RPC_STREAM_LIMIT_BYTES,
        )
        worker = ManagedWorker(
            peer_id=peer_id,
            harness=harness,
            cwd=str(cwd),
            session_id=sid,
            title=title.strip() or peer_id,
            transport=transport,
        )
        worker_ref.append(worker)
        await transport.start(cmd, cwd=cwd, env=env, headless_notifications=True)
        self.workers[peer_id] = worker

        if harness == "agy-acp":
            try:
                await self._init_acp(worker)
            except BaseException:
                self.workers.pop(peer_id, None)
                await transport.terminate()
                raise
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
        worker._rpc_seq += 1
        req_id = worker._rpc_seq
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        worker._pending_rpc[req_id] = fut

        frame = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        await worker.transport.send_json(frame)
        try:
            resp = await asyncio.wait_for(fut, timeout=timeout_s)
        except TimeoutError as exc:
            worker._pending_rpc.pop(req_id, None)
            raise ToolError(f"ACP {method} timed out after {timeout_s}s") from exc
        if "error" in resp:
            raise ToolError(f"ACP {method} error: {resp['error']}")
        result = resp.get("result")
        return result if isinstance(result, dict) else {"value": result}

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
                text = extract_assistant_text(m.get("content"))
                if text:
                    worker.last_text = text
        elif ev_type == "prompt_result":
            req_id = msg.get("id")
            if worker._turn_req_id and req_id and req_id != worker._turn_req_id:
                return
            was_running = worker.status == "running"
            worker.status = "idle"
            raw_err = msg.get("error")
            err = str(raw_err.get("message") or raw_err) if isinstance(raw_err, dict) else raw_err
            entry: dict[str, Any] = {
                "text": worker.last_text,
                "status": str(msg.get("status") or "completed").lower(),
                "received_at": iso_utc(datetime.now(timezone.utc)),
            }
            if err:
                entry["error"] = str(err)
            if was_running:
                worker.messages.append(entry)
            if worker._turn_done is not None and not worker._turn_done.done():
                worker._turn_done.set_result(entry)
        elif ev_type == "agent_end":
            if msg.get("isTerminal") is False:
                return
            was_running = worker.status == "running"
            worker.status = "idle"
            entry = {
                "text": worker.last_text,
                "status": "completed",
                "received_at": iso_utc(datetime.now(timezone.utc)),
            }
            if was_running:
                worker.messages.append(entry)
            if worker._turn_done is not None and not worker._turn_done.done():
                worker._turn_done.set_result(entry)
        elif ev_type == "response" and msg.get("success") is False:
            req_id = msg.get("id")
            if worker._turn_req_id and req_id == worker._turn_req_id:
                worker.status = "idle"
                entry = {
                    "text": worker.last_text,
                    "status": "error",
                    "error": str(msg.get("error") or "RPC error"),
                    "received_at": iso_utc(datetime.now(timezone.utc)),
                }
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

        async with worker._send_lock:
            if not worker.transport.is_running:
                raise ToolError(f"Worker {peer_id} is no longer running")

            if worker.harness == "agy-acp":
                if not worker.acp_session_id:
                    raise ToolError(f"ACP worker {peer_id} has no active session")
                worker.status = "running"
                worker._stream_chunks.clear()
                worker.last_text = ""
                try:
                    res = await self._acp_call(
                        worker,
                        "session/prompt",
                        {
                            "sessionId": worker.acp_session_id,
                            "prompt": [{"type": "text", "text": message}],
                        },
                        timeout_s=timeout_s,
                    )
                finally:
                    worker.status = "idle"
                text = worker.last_text or str(res.get("text", ""))
                worker.messages.append(
                    {"text": text, "received_at": iso_utc(datetime.now(timezone.utc))}
                )
                return {
                    "target": peer_id,
                    "status": "completed",
                    "stop_reason": res.get("stopReason", "end_turn"),
                    "text": text,
                }

            rpc_type = mode if worker.status == "running" else "prompt"
            if mode == "prompt":
                rpc_type = "prompt"
            if rpc_type == "prompt":
                worker.last_text = ""
            worker._rpc_seq += 1
            req_id = f"req-{worker._rpc_seq}"
            worker._turn_req_id = req_id
            worker.status = "running"
            if wait_reply:
                worker._turn_done = asyncio.get_running_loop().create_future()

            await worker.transport.send_json({"id": req_id, "type": rpc_type, "message": message})

            if not wait_reply:
                return {"target": peer_id, "dispatched": rpc_type, "status": "running"}

            assert worker._turn_done is not None
            try:
                done = await asyncio.wait_for(worker._turn_done, timeout=timeout_s)
                resp: dict[str, Any] = {
                    "target": peer_id,
                    "dispatched": rpc_type,
                    "status": str(done.get("status") or "completed").lower(),
                    "text": done.get("text", ""),
                }
                if done.get("error"):
                    resp["error"] = done["error"]
                return resp
            except TimeoutError as exc:
                raise ToolError(
                    f"Timed out waiting for {worker.harness} worker {peer_id} after {timeout_s}s"
                ) from exc
            finally:
                worker._turn_done = None
                worker._turn_req_id = None

    async def abort(self, peer_id: str) -> dict[str, Any]:
        worker = self.workers.get(peer_id)
        if worker is None:
            raise ToolError(
                f"Cannot abort '{peer_id}': only managed workers spawned by this peers-mcp "
                "instance can be aborted (external terminal sessions are protected)."
            )
        if not worker.transport.is_running:
            return {"peer_id": peer_id, "aborted": False, "reason": "already exited"}

        if worker.harness == "agy-acp":
            if worker.acp_session_id:
                await worker.transport.send_json(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/cancel",
                        "params": {"sessionId": worker.acp_session_id},
                    }
                )
            return {"peer_id": peer_id, "aborted": True}

        await worker.transport.send_json({"type": "abort"})
        return {"peer_id": peer_id, "aborted": True}

    async def stop(self, peer_id: str) -> dict[str, Any]:
        worker = self.workers.pop(peer_id, None)
        if worker is None:
            raise ToolError(
                f"Cannot stop '{peer_id}': only managed workers spawned by this peers-mcp "
                "instance can be stopped (external terminal sessions are protected)."
            )
        rc = await worker.transport.shutdown_eof(eof_timeout=2.0, term_timeout=3.0)
        return {"peer_id": peer_id, "stopped": True, "returncode": rc}

    async def stop_all(self) -> None:
        for pid in list(self.workers.keys()):
            try:
                await self.stop(pid)
            except Exception:
                pass

    def read_worker_messages(self, peer_id: str, *, clear: bool = True) -> list[dict[str, Any]]:
        worker = self.workers.get(peer_id)
        if worker is None:
            raise ToolError(f"Unknown managed worker: {peer_id}")
        items = list(worker.messages)
        if clear:
            worker.messages.clear()
        return items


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
                text = extract_assistant_text(msg.get("content"))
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
                text = extract_assistant_text(msg.get("content"))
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


async def _scan_host_processes_async() -> list[dict[str, Any]]:
    """Asynchronously scan non-mesh host processes (antigravity-gui, lifeos-pulse)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ps",
            "-eo",
            "pid=,rss=,etime=,comm=,args=",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
    except (OSError, TimeoutError):
        return []
    if proc.returncode != 0:
        return []

    found: list[dict[str, Any]] = []
    for line in out_b.decode("utf-8", errors="replace").splitlines():
        parts = line.strip().split(None, 4)
        if len(parts) < 5:
            continue
        pid_s, rss_s, etime, comm, args = parts
        if "systemd-run" in args or "peers-mcp" in args:
            continue
        kind: str | None = None
        if "pulse.ts" in args and comm != "bash":
            kind = "pulse"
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


async def _query_pulse_health_async(
    pulse_url: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=2.0, transport=transport) as client:
            resp = await client.get(f"{pulse_url.rstrip('/')}/healthz")
            if resp.status_code == 200:
                try:
                    payload = resp.json()
                    if isinstance(payload, dict):
                        return {
                            "reachable": True,
                            "status": _normalize_status(payload.get("status", "active")),
                            "uptime_s": payload.get("uptime"),
                        }
                except ValueError:
                    pass
                return {"reachable": True, "status": "active"}
            return {"reachable": False, "status": "degraded", "status_code": resp.status_code}
    except Exception as exc:
        return {"reachable": False, "status": "unreachable", "error": str(exc)}


def _detect_llm_harness(text: str) -> str | None:
    """Detect whether a Dagu step command/script invokes an LLM harness."""
    for harness, pattern in _LLM_STEP_PATTERNS:
        if pattern.search(text):
            return harness
    return None


async def _query_running_dagu_llm_calls_async(
    dagu_url: str,
    *,
    username: str = "",
    password: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, Any]]:
    """Asynchronously query Dagu for currently running LLM workflow steps."""
    base = dagu_url.rstrip("/")
    auth = httpx.BasicAuth(username, password) if username and password else None
    try:
        async with httpx.AsyncClient(timeout=2.0, auth=auth, transport=transport) as client:
            resp = await client.get(f"{base}/api/v1/dag-runs", params={"status": 1})
            if resp.status_code != 200:
                return []
            payload = resp.json()
            runs = payload.get("dagRuns", []) if isinstance(payload, dict) else []
            run_targets: list[tuple[str, str, dict[str, Any]]] = []
            for run in runs:
                if not isinstance(run, dict):
                    continue
                dag_name = str(run.get("name") or "")
                run_id = str(run.get("dagRunId") or "")
                if dag_name and run_id:
                    run_targets.append((dag_name, run_id, run))
            if not run_targets:
                return []

            detail_resps = await asyncio.gather(
                *(
                    client.get(
                        f"{base}/api/v1/dag-runs/{urllib.parse.quote(dag_name, safe='')}/{urllib.parse.quote(run_id, safe='')}"
                    )
                    for dag_name, run_id, _ in run_targets
                ),
                return_exceptions=True,
            )
            llm_calls: list[dict[str, Any]] = []
            for (dag_name, run_id, run), detail_resp in zip(run_targets, detail_resps, strict=True):
                if isinstance(detail_resp, BaseException) or detail_resp.status_code != 200:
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
                    started_at = str(node.get("startedAt") or run.get("startedAt") or "") or None
                    llm_calls.append(
                        {
                            "id": f"dagu:{dag_name}/{run_id}/{step_name}",
                            "dag": dag_name,
                            "run_id": run_id,
                            "step": step_name,
                            "harness": harness,
                            "started_at": started_at,
                        }
                    )
            return llm_calls
    except Exception:
        return []


async def _query_gateway_sessions_async(
    gateway_url: str,
    *,
    gateway_token: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[bool, list[dict[str, Any]], int | None]:
    """Asynchronously query authenticated GET /v1/sessions on mypai-principal-gateway."""
    base = gateway_url.rstrip("/")
    headers: dict[str, str] = {}
    if gateway_token:
        headers["Authorization"] = f"Bearer {gateway_token}"
    try:
        async with httpx.AsyncClient(timeout=2.0, transport=transport) as client:
            resp = await client.get(f"{base}/v1/sessions", headers=headers)
            if resp.status_code in (401, 403, 503):
                return True, [], resp.status_code
            if resp.status_code != 200:
                return False, [], resp.status_code
            payload = resp.json()
            if not isinstance(payload, dict):
                return True, [], None
            raw_sessions = payload.get("sessions")
            if not isinstance(raw_sessions, list):
                return True, [], None
            return True, [item for item in raw_sessions if isinstance(item, dict)], None
    except Exception:
        return False, [], None


def _build_unified_agents(
    *,
    policy: PeersPolicy,
    mesh_peers: list[dict[str, Any]],
    managed_workers: list[ManagedWorker],
    gateway_reachable: bool,
    gateway_sessions: list[dict[str, Any]],
    gateway_auth_error: int | None,
    workflow_llm_calls: list[dict[str, Any]],
    host_processes: list[dict[str, Any]],
    pulse_health: dict[str, Any],
) -> list[dict[str, Any]]:
    """Assemble the single flat `ps`-like `agents[]` execution list with role-computed actions."""
    agents: list[dict[str, Any]] = []
    mesh_by_pid: dict[int, dict[str, Any]] = {}
    for p in mesh_peers:
        pid = p.get("pid")
        if isinstance(pid, int):
            mesh_by_pid[pid] = p
    claimed_pids: set[int] = set()

    # 1. Gateway named sessions (`session:<name>`)
    for sess in gateway_sessions:
        name = str(sess.get("name") or "unnamed")
        enabled = bool(sess.get("enabled", True))
        raw_state = _normalize_status(sess.get("state"), default="idle")
        busy = bool(sess.get("busy", False))
        if not enabled:
            status = "disabled"
        elif busy:
            status = "running"
        else:
            status = raw_state
        pid = sess.get("pid") if isinstance(sess.get("pid"), int) else None
        mesh_registered = False
        if pid is not None:
            claimed_pids.add(pid)
            mesh_registered = pid in mesh_by_pid

        actions: list[str] = []
        if enabled:
            if policy.can_manage_gateway_sessions():
                actions.extend(["start", "stop", "abort"])
            if policy.is_lifeos_allowed():
                actions.append("send")

        agents.append(
            {
                "id": f"session:{name}",
                "pid": pid,
                "source": f"{pid}/omp" if pid is not None else f"session/{name}",
                "type": "headless-harness",
                "llm": "local",
                "created_at": sess.get("started_at"),
                "title": name,
                "status": status,
                "cwd": sess.get("cwd"),
                "owner": "gateway",
                "started_at": sess.get("started_at"),
                "actions": actions,
                "meta": {
                    "kind": str(sess.get("kind") or "agent"),
                    "legacy_type": "gateway-session",
                    "enabled": enabled,
                    "start": str(sess.get("start") or "on_demand"),
                    "peers_role": str(sess.get("peers_role") or "peer"),
                    "session_id": sess.get("session_id"),
                    "turn_count": int(sess.get("turn_count") or 0),
                    "idle_remaining_s": sess.get("idle_remaining_s"),
                    "mesh_registered": mesh_registered,
                    "gateway_reachable": gateway_reachable,
                },
            }
        )

    if not gateway_reachable or gateway_auth_error is not None:
        agents.append(
            {
                "id": "session:gateway",
                "pid": None,
                "source": "session/gateway",
                "type": "headless-harness",
                "llm": "local",
                "created_at": None,
                "title": "principal-gateway",
                "status": "degraded" if gateway_auth_error is not None else "unreachable",
                "cwd": None,
                "owner": "gateway",
                "started_at": None,
                "actions": [],
                "meta": {
                    "legacy_type": "gateway-session",
                    "gateway_reachable": gateway_reachable,
                    "auth_error": gateway_auth_error,
                },
            }
        )

    # 2. Managed workers spawned by this peers-mcp (`omp-rpc`, `lifeos-rpc`, `agy-acp`)
    for worker in managed_workers:
        snap = worker.snapshot()
        pid = snap.get("pid") if isinstance(snap.get("pid"), int) else None
        mesh_registered = False
        if pid is not None:
            claimed_pids.add(pid)
            mesh_registered = pid in mesh_by_pid
        actions = (
            ["send", "read_inbox", "abort", "stop"]
            if snap["status"] != "exited"
            else ["read_inbox", "stop"]
        )
        worker_harness = "agy" if worker.harness == "agy-acp" else "omp"
        worker_llm = "cloud" if worker.harness == "agy-acp" else "local"
        agents.append(
            {
                "id": worker.peer_id,
                "pid": pid,
                "source": f"{pid}/{worker_harness}"
                if pid is not None
                else f"worker/{worker.peer_id}",
                "type": "headless-harness",
                "llm": worker_llm,
                "created_at": snap.get("started_at"),
                "title": worker.title,
                "status": _normalize_status(snap["status"]),
                "cwd": worker.cwd,
                "owner": "self",
                "started_at": snap.get("started_at"),
                "actions": actions,
                "meta": {
                    "harness": worker.harness,
                    "session_id": worker.session_id,
                    "acp_session_id": worker.acp_session_id,
                    "returncode": snap.get("returncode"),
                    "uptime_s": snap.get("uptime_s"),
                    "last_text_preview": snap.get("last_text_preview", ""),
                    "last_error": snap.get("last_error"),
                    "mesh_registered": mesh_registered,
                },
            }
        )

    # 3. Live external omp / lifeos terminals on daemon.sock mesh (deduped against owned/gateway PIDs)
    omp_session_titles = read_omp_session_titles()
    for peer in mesh_peers:
        pid = peer.get("pid")
        if not isinstance(pid, int) or pid in claimed_pids:
            continue
        cwd = peer.get("cwd") or peer.get("project")
        peer_sid = str(peer.get("sessionId") or "").strip() or extract_session_id_from_file(
            peer.get("sessionFile")
        )
        db_title = omp_session_titles.get(peer_sid) if peer_sid else None
        raw_title = str(peer.get("title") or peer.get("name") or "").strip()
        title = db_title or raw_title or f"pid:{pid}"
        is_gui = "antigravity" in raw_title.lower()
        is_lifeos = (
            isinstance(cwd, str)
            and _is_relative_to(Path(cwd).expanduser().resolve(), policy.private_root)
        ) or ("lifeos" in raw_title.lower())
        legacy_type = (
            "antigravity-gui" if is_gui else ("lifeos-terminal" if is_lifeos else "omp-terminal")
        )
        harness = "antigravity" if is_gui else "omp"
        created_iso = _epoch_to_iso(peer.get("lastActivity"))

        actions = []
        if policy.can_message_peer(peer):
            actions.append("send")
        if policy.can_signal_external():
            actions.extend(["abort", "stop"])

        agents.append(
            {
                "id": f"pid:{pid}",
                "pid": pid,
                "source": f"{pid}/{harness}",
                "type": "interactive-gui" if is_gui else "interactive-terminal",
                "llm": "cloud" if is_gui else "local",
                "created_at": created_iso,
                "title": title,
                "status": _normalize_status(peer.get("status"), default="idle"),
                "cwd": cwd,
                "owner": "external",
                "started_at": created_iso,
                "actions": actions,
                "meta": {
                    "legacy_type": legacy_type,
                    "is_lifeos": is_lifeos,
                    "project": peer.get("project"),
                    "session_id": peer_sid,
                    "session_title": db_title or (raw_title if raw_title else None),
                    "session_file": peer.get("sessionFile"),
                    "subagents": peer.get("agents") or [],
                },
            }
        )

    # 4. Running Dagu workflow LLM calls
    for call in workflow_llm_calls:
        actions = ["stop"] if policy.can_manage_gateway_sessions() else []
        wf_llm = "cloud" if call["harness"] == "agy" else "local"
        agents.append(
            {
                "id": call["id"],
                "pid": None,
                "source": f"{str(call['run_id'])[:8]}/dagu",
                "type": "workflow",
                "llm": wf_llm,
                "created_at": call.get("started_at"),
                "title": f"{call['dag']}:{call['step']} ({call['harness']})",
                "status": "running",
                "cwd": None,
                "owner": "dagu",
                "started_at": call.get("started_at"),
                "actions": actions,
                "meta": {
                    "legacy_type": "workflow-llm",
                    "dag": call["dag"],
                    "run_id": call["run_id"],
                    "step": call["step"],
                    "harness": call["harness"],
                },
            }
        )

    # 5. Host processes: merge lifeos-pulse with /healthz; list antigravity-gui
    pulse_proc = next((p for p in host_processes if p.get("kind") == "pulse"), None)
    pulse_pid = pulse_proc["pid"] if pulse_proc is not None else None
    pulse_reachable = bool(pulse_health.get("reachable", False))
    if pulse_proc is not None or pulse_reachable:
        pulse_status = (
            _normalize_status(pulse_health.get("status"), default="active")
            if pulse_reachable
            else "degraded"
        )
        pulse_actions = ["stop"] if (pulse_pid is not None and policy.can_signal_external()) else []
        agents.append(
            {
                "id": "pulse",
                "pid": pulse_pid,
                "source": f"{pulse_pid}/pulse" if pulse_pid is not None else "service/pulse",
                "type": "headless-harness",
                "llm": None,
                "created_at": None,
                "title": "lifeos-pulse",
                "status": pulse_status,
                "cwd": pulse_proc.get("cwd") if pulse_proc else None,
                "owner": "service",
                "started_at": None,
                "actions": pulse_actions,
                "meta": {
                    "legacy_type": "pulse",
                    "reachable": pulse_reachable,
                    "uptime_s": pulse_health.get("uptime_s"),
                    "uptime": pulse_proc.get("uptime") if pulse_proc else None,
                    "rss_mib": pulse_proc.get("rss_mib") if pulse_proc else None,
                    "error": pulse_health.get("error"),
                },
            }
        )

    for proc in host_processes:
        if proc.get("kind") != "antigravity-gui":
            continue
        pid = int(proc["pid"])
        gui_actions = ["stop"] if policy.can_signal_external() else []
        agents.append(
            {
                "id": f"pid:{pid}",
                "pid": pid,
                "source": f"{pid}/antigravity",
                "type": "interactive-gui",
                "llm": "cloud",
                "created_at": None,
                "title": "antigravity-gui",
                "status": "active",
                "cwd": proc.get("cwd"),
                "owner": "external",
                "started_at": None,
                "actions": gui_actions,
                "meta": {
                    "legacy_type": "antigravity-gui",
                    "rss_mib": proc.get("rss_mib"),
                    "uptime": proc.get("uptime"),
                },
            }
        )

    return agents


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

    async def _gateway_request(
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        url = f"{gateway_url.rstrip('/')}{path}"
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if gateway_token:
            headers["Authorization"] = f"Bearer {gateway_token}"
        async with httpx.AsyncClient(timeout=timeout, transport=gateway_transport) as client:
            try:
                resp = await client.request(method, url, json=json_body, headers=headers)
            except httpx.HTTPError as exc:
                raise ToolError(f"Principal gateway unreachable at {url}: {exc}") from exc
        if resp.status_code >= 400:
            detail = resp.text.strip()[:400]
            raise ToolError(f"Principal gateway HTTP {resp.status_code}: {detail}")
        return resp.json() if resp.content else {"ok": True}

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
        (
            mesh_ok,
            workflow_llm_calls,
            gateway_res,
            host_processes,
            pulse_health,
        ) = await asyncio.gather(
            mesh.ensure_connected(),
            _query_running_dagu_llm_calls_async(
                dagu_url,
                username=dagu_username,
                password=dagu_password,
                transport=dagu_transport,
            ),
            _query_gateway_sessions_async(
                gateway_url,
                gateway_token=gateway_token,
                transport=gateway_transport,
            ),
            _scan_host_processes_async(),
            _query_pulse_health_async(pulse_url, transport=pulse_transport),
        )
        mesh_peers = [p for pid, p in sorted(mesh.peers.items()) if pid != mesh.my_pid]
        gw_reachable, gw_sessions, gw_auth_err = gateway_res
        agents = _build_unified_agents(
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
            return await _gateway_request(
                "POST",
                f"/v1/sessions/{sess_name}/send",
                json_body={
                    "message": message,
                    "mode": mode,
                    "wait_reply": wait_reply,
                    "timeout_s": int(bounded_timeout),
                },
                timeout=bounded_timeout + 15.0 if wait_reply else 30.0,
            )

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
            "Read incoming mesh replies (default) or buffered messages from a managed worker.\n"
            'Example: {"peer_id": "", "clear": true}'
        ),
    )
    async def read_inbox(peer_id: str = "", clear: bool = True) -> dict[str, Any]:
        if peer_id.strip():
            msgs = manager.read_worker_messages(peer_id.strip(), clear=clear)
            return {"source": peer_id.strip(), "messages": msgs}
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
        for proc in await _scan_host_processes_async():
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
            host_procs = await _scan_host_processes_async()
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


if __name__ == "__main__":
    main()
