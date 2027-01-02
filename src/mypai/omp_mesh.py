"""Shared typed async Unix-socket client for omp's daemon.sock global agents room (v3).

Consolidates the daemon.sock v1 handshake + global `agents`/`room` v3 LF-delimited
JSON protocol used by:
- ``mypai.mcp.peers`` (persistent bidirectional mesh client with roster, receipts & inbox)
- ``mypai.gateway.mesh_client`` (one-shot follow-up push to ``pid:<N>`` peers)
- ``mypai.gateway.overview`` and ``mypai.gateway.inbound`` (0-LLM roster probe)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mypai.defaults import default_omp_daemon_dir
from mypai.rpc.process import iso_utc

log = logging.getLogger(__name__)

DEFAULT_OMP_DAEMON_DIR = str(default_omp_daemon_dir())
DEFAULT_MESH_STREAM_LIMIT = 4 * 1024 * 1024  # 4 MiB per JSON line
AGENTS_ROOM_UNIT: dict[str, Any] = {
    "kind": "agents",
    "scope": {"kind": "global"},
    "key": "room",
}


class OmpMeshError(RuntimeError):
    """Base error raised by the shared omp daemon.sock client."""


class OmpMeshConnectionError(OmpMeshError):
    """Raised when connecting to or handshaking with omp daemon.sock fails."""


class OmpMeshTimeoutError(OmpMeshError):
    """Raised when an omp daemon.sock operation times out."""


@dataclass(frozen=True)
class DaemonSocketInfo:
    """Resolved daemon.sock endpoint and auth token."""

    daemon_dir: Path
    sock_path: Path
    token_path: Path
    token: str


def resolve_daemon_dir(daemon_dir: Path | str | None = None) -> Path:
    """Resolve the omp daemon runtime directory (explicit -> OMP_DAEMON_DIR -> default)."""
    if daemon_dir is not None:
        return Path(daemon_dir).expanduser().resolve()
    env_dir = os.environ.get("OMP_DAEMON_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return default_omp_daemon_dir().expanduser().resolve()


def discover_daemon_socket(daemon_dir: Path | str | None = None) -> DaemonSocketInfo | None:
    """Discover daemon.sock + non-empty token in ``daemon_dir``; return None if unavailable."""
    resolved_dir = resolve_daemon_dir(daemon_dir)
    sock_path = resolved_dir / "daemon.sock"
    token_path = resolved_dir / "token"
    if not sock_path.exists() or not token_path.is_file():
        return None
    try:
        token = token_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not token:
        return None
    return DaemonSocketInfo(
        daemon_dir=resolved_dir,
        sock_path=sock_path,
        token_path=token_path,
        token=token,
    )


async def write_json_line(writer: asyncio.StreamWriter, payload: dict[str, Any]) -> None:
    """Encode ``payload`` as LF-delimited UTF-8 JSON and flush."""
    writer.write((json.dumps(payload) + "\n").encode("utf-8"))
    await writer.drain()


async def read_json_line(
    reader: asyncio.StreamReader,
    *,
    timeout_s: float,
) -> tuple[bool, dict[str, Any] | None]:
    """Read one LF-delimited JSON object frame.

    Returns ``(eof, parsed_dict_or_none)``. Malformed JSON or non-dict frames return
    ``(False, None)`` so callers can skip noise without aborting the stream.
    """
    raw = await asyncio.wait_for(reader.readline(), timeout=timeout_s)
    if not raw:
        return True, None
    line = raw.decode("utf-8", errors="replace").strip()
    if not line:
        return False, None
    try:
        parsed = json.loads(line)
    except json.JSONDecodeError:
        return False, None
    return False, parsed if isinstance(parsed, dict) else None


async def close_stream_writer(writer: asyncio.StreamWriter | None) -> None:
    """Close an asyncio StreamWriter cleanly, suppressing transport shutdown errors."""
    if writer is None:
        return
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:
        pass


async def open_mesh_session(
    daemon_dir: Path | str | None = None,
    *,
    build_label: str = "mypai",
    project: str | None = None,
    my_pid: int | None = None,
    open_if_missing: bool = False,
    connect_timeout_s: float = 3.0,
    io_timeout_s: float | None = None,
    stream_limit: int = DEFAULT_MESH_STREAM_LIMIT,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, dict[str, Any]]:
    """Open, authenticate, and attach to omp daemon.sock's global ``agents/room`` unit.

    Raises ``OmpMeshConnectionError`` or ``OmpMeshTimeoutError`` on failure and always
    closes the underlying socket before raising.
    """
    resolved_dir = resolve_daemon_dir(daemon_dir)
    info = discover_daemon_socket(resolved_dir)
    if info is None:
        raise OmpMeshConnectionError(f"omp daemon socket/token not found in {resolved_dir}")

    step_timeout = io_timeout_s if io_timeout_s is not None else connect_timeout_s
    effective_pid = my_pid if my_pid is not None else os.getpid()
    effective_project = project if project is not None else os.getcwd()

    writer: asyncio.StreamWriter | None = None
    try:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(info.sock_path), limit=stream_limit),
                timeout=connect_timeout_s,
            )
        except TimeoutError as exc:
            raise OmpMeshTimeoutError(
                f"Timed out connecting to omp daemon socket {info.sock_path}"
            ) from exc
        except OSError as exc:
            raise OmpMeshConnectionError(
                f"Failed to connect to omp daemon socket {info.sock_path}: {exc}"
            ) from exc

        hello = {
            "v": 1,
            "token": info.token,
            "client": {
                "pid": effective_pid,
                "build": build_label,
                "exe": [],
                "project": effective_project,
            },
        }
        await write_json_line(writer, hello)

        try:
            eof, welcome = await read_json_line(reader, timeout_s=step_timeout)
        except TimeoutError as exc:
            raise OmpMeshTimeoutError("Timed out waiting for omp daemon welcome") from exc
        if eof or welcome is None:
            raise OmpMeshConnectionError("omp daemon closed connection before welcome")
        if "error" in welcome:
            raise OmpMeshConnectionError(str(welcome["error"]))

        attach_req: dict[str, Any] = {
            "id": "1",
            "op": "attach",
            "unit": dict(AGENTS_ROOM_UNIT),
        }
        await write_json_line(writer, attach_req)
        try:
            eof, ack = await read_json_line(reader, timeout_s=step_timeout)
        except TimeoutError as exc:
            raise OmpMeshTimeoutError("Timed out waiting for omp daemon attach ack") from exc
        if eof or ack is None:
            raise OmpMeshConnectionError("omp daemon closed connection before attach ack")

        if not ack.get("ok"):
            if not open_if_missing:
                raise OmpMeshConnectionError(f"daemon attach failed: {ack}")
            open_req = {
                "id": "2",
                "op": "open",
                "kind": "agents",
                "scope": {"kind": "global"},
                "key": "room",
                "label": "agent mesh",
            }
            await write_json_line(writer, open_req)
            try:
                eof, open_ack = await read_json_line(reader, timeout_s=step_timeout)
            except TimeoutError as exc:
                raise OmpMeshTimeoutError("Timed out waiting for omp daemon open ack") from exc
            if eof or open_ack is None or not open_ack.get("ok"):
                raise OmpMeshConnectionError(f"daemon open failed: {open_ack}")

            attach_req["id"] = "3"
            await write_json_line(writer, attach_req)
            try:
                eof, ack = await read_json_line(reader, timeout_s=step_timeout)
            except TimeoutError as exc:
                raise OmpMeshTimeoutError(
                    "Timed out waiting for omp daemon attach ack after open"
                ) from exc
            if eof or ack is None or not ack.get("ok"):
                raise OmpMeshConnectionError(f"daemon attach failed: {ack}")

        return reader, writer, welcome
    except BaseException:
        await close_stream_writer(writer)
        raise


async def probe_mesh_peers(
    daemon_dir: Path | str | None = None,
    *,
    build_label: str = "mypai-probe",
    project: str | None = None,
    my_pid: int | None = None,
    connect_timeout_s: float = 0.5,
    roster_timeout_s: float = 0.15,
    exclude_self: bool = True,
) -> list[dict[str, Any]]:
    """0-LLM short-lived Unix-socket probe of omp daemon.sock's active agents roster."""
    effective_pid = my_pid if my_pid is not None else os.getpid()
    writer: asyncio.StreamWriter | None = None
    try:
        reader, writer, _welcome = await open_mesh_session(
            daemon_dir,
            build_label=build_label,
            project=project,
            my_pid=effective_pid,
            open_if_missing=False,
            connect_timeout_s=connect_timeout_s,
            io_timeout_s=connect_timeout_s,
        )
        deadline = time.monotonic() + max(0.01, float(roster_timeout_s))
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return []
            try:
                eof, msg = await read_json_line(reader, timeout_s=rem)
            except TimeoutError:
                return []
            if eof:
                return []
            if msg is not None and msg.get("t") == "roster":
                peers = msg.get("peers")
                if isinstance(peers, list):
                    return [
                        p
                        for p in peers
                        if isinstance(p, dict)
                        and (not exclude_self or p.get("pid") != effective_pid)
                    ]
                return []
    except Exception:
        return []
    finally:
        await close_stream_writer(writer)


async def push_mesh_message(
    daemon_dir: Path | str | None,
    *,
    to_pid: int,
    body: str,
    to_agent: str = "Main",
    sender_name: str = "mypai-gateway",
    build_label: str = "mypai-gateway",
    my_pid: int | None = None,
    timeout_s: float = 5.0,
) -> dict[str, Any] | None:
    """Short-lived one-way push to ``pid:<to_pid>`` over omp daemon.sock, awaiting its receipt."""
    if to_pid <= 0 or not body.strip():
        return None
    if discover_daemon_socket(daemon_dir) is None:
        return None

    deadline = time.monotonic() + max(0.5, float(timeout_s))

    def _rem(cap: float = 2.0) -> float:
        return max(0.05, min(cap, deadline - time.monotonic()))

    writer: asyncio.StreamWriter | None = None
    try:
        reader, writer, _welcome = await open_mesh_session(
            daemon_dir,
            build_label=build_label,
            project=sender_name,
            my_pid=my_pid,
            open_if_missing=False,
            connect_timeout_s=_rem(2.0),
            io_timeout_s=_rem(2.0),
        )

        req_id = str(uuid.uuid4())
        payload = {
            "t": "send",
            "id": req_id,
            "toPid": int(to_pid),
            "to": to_agent,
            "from": sender_name,
            "body": body,
        }
        await write_json_line(writer, payload)

        while time.monotonic() < deadline:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            eof, msg = await read_json_line(reader, timeout_s=max(0.01, min(timeout_s, rem)))
            if eof:
                return None
            if msg is not None and msg.get("t") == "receipt" and str(msg.get("id", "")) == req_id:
                receipt = msg.get("receipt")
                return receipt if isinstance(receipt, dict) else {"outcome": "delivered"}
        return None
    except Exception:
        log.debug(
            "Could not push follow-up to pid:%s via omp daemon.sock",
            to_pid,
            exc_info=True,
        )
        return None
    finally:
        await close_stream_writer(writer)


def _parse_ppid_from_proc_stat(stat_text: str) -> int | None:
    """Extract PPid (field 4) from Linux ``/proc/<pid>/stat`` text.

    Splits after the last ``)`` so process names containing spaces or
    parentheses (for example ``(Web Content)`` or ``(omp (1))``) parse safely.
    """
    rparen = stat_text.rfind(")")
    if rparen < 0:
        return None
    fields = stat_text[rparen + 1 :].split()
    if len(fields) < 2:
        return None
    try:
        ppid = int(fields[1])
    except ValueError:
        return None
    return ppid if ppid > 0 else None


def _parse_owner_pid_from_proc_environ(raw_environ: bytes) -> int | None:
    """Extract owning terminal PID from NUL-delimited Linux ``/proc/<pid>/environ`` bytes.

    ``oh-my-pi`` shared stdio MCP servers (such as ``omp-peers``) are spawned under
    ``omp __omp_worker_daemon`` rather than directly beneath the interactive ``omp``
    terminal, so their ``PPid`` chain points to the worker daemon. ``omp`` exports
    ``PI_TERMINAL_OWNER_PID=<pid>`` (and MyPAI exports ``MYPAI_CALLER_SOURCE=<pid>/omp``)
    into the MCP subprocess environment to identify the owning terminal explicitly.
    """
    fallback_pid: int | None = None
    for entry in raw_environ.split(b"\x00"):
        if entry.startswith(b"PI_TERMINAL_OWNER_PID="):
            raw_val = entry.split(b"=", 1)[1].decode("utf-8", errors="ignore").strip()
            try:
                pid = int(raw_val)
            except ValueError:
                continue
            if pid > 0:
                return pid
        elif entry.startswith(b"MYPAI_CALLER_SOURCE=") and fallback_pid is None:
            raw_val = entry.split(b"=", 1)[1].decode("utf-8", errors="ignore").strip()
            prefix, _, suffix = raw_val.partition("/")
            if suffix == "omp" and prefix.isdigit():
                pid = int(prefix)
                if pid > 0:
                    fallback_pid = pid
    return fallback_pid


def _ancestor_pids(
    pid: int,
    max_depth: int = 8,
    *,
    proc_root: Path = Path("/proc"),
) -> set[int]:
    """Walk up to *max_depth* PPid ancestors of *pid* via ``/proc/<pid>/stat`` and owner env."""
    if pid <= 0 or max_depth <= 0:
        return set()
    ancestors: set[int] = set()
    try:
        raw_env = (proc_root / str(pid) / "environ").read_bytes()
    except OSError:
        raw_env = b""
    owner_pid = _parse_owner_pid_from_proc_environ(raw_env)
    if owner_pid is not None and owner_pid != pid:
        ancestors.add(owner_pid)
    current = pid
    for _ in range(max_depth):
        try:
            raw = (proc_root / str(current) / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            break
        ppid = _parse_ppid_from_proc_stat(raw)
        if ppid is None or ppid == current or ppid == pid or ppid in ancestors:
            break
        ancestors.add(ppid)
        current = ppid
    return ancestors


def _peer_owner_pid(peer: dict[str, Any] | None) -> int | None:
    """Return a positive integer ``ownerPid`` advertised by a roster entry, if any."""
    if not isinstance(peer, dict):
        return None
    raw = peer.get("ownerPid")
    if raw is None:
        state = peer.get("state")
        if isinstance(state, dict):
            raw = state.get("ownerPid")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int) and raw > 0:
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        val = int(raw.strip())
        return val if val > 0 else None
    return None


def _peer_session_file(peer: dict[str, Any] | None) -> str | None:
    """Return the normalized non-empty ``sessionFile`` advertised by a roster entry, if any."""
    if not isinstance(peer, dict):
        return None
    raw = peer.get("sessionFile")
    if not isinstance(raw, str) or not raw.strip():
        state = peer.get("state")
        if isinstance(state, dict):
            raw = state.get("sessionFile")
    if isinstance(raw, str):
        cleaned = raw.strip()
        return cleaned or None
    return None


class OmpMeshClient:
    """Persistent async Unix-socket client for omp's daemon.sock global ``agents`` room (v3)."""

    def __init__(
        self,
        *,
        daemon_dir: Path | str | None = None,
        title: str = "mypai-gateway",
        build_label: str = "mypai-gateway",
        project: str | None = None,
        my_pid: int | None = None,
        connect_timeout_s: float = 3.0,
        advertise_state: bool = True,
        ancestor_pids_fn: Callable[[int], set[int]] | None = None,
    ) -> None:
        self.daemon_dir = resolve_daemon_dir(daemon_dir)
        self.title = title
        self.build_label = build_label
        self.project = project or str(Path.cwd())
        self.my_pid = my_pid if my_pid is not None else os.getpid()
        self._connect_timeout_s = connect_timeout_s
        self._advertise_state = advertise_state
        self._ancestor_pids_fn = ancestor_pids_fn

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._connect_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()

        self.connected: bool = False
        self.daemon_info: dict[str, Any] | None = None
        self.last_error: str | None = None
        self.peers: dict[int, dict[str, Any]] = {}
        self.inbox: list[dict[str, Any]] = []

        self._receipt_waiters: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._reply_waiters: dict[int, list[asyncio.Future[tuple[dict[str, Any], str]]]] = {}

    async def _reset_stale_transport(
        self, *, expected_writer: asyncio.StreamWriter | None = None
    ) -> None:
        """Close and clear stale dead socket state so subsequent calls reconnect cleanly."""
        if expected_writer is not None and self._writer is not expected_writer:
            return
        writer = self._writer
        self._writer = None
        self._reader = None
        self.connected = False
        if writer is not None:
            await close_stream_writer(writer)

    async def _send_frame(self, payload: dict[str, Any]) -> None:
        async with self._write_lock:
            writer = self._writer
            if writer is None or writer.is_closing():
                self.connected = False
                raise OmpMeshConnectionError("omp daemon mesh is not connected")
            try:
                await write_json_line(writer, payload)
            except (OSError, ConnectionError, RuntimeError) as exc:
                self.last_error = str(exc)
                await self._reset_stale_transport(expected_writer=writer)
                raise OmpMeshConnectionError(f"omp daemon mesh write failed: {exc}") from exc

    async def ensure_connected(self) -> bool:
        if (
            self.connected
            and self._writer is not None
            and not self._writer.is_closing()
            and self._reader_task is not None
            and not self._reader_task.done()
        ):
            return True
        async with self._connect_lock:
            if (
                self.connected
                and self._writer is not None
                and not self._writer.is_closing()
                and self._reader_task is not None
                and not self._reader_task.done()
            ):
                return True
            return await self._connect()

    async def _connect(self) -> bool:
        # Cleanly tear down any previous dead reader task / stale writer before opening a new socket
        old_task = self._reader_task
        self._reader_task = None
        if old_task is not None and not old_task.done() and old_task is not asyncio.current_task():
            old_task.cancel()
            try:
                await old_task
            except asyncio.CancelledError:
                pass
        await self._reset_stale_transport()

        writer: asyncio.StreamWriter | None = None
        try:
            reader, writer, welcome = await open_mesh_session(
                self.daemon_dir,
                build_label=self.build_label,
                project=self.project,
                my_pid=self.my_pid,
                open_if_missing=True,
                connect_timeout_s=self._connect_timeout_s,
                io_timeout_s=self._connect_timeout_s,
            )
            self.daemon_info = welcome.get("daemon")
            self._reader = reader
            self._writer = writer
            self.connected = True
            self.last_error = None

            if self._advertise_state:
                # Advertise ourselves so live omp/lifeos terminals see us in agent://peers
                state_payload: dict[str, Any] = {
                    "project": self.project,
                    "cwd": self.project,
                    "sessionFile": None,
                    "status": "idle",
                    "lastActivity": int(time.time() * 1000),
                    "agents": [],
                    "title": self.title,
                }
                raw_owner = (os.environ.get("PI_TERMINAL_OWNER_PID") or "").strip()
                if raw_owner.isdigit() and int(raw_owner) > 0:
                    state_payload["ownerPid"] = int(raw_owner)
                state_msg = {
                    "t": "state",
                    "state": state_payload,
                }
                await self._send_frame(state_msg)

            self._reader_task = asyncio.create_task(self._reader_loop())
            await asyncio.sleep(0.05)
            return True
        except BaseException as exc:
            if writer is not None:
                await self._reset_stale_transport(expected_writer=writer)
                if self._writer is not writer:
                    await close_stream_writer(writer)
            if isinstance(exc, Exception):
                self.last_error = str(exc)
                self.connected = False
                return False
            raise

    async def _reader_loop(self) -> None:
        reader = self._reader
        writer = self._writer
        assert reader is not None
        try:
            while True:
                raw = await reader.readline()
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
            await self._reset_stale_transport(expected_writer=writer)
            if self._reader_task is asyncio.current_task():
                self._reader_task = None
            disc_err = OmpMeshConnectionError("omp daemon mesh disconnected")
            for fut in self._receipt_waiters.values():
                if not fut.done():
                    fut.set_exception(disc_err)
            self._receipt_waiters.clear()
            for waiters in self._reply_waiters.values():
                for fut in waiters:
                    if not fut.done():
                        fut.set_exception(disc_err)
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
                receipt = msg.get("receipt", {})
                fut.set_result(receipt if isinstance(receipt, dict) else {})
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
                try:
                    await self._send_frame(ack)
                except OmpMeshError:
                    pass
            matched = self._match_reply_waiter(from_pid)
            if matched is not None:
                waiter_fut, matched_via = matched
                if not waiter_fut.done():
                    waiter_fut.set_result((entry, matched_via))

    def _remove_reply_waiter(
        self,
        to_pid: int,
        fut: asyncio.Future[tuple[dict[str, Any], str]],
    ) -> None:
        waiters = self._reply_waiters.get(to_pid)
        if not waiters:
            return
        try:
            waiters.remove(fut)
        except ValueError:
            pass
        if not waiters:
            self._reply_waiters.pop(to_pid, None)

    def _has_pending_waiter(self, waiter_pid: int) -> bool:
        waiters = self._reply_waiters.get(waiter_pid)
        if not waiters:
            self._reply_waiters.pop(waiter_pid, None)
            return False
        while waiters and waiters[0].done():
            waiters.pop(0)
        if not waiters:
            self._reply_waiters.pop(waiter_pid, None)
            return False
        return True

    def _pop_pending_waiter(
        self,
        waiter_pid: int,
    ) -> asyncio.Future[tuple[dict[str, Any], str]] | None:
        waiters = self._reply_waiters.get(waiter_pid)
        if not waiters:
            self._reply_waiters.pop(waiter_pid, None)
            return None
        while waiters:
            fut = waiters.pop(0)
            if not fut.done():
                if not waiters:
                    self._reply_waiters.pop(waiter_pid, None)
                return fut
        self._reply_waiters.pop(waiter_pid, None)
        return None

    def _match_reply_waiter(
        self,
        from_pid: int,
    ) -> tuple[asyncio.Future[tuple[dict[str, Any], str]], str] | None:
        """Correlate an incoming ``deliver`` from *from_pid* to one waiting future (FIFO).

        Strict precedence:
        1. Exact PID match (``exact_pid``)
        2. Process-tree ancestry match via ``/proc/<pid>/stat`` (``ancestor_pid``)
        3. Matching non-empty ``sessionFile`` on both roster peers (``session_file``)

        Never correlates by ``cwd`` or ``project``.
        """
        if from_pid <= 0 or not self._reply_waiters:
            return None

        # 1. Exact PID match
        if from_pid in self._reply_waiters:
            fut = self._pop_pending_waiter(from_pid)
            if fut is not None:
                return fut, "exact_pid"

        # 2. Process-tree ancestry / terminal-owner match (direct child or omp __omp_worker_daemon MCP)
        ancestors = set(
            self._ancestor_pids_fn(from_pid)
            if self._ancestor_pids_fn is not None
            else _ancestor_pids(from_pid)
        )
        owner_pid = _peer_owner_pid(self.peers.get(from_pid))
        if owner_pid is not None and owner_pid != from_pid:
            ancestors.add(owner_pid)
        if ancestors:
            for waiter_pid in list(self._reply_waiters):
                if waiter_pid in ancestors and self._has_pending_waiter(waiter_pid):
                    fut = self._pop_pending_waiter(waiter_pid)
                    if fut is not None:
                        return fut, "ancestor_pid"

        # 3. Matching non-empty sessionFile on both peers
        sender_session = _peer_session_file(self.peers.get(from_pid))
        if sender_session:
            for waiter_pid in list(self._reply_waiters):
                if not self._has_pending_waiter(waiter_pid):
                    continue
                waiter_session = _peer_session_file(self.peers.get(waiter_pid))
                if waiter_session and waiter_session == sender_session:
                    fut = self._pop_pending_waiter(waiter_pid)
                    if fut is not None:
                        return fut, "session_file"

        return None

    async def list_peers(self, *, exclude_self: bool = True) -> list[dict[str, Any]]:
        """Return currently known roster peers (connecting first if needed)."""
        await self.ensure_connected()
        return [
            p for pid, p in sorted(self.peers.items()) if not exclude_self or pid != self.my_pid
        ]

    def _match_inbox_entry_for_target(
        self,
        to_pid: int,
        entry: dict[str, Any],
    ) -> str | None:
        """Check if a buffered inbox entry correlates to *to_pid* (exact > ancestor > sessionFile)."""
        from_pid = int(entry.get("from_pid") or 0)
        if from_pid <= 0:
            return None
        if from_pid == to_pid:
            return "exact_pid"
        ancestors = set(
            self._ancestor_pids_fn(from_pid)
            if self._ancestor_pids_fn is not None
            else _ancestor_pids(from_pid)
        )
        owner_pid = _peer_owner_pid(self.peers.get(from_pid))
        if owner_pid is not None and owner_pid != from_pid:
            ancestors.add(owner_pid)
        if to_pid in ancestors:
            return "ancestor_pid"
        sender_session = _peer_session_file(self.peers.get(from_pid))
        waiter_session = _peer_session_file(self.peers.get(to_pid))
        if sender_session and waiter_session and sender_session == waiter_session:
            return "session_file"
        return None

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
            raise OmpMeshConnectionError(f"Cannot connect to omp daemon mesh: {self.last_error}")

        req_id = str(uuid.uuid4())
        # omp's mesh-link.ts addresses the target instance's main agent as "Main".
        to_agent = subagent or "Main"
        display_target = f"pid:{to_pid}/{to_agent}" if subagent else f"pid:{to_pid}"
        loop = asyncio.get_running_loop()

        receipt_fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._receipt_waiters[req_id] = receipt_fut

        reply_fut: asyncio.Future[tuple[dict[str, Any], str]] | None = None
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
        try:
            await self._send_frame(payload)
        except OmpMeshConnectionError:
            # Stale dead connection detected on write -> reconnect once and retry cleanly
            self._receipt_waiters.pop(req_id, None)
            if reply_fut is not None:
                self._remove_reply_waiter(to_pid, reply_fut)
            if not await self.ensure_connected():
                raise OmpMeshConnectionError(
                    f"Cannot reconnect to omp daemon mesh: {self.last_error}"
                )
            receipt_fut = loop.create_future()
            self._receipt_waiters[req_id] = receipt_fut
            if wait_reply:
                reply_fut = loop.create_future()
                self._reply_waiters.setdefault(to_pid, []).append(reply_fut)
            try:
                await self._send_frame(payload)
            except BaseException:
                self._receipt_waiters.pop(req_id, None)
                if reply_fut is not None:
                    self._remove_reply_waiter(to_pid, reply_fut)
                raise
        except BaseException:
            self._receipt_waiters.pop(req_id, None)
            if reply_fut is not None:
                self._remove_reply_waiter(to_pid, reply_fut)
            raise

        try:
            receipt = await asyncio.wait_for(receipt_fut, timeout=min(30.0, timeout_s))
        except TimeoutError as exc:
            self._receipt_waiters.pop(req_id, None)
            if reply_fut is not None:
                self._remove_reply_waiter(to_pid, reply_fut)
            raise OmpMeshTimeoutError(
                f"Timed out waiting for mesh delivery receipt from pid {to_pid}"
            ) from exc

        result: dict[str, Any] = {
            "target": display_target,
            "status": str(receipt.get("outcome") or "delivered").lower(),
            "receipt": receipt,
        }
        if receipt.get("outcome") == "failed":
            if reply_fut is not None:
                self._remove_reply_waiter(to_pid, reply_fut)
            return result

        if reply_fut is not None:
            reply_deadline = time.monotonic() + max(0.05, float(timeout_s))
            reconnected = False
            backoff_s = 0.05
            while True:
                rem = reply_deadline - time.monotonic()
                if rem <= 0:
                    self._remove_reply_waiter(to_pid, reply_fut)
                    result["reply"] = None
                    result["reply_timed_out"] = True
                    break
                try:
                    reply, matched_via = await asyncio.wait_for(reply_fut, timeout=rem)
                    result["reply"] = reply
                    result["text"] = reply.get("body", "")
                    result["matched_via"] = matched_via
                    if reconnected:
                        result["mesh_reconnected"] = True
                    break
                except TimeoutError:
                    self._remove_reply_waiter(to_pid, reply_fut)
                    result["reply"] = None
                    result["reply_timed_out"] = True
                    break
                except OmpMeshConnectionError:
                    # Message was already delivered (receipt confirmed); reconnect & preserve waiter
                    self._remove_reply_waiter(to_pid, reply_fut)
                    matched_entry: tuple[dict[str, Any], str] | None = None
                    while True:
                        rem_conn = reply_deadline - time.monotonic()
                        if rem_conn <= 0:
                            break
                        inbox_watermark = len(self.inbox)
                        if await self.ensure_connected():
                            reconnected = True
                            backoff_s = 0.05
                            for buffered in self.inbox[inbox_watermark:]:
                                via = self._match_inbox_entry_for_target(to_pid, buffered)
                                if via is not None:
                                    matched_entry = (buffered, via)
                                    break
                            break
                        sleep_for = min(backoff_s, max(0.01, reply_deadline - time.monotonic()))
                        if sleep_for <= 0:
                            break
                        await asyncio.sleep(sleep_for)
                        backoff_s = min(0.5, backoff_s * 2.0)

                    if matched_entry is not None:
                        reply, matched_via = matched_entry
                        result["reply"] = reply
                        result["text"] = reply.get("body", "")
                        result["matched_via"] = matched_via
                        result["mesh_reconnected"] = True
                        break
                    if not self.connected or reply_deadline - time.monotonic() <= 0:
                        result["reply"] = None
                        result["reply_timed_out"] = True
                        result["mesh_disconnected"] = not self.connected
                        break
                    reply_fut = loop.create_future()
                    self._reply_waiters.setdefault(to_pid, []).append(reply_fut)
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
            await close_stream_writer(self._writer)
            self._writer = None
        self._reader = None
        self.connected = False
