"""Gateway-owned persistent omp daemon.sock mesh hub and lightweight follow-up pusher.

Consolidates the single persistent ``OmpMeshClient`` connection inside ``mypai-gateway``
so both ``#/sessions`` overview and ``/v1/peers/*`` share one authoritative SSOT for:
- Live peer discovery (``list_peers`` combining mesh peers + Gateway named sessions + role-computed ``actions[]``)
- Peer messaging & steering (``send_peer`` to ``pid:<N>`` and ``session:<name>``)
- Per-caller buffered mesh inbox & session turn inspection (``read_inbox``)
- Role-gated peer lifecycle control (``start_peer``, ``abort_peer``, ``stop_peer``)
- Monotonic 4-tier role policy resolution (``policy_for_role``)
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import signal
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal

import httpx

from mypai.defaults import DEFAULT_PULSE_BASE_URL, default_omp_daemon_dir
from mypai.gateway.sessions import SessionDisabledError, sanitize_peer_sender
from mypai.mcp.peers import discovery as peer_discovery
from mypai.mcp.peers.policy import (
    PEER_ADDR_RE,
    SESSION_ADDR_RE,
    VALID_ROLES,
    PeersPolicy,
    Role,
)
from mypai.omp_mesh import (
    OmpMeshClient,
    OmpMeshError,
    OmpMeshTimeoutError,
    push_mesh_message,
)

log = logging.getLogger(__name__)

_CALLER_PID_RE = re.compile(r"^(?:pid:)?(\d+)(?:/|$)")
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_DEFAULT_INBOX_CAPACITY = 500


class PeerError(RuntimeError):
    """Base structured error raised by GatewayMeshHub peer operations."""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


class PeerValidationError(PeerError):
    """Raised on malformed peer addresses, empty messages, or invalid parameters."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=400)


class PeerPermissionError(PeerError):
    """Raised when the caller's role does not permit the requested peer operation."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=403)


class PeerNotFoundError(PeerError):
    """Raised when a target session, turn, or host service does not exist."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=404)


class PeerConflictError(PeerError):
    """Raised when a target session is disabled or in a conflicting state."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=409)


class PeerUnavailableError(PeerError):
    """Raised when a required backend (session manager or omp daemon mesh) is unavailable."""

    def __init__(self, message: str, *, status_code: int = 503) -> None:
        super().__init__(message, status_code=status_code)


def _validate_segment(value: str, label: str) -> str:
    cleaned = value.strip()
    if not cleaned or not _SAFE_SEGMENT_RE.match(cleaned) or cleaned in (".", ".."):
        raise PeerValidationError(f"Invalid {label}: {value!r}")
    return cleaned


def normalize_peer_role(role: str | None) -> Role:
    """Normalize a caller role string strictly into VALID_ROLES (fail-closed to 'limited')."""
    if isinstance(role, str):
        cleaned = role.strip().lower()
        if cleaned in VALID_ROLES:
            return cleaned  # type: ignore[return-value]
    return "limited"


def policy_for_role(role: str | None, *, home_dir: Path | None = None) -> PeersPolicy:
    """Build a fail-closed ``PeersPolicy`` strictly from a Gateway-verified caller role."""
    resolved_role = normalize_peer_role(role)
    return PeersPolicy.load(role=resolved_role, home_dir=home_dir, environ={})


def parse_caller_pid(source: Any, metadata: dict[str, Any] | None = None) -> int | None:
    """Extract an originating omp peer PID from metadata.caller_pid or source ('<pid>/omp')."""
    if isinstance(metadata, dict):
        raw_pid = metadata.get("caller_pid")
        if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0:
            return raw_pid
        if isinstance(raw_pid, str) and raw_pid.strip().isdigit():
            val = int(raw_pid.strip())
            if val > 0:
                return val
    if isinstance(source, str):
        m = _CALLER_PID_RE.match(source.strip())
        if m:
            val = int(m.group(1))
            if val > 0:
                return val
    return None


class GatewayMeshHub:
    """Gateway-owned persistent ``daemon.sock`` hub for ``#/sessions`` and ``/v1/peers/*``."""

    def __init__(
        self,
        daemon_dir: Path | str | None = None,
        *,
        title: str = "mypai-gateway",
        build_label: str = "mypai-gateway",
        project: str | None = None,
        my_pid: int | None = None,
        connect_timeout_s: float = 3.0,
        keepalive_interval_s: float = 15.0,
        inbox_capacity: int = _DEFAULT_INBOX_CAPACITY,
        home_dir: Path | None = None,
        pulse_url: str = DEFAULT_PULSE_BASE_URL,
        pulse_transport: httpx.AsyncBaseTransport | None = None,
        mesh_client: OmpMeshClient | None = None,
        host_process_scanner: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None,
        pulse_health_fn: Callable[[], Awaitable[dict[str, Any]]] | None = None,
        signal_fn: Callable[[int, int], None] | None = None,
        ancestor_pids_fn: Callable[[int], set[int]] | None = None,
        proc_env_fn: Callable[[int], dict[str, str]] | None = None,
    ) -> None:
        self._daemon_dir = (
            Path(daemon_dir).expanduser() if daemon_dir is not None else default_omp_daemon_dir()
        )
        self._keepalive_interval_s = max(1.0, float(keepalive_interval_s))
        self._home_dir = home_dir
        self._pulse_url = pulse_url
        self._pulse_transport = pulse_transport
        self._host_process_scanner = host_process_scanner
        self._pulse_health_fn = pulse_health_fn
        self._signal_fn: Callable[[int, int], None] = signal_fn or os.kill
        self._ancestor_pids_fn = ancestor_pids_fn
        self._proc_env_fn = proc_env_fn

        self._client = mesh_client or OmpMeshClient(
            daemon_dir=self._daemon_dir,
            title=title,
            build_label=build_label,
            project=project,
            my_pid=my_pid,
            connect_timeout_s=connect_timeout_s,
            advertise_state=True,
            ancestor_pids_fn=ancestor_pids_fn,
        )
        self._reconnect_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._disconnect_event = asyncio.Event()

        # Monotonic shared inbox ring + independent per-caller read cursors and targeted queues
        self._inbox_capacity = max(16, int(inbox_capacity))
        self._inbox_seq: int = 0
        self._shared_inbox: deque[tuple[int, dict[str, Any]]] = deque(maxlen=self._inbox_capacity)
        self._caller_cursors: dict[str, int] = {}
        self._caller_private_inbox: dict[str, deque[dict[str, Any]]] = {}
        self._attach_client_callbacks()

    def _attach_client_callbacks(self) -> None:
        """Push delivered frames directly from ``OmpMeshClient._reader_loop`` and signal on EOF."""
        orig_handle_down = getattr(self._client, "_handle_mesh_down", None)
        if callable(orig_handle_down) and not getattr(
            orig_handle_down, "_mypai_hub_wrapped", False
        ):

            async def _push_handle_down(msg: dict[str, Any]) -> None:
                await orig_handle_down(msg)
                if isinstance(msg, dict) and msg.get("t") == "deliver":
                    self._sync_client_inbox()

            setattr(_push_handle_down, "_mypai_hub_wrapped", True)
            setattr(self._client, "_handle_mesh_down", _push_handle_down)

        orig_reader = getattr(self._client, "_reader_loop", None)
        if callable(orig_reader) and not getattr(orig_reader, "_mypai_hub_wrapped", False):

            async def _eof_reader_loop() -> None:
                try:
                    await orig_reader()
                finally:
                    self._disconnect_event.set()

            setattr(_eof_reader_loop, "_mypai_hub_wrapped", True)
            setattr(self._client, "_reader_loop", _eof_reader_loop)

    @property
    def client(self) -> OmpMeshClient:
        return self._client

    @property
    def daemon_dir(self) -> Path:
        return self._client.daemon_dir

    @property
    def connected(self) -> bool:
        return self._client.connected

    @property
    def last_error(self) -> str | None:
        return self._client.last_error

    @property
    def my_pid(self) -> int:
        return self._client.my_pid

    @property
    def title(self) -> str:
        return self._client.title

    @property
    def peers(self) -> dict[int, dict[str, Any]]:
        return self._client.peers

    def policy_for_role(self, role: str | None) -> PeersPolicy:
        """Return the ``PeersPolicy`` corresponding strictly to a Gateway-verified caller role."""
        return policy_for_role(role, home_dir=self._home_dir)

    async def ensure_connected(self) -> bool:
        return await self._client.ensure_connected()

    async def start(self) -> bool:
        """Connect eagerly to ``daemon.sock`` and start event-driven EOF/watchfiles reconnect."""
        self._stop_event.clear()
        self._disconnect_event.clear()
        ok = False
        try:
            ok = await self._client.ensure_connected()
        except Exception:
            log.debug(
                "Initial omp daemon.sock connect failed; watcher will reconnect", exc_info=True
            )
        if self._reconnect_task is None or self._reconnect_task.done():
            self._reconnect_task = asyncio.create_task(
                self._reconnect_loop(),
                name="mypai-gateway-mesh-watcher",
            )
        return ok

    def _resolve_watch_target(self) -> Path | None:
        """Return daemon_dir if it exists, else its nearest existing parent for watchfiles."""
        candidate = self.daemon_dir
        if candidate.is_dir():
            return candidate
        for parent in candidate.parents:
            if parent.is_dir():
                return parent
        return None

    async def _wait_for_socket_event(self, *, backoff_s: float) -> None:
        """Wait for daemon.sock/token filesystem creation or modification via watchfiles."""
        try:
            from watchfiles import awatch
        except ImportError:
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=backoff_s)
            except TimeoutError:
                pass
            return

        watch_dir = self._resolve_watch_target()
        if watch_dir is None:
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=backoff_s)
            except TimeoutError:
                pass
            return

        target_names = {"daemon.sock", "token", self.daemon_dir.name}
        try:
            async for changes in awatch(
                watch_dir,
                stop_event=self._stop_event,
                recursive=False,
            ):
                if self._stop_event.is_set():
                    return
                for _change, raw_path in changes:
                    if Path(raw_path).name in target_names:
                        return
        except asyncio.CancelledError:
            raise
        except Exception:
            log.debug(
                "daemon.sock watchfiles wait failed; backing off %.1fs", backoff_s, exc_info=True
            )
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=backoff_s)
            except TimeoutError:
                pass

    async def _reconnect_loop(self) -> None:
        """Zero-polling reconnect loop: parked on EOF when connected, watchfiles when absent."""
        backoff_s = 1.0
        while not self._stop_event.is_set():
            if self._client.connected:
                backoff_s = 1.0
                self._disconnect_event.clear()
                if not self._client.connected:
                    continue
                stop_wait = asyncio.create_task(self._stop_event.wait())
                disc_wait = asyncio.create_task(self._disconnect_event.wait())
                try:
                    await asyncio.wait(
                        {stop_wait, disc_wait},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for task in (stop_wait, disc_wait):
                        if not task.done():
                            task.cancel()
                            try:
                                await task
                            except asyncio.CancelledError:
                                pass
                continue

            sock_path = self.daemon_dir / "daemon.sock"
            token_path = self.daemon_dir / "token"
            if sock_path.exists() and token_path.is_file():
                try:
                    ok = await self._client.ensure_connected()
                    if ok:
                        self._sync_client_inbox()
                        backoff_s = 1.0
                        continue
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.debug("omp daemon.sock reconnect attempt failed", exc_info=True)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff_s)
                except TimeoutError:
                    backoff_s = min(30.0, backoff_s * 2.0)
                    continue
            else:
                backoff_s = 1.0
                await self._wait_for_socket_event(backoff_s=backoff_s)

    async def stop(self) -> None:
        """Stop the reconnect watcher and close the persistent ``daemon.sock`` connection."""
        self._stop_event.set()
        self._disconnect_event.set()
        if self._reconnect_task is not None:
            self._reconnect_task.cancel()
            try:
                await self._reconnect_task
            except asyncio.CancelledError:
                pass
            self._reconnect_task = None
        await self._client.close()

    async def close(self) -> None:
        await self.stop()

    def _sync_client_inbox(self) -> None:
        """Drain raw frames from ``OmpMeshClient.inbox`` into the seq-indexed hub buffer."""
        raw_items = self._client.read_inbox(clear=True)
        for item in raw_items:
            self._inbox_seq += 1
            self._shared_inbox.append((self._inbox_seq, dict(item)))

    def enqueue_caller_message(self, caller_key: str, entry: dict[str, Any]) -> None:
        """Append a message directly to a specific caller's private inbox buffer."""
        key = caller_key.strip() or "default"
        bucket = self._caller_private_inbox.get(key)
        if bucket is None:
            bucket = deque(maxlen=self._inbox_capacity)
            self._caller_private_inbox[key] = bucket
        bucket.append(dict(entry))

    def drain_caller_inbox(
        self, caller_key: str = "default", *, clear: bool = True
    ) -> list[dict[str, Any]]:
        """Read buffered mesh deliveries for ``caller_key`` without disturbing other callers."""
        self._sync_client_inbox()
        key = caller_key.strip() or "default"
        cursor = self._caller_cursors.get(key, 0)
        shared_msgs: list[dict[str, Any]] = []
        newest_seq = cursor
        for seq, item in self._shared_inbox:
            if seq > cursor:
                shared_msgs.append(dict(item))
                newest_seq = seq
        private_bucket = self._caller_private_inbox.get(key)
        private_msgs = [dict(m) for m in private_bucket] if private_bucket else []
        if clear:
            self._caller_cursors[key] = max(newest_seq, self._inbox_seq)
            if private_bucket is not None:
                private_bucket.clear()
        return [*shared_msgs, *private_msgs]

    def inbox_count(self, caller_key: str = "default") -> int:
        """Return unread mesh inbox count for ``caller_key``."""
        self._sync_client_inbox()
        key = caller_key.strip() or "default"
        cursor = self._caller_cursors.get(key, 0)
        shared_count = sum(1 for seq, _ in self._shared_inbox if seq > cursor)
        private_count = len(self._caller_private_inbox.get(key, ()))
        return shared_count + private_count

    async def send_to_pid(
        self,
        to_pid: int,
        *,
        body: str,
        to_agent: str = "Main",
        timeout_s: float = 5.0,
    ) -> dict[str, Any] | None:
        """One-way push to ``pid:<to_pid>`` over the persistent mesh connection."""
        if to_pid <= 0 or not body.strip():
            return None
        try:
            subagent = None if to_agent == "Main" else to_agent
            res = await self._client.send(
                to_pid=to_pid,
                body=body,
                subagent=subagent,
                wait_reply=False,
                timeout_s=timeout_s,
            )
            receipt = res.get("receipt")
            return (
                receipt
                if isinstance(receipt, dict)
                else {"outcome": res.get("status", "delivered")}
            )
        except OmpMeshError:
            log.debug(
                "Could not push follow-up to pid:%s via persistent GatewayMeshHub",
                to_pid,
                exc_info=True,
            )
            return None

    async def policy_summary(self, role: str | None) -> dict[str, Any]:
        """Return active role capabilities and persistent mesh status (``GET /v1/peers/policy``)."""
        policy = self.policy_for_role(role)
        mesh_ok = await self.ensure_connected()
        return {
            "role": policy.role,
            "can_talk_to_lifeos": policy.is_lifeos_allowed(),
            "can_manage_gateway_sessions": policy.can_manage_gateway_sessions(),
            "can_signal_external": policy.can_signal_external(),
            "allowed_cwds": [str(p) for p in policy.allowed_cwds],
            "private_root": str(policy.private_root),
            "mesh_connected": mesh_ok,
            "mesh_pid": self._client.my_pid,
            "mesh_name": self._client.title,
            "mesh_error": self._client.last_error,
        }

    async def _scan_host_processes(self) -> list[dict[str, Any]]:
        if self._host_process_scanner is not None:
            return await self._host_process_scanner()
        return await peer_discovery._scan_host_processes_async()

    async def _query_pulse_health(self) -> dict[str, Any]:
        if self._pulse_health_fn is not None:
            return await self._pulse_health_fn()
        return await peer_discovery._query_pulse_health_async(
            self._pulse_url,
            transport=self._pulse_transport,
        )

    async def list_peers(
        self,
        *,
        role: str | None,
        caller_key: str = "default",
        sessions_status: list[dict[str, Any]] | None = None,
        active_gui_turns: list[dict[str, Any]] | None = None,
        host_processes: list[dict[str, Any]] | None = None,
        pulse_health: dict[str, Any] | None = None,
        include_host_procs: bool = True,
        include_pulse: bool = True,
    ) -> dict[str, Any]:
        """Unified live peer discovery combining mesh peers + Gateway named sessions + role actions."""
        policy = self.policy_for_role(role)

        async def _get_procs() -> list[dict[str, Any]]:
            if host_processes is not None:
                return host_processes
            if not include_host_procs:
                return []
            return await self._scan_host_processes()

        async def _get_pulse() -> dict[str, Any]:
            if pulse_health is not None:
                return pulse_health
            if not include_pulse:
                return {"reachable": False, "status": "unreachable"}
            return await self._query_pulse_health()

        mesh_ok, resolved_procs, resolved_pulse = await asyncio.gather(
            self.ensure_connected(),
            _get_procs(),
            _get_pulse(),
        )
        mesh_peers = [
            p for pid, p in sorted(self._client.peers.items()) if pid != self._client.my_pid
        ]
        agents = peer_discovery._build_unified_agents(
            policy=policy,
            mesh_peers=mesh_peers,
            gateway_reachable=True,
            gateway_sessions=list(sessions_status or []),
            gateway_auth_error=None,
            host_processes=resolved_procs,
            pulse_health=resolved_pulse,
            active_gui_turns=active_gui_turns,
            ancestor_pids_fn=self._ancestor_pids_fn,
            proc_env_fn=self._proc_env_fn,
        )
        return {
            "caller": {
                "role": policy.role,
                "can_talk_to_lifeos": policy.is_lifeos_allowed(),
                "mesh_connected": mesh_ok,
                "mesh_pid": self._client.my_pid,
                "mesh_name": self._client.title,
                "inbox_count": self.inbox_count(caller_key),
            },
            "agents": agents,
        }

    async def send_peer(
        self,
        *,
        role: str | None,
        target: str,
        message: str,
        mode: Literal["prompt", "steer", "follow_up"] = "prompt",
        wait_reply: bool = True,
        timeout_s: float = 60.0,
        sender: str | None = None,
        parent_call_id: str | None = None,
        sessions: Any | None = None,
    ) -> dict[str, Any]:
        """Send a live message/steer to ``session:<name>`` or ``pid:<N>[/<subagent>]``."""
        if not isinstance(message, str) or not message.strip():
            raise PeerValidationError("message must not be empty")
        if mode not in ("prompt", "steer", "follow_up"):
            raise PeerValidationError(
                f"Invalid mode {mode!r}; expected 'prompt', 'steer', or 'follow_up'"
            )
        clean_target = target.strip()
        bounded_timeout = float(max(5.0, min(float(timeout_s), 1800.0)))
        policy = self.policy_for_role(role)

        sess_match = SESSION_ADDR_RE.match(clean_target)
        if sess_match:
            if not policy.is_lifeos_allowed():
                raise PeerPermissionError(
                    f"Messaging gateway session '{clean_target}' is blocked for role '{policy.role}'. "
                    "Requires role 'peer', 'coordinator', or 'admin'."
                )
            sess_name = _validate_segment(sess_match.group(1), "session name")
            if sessions is None:
                raise PeerUnavailableError("Session manager is not configured")
            eff_sender = (
                sanitize_peer_sender(sender) or f"{self._client.my_pid}/{self._client.title}"
            )
            try:
                send_kwargs: dict[str, Any] = {
                    "message": message,
                    "mode": mode,
                    "wait_reply": wait_reply,
                    "timeout_s": bounded_timeout,
                    "sender": eff_sender,
                }
                if parent_call_id is not None:
                    send_kwargs["parent_call_id"] = parent_call_id
                data = await sessions.send_session(sess_name, **send_kwargs)
            except KeyError as exc:
                raise PeerNotFoundError(f"Unknown session {sess_name!r}") from exc
            except SessionDisabledError as exc:
                raise PeerConflictError(str(exc)) from exc
            except (RuntimeError, TimeoutError) as exc:
                raise PeerUnavailableError(str(exc), status_code=502) from exc

            if isinstance(data, dict) and data.get("status") == "running":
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
            return dict(data) if isinstance(data, dict) else {"result": data}

        m = PEER_ADDR_RE.match(clean_target)
        if not m:
            raise PeerValidationError(
                f"Unknown peer target '{clean_target}'. Pass a gateway named session "
                "('session:<name>') or live omp PID ('pid:<N>' / '<N>')."
            )
        to_pid = int(m.group(1))
        subagent = m.group(2)

        await self.ensure_connected()
        peer_info = self._client.peers.get(to_pid)
        if not policy.can_message_peer(peer_info):
            if peer_info is None:
                raise PeerPermissionError(
                    f"Messaging unknown peer ({clean_target}) is blocked for role '{policy.role}'. "
                    "Requires role 'peer', 'coordinator', or 'admin'."
                )
            raise PeerPermissionError(
                f"Messaging peer ({clean_target}) is blocked for role '{policy.role}'. "
                "Requires role 'peer', 'coordinator', or 'admin'."
            )
        try:
            return await self._client.send(
                to_pid=to_pid,
                body=message,
                subagent=subagent,
                wait_reply=wait_reply,
                timeout_s=bounded_timeout,
            )
        except OmpMeshTimeoutError as exc:
            raise PeerUnavailableError(str(exc), status_code=504) from exc
        except OmpMeshError as exc:
            raise PeerUnavailableError(str(exc), status_code=503) from exc

    async def read_inbox(
        self,
        *,
        role: str | None,
        caller_key: str = "default",
        peer_id: str = "",
        clear: bool = True,
        turn_id: str = "",
        limit: int = 20,
        sessions: Any | None = None,
    ) -> dict[str, Any]:
        """Read per-caller mesh inbox or Gateway named session turns."""
        policy = self.policy_for_role(role)
        target = peer_id.strip()
        tid = turn_id.strip()
        if target:
            sess_match = SESSION_ADDR_RE.match(target)
            if not sess_match:
                raise PeerValidationError(
                    "read_inbox only supports daemon.sock mesh (empty peer_id) or gateway "
                    f"sessions ('session:<name>'), got '{target}'."
                )
            if not policy.is_lifeos_allowed():
                raise PeerPermissionError(
                    f"Reading turns for gateway session '{target}' is blocked for role '{policy.role}'. "
                    "Requires role 'peer', 'coordinator', or 'admin'."
                )
            if sessions is None:
                raise PeerUnavailableError("Session manager is not configured")
            sess_name = _validate_segment(sess_match.group(1), "session name")
            if tid:
                clean_tid = _validate_segment(tid, "turn id")
                try:
                    turn = sessions.get_turn(sess_name, clean_tid)
                except KeyError as exc:
                    raise PeerNotFoundError(f"Unknown session {sess_name!r}") from exc
                if turn is None:
                    raise PeerNotFoundError(f"Unknown turn {clean_tid!r} for session {sess_name!r}")
                return {
                    "source": target,
                    "session": sess_name,
                    "turn": turn,
                    "messages": [turn],
                }
            bounded_limit = max(1, min(int(limit), 100))
            try:
                turns = sessions.list_turns(sess_name, limit=bounded_limit)
            except KeyError as exc:
                raise PeerNotFoundError(f"Unknown session {sess_name!r}") from exc
            return {
                "source": target,
                "session": sess_name,
                "turns": turns,
                "messages": turns,
            }

        return {
            "source": "omp-daemon-mesh",
            "messages": self.drain_caller_inbox(caller_key, clear=clear),
        }

    async def start_peer(
        self,
        *,
        role: str | None,
        peer_id: str,
        sessions: Any | None = None,
    ) -> dict[str, Any]:
        """Start a Gateway named session (`session:<name>`), requiring coordinator or admin."""
        policy = self.policy_for_role(role)
        target = peer_id.strip()
        sess_match = SESSION_ADDR_RE.match(target)
        if not sess_match:
            raise PeerValidationError(
                f"start_peer only supports gateway named sessions ('session:<name>'), got '{target}'."
            )
        if not policy.can_manage_gateway_sessions():
            raise PeerPermissionError(
                f"Role '{policy.role}' cannot start gateway session '{target}'; "
                "requires role 'coordinator' or 'admin'."
            )
        if sessions is None:
            raise PeerUnavailableError("Session manager is not configured")
        sess_name = _validate_segment(sess_match.group(1), "session name")
        try:
            res = await sessions.start_session(sess_name)
        except KeyError as exc:
            raise PeerNotFoundError(f"Unknown session {sess_name!r}") from exc
        except SessionDisabledError as exc:
            raise PeerConflictError(str(exc)) from exc
        except RuntimeError as exc:
            raise PeerUnavailableError(str(exc), status_code=502) from exc
        return dict(res) if isinstance(res, dict) else {"name": sess_name, "status": "started"}

    async def _known_external_pids(self) -> set[int]:
        await self.ensure_connected()
        pids: set[int] = {pid for pid in self._client.peers if pid != self._client.my_pid}
        for proc in await self._scan_host_processes():
            pid = proc.get("pid")
            if isinstance(pid, int):
                pids.add(pid)
        return pids

    def _signal_external_peer(
        self,
        policy: PeersPolicy,
        target: str,
        sig: signal.Signals,
        *,
        known_pids: set[int] | None = None,
        peer_id_override: str | None = None,
    ) -> dict[str, Any]:
        if not policy.can_signal_external():
            raise PeerPermissionError(
                f"Role '{policy.role}' cannot signal external OS processes ('{target}'); "
                "requires role 'admin'."
            )
        m = PEER_ADDR_RE.match(target)
        if not m:
            raise PeerValidationError(
                f"Cannot signal '{target}': pass a gateway session ('session:<name>') "
                "or external PID ('pid:<N>' / '<N>')."
            )
        pid = int(m.group(1))
        if pid <= 1 or pid == os.getpid() or pid == self._client.my_pid:
            raise PeerValidationError(f"Refusing to signal protected PID {pid}.")
        if known_pids is not None and pid not in known_pids:
            raise PeerValidationError(
                f"Refusing to signal unlisted external PID {pid}. "
                "Only peers visible in list_peers may be signaled."
            )
        try:
            self._signal_fn(pid, sig)
        except ProcessLookupError as exc:
            raise PeerNotFoundError(f"External peer PID {pid} is not running.") from exc
        except PermissionError as exc:
            raise PeerPermissionError(f"Permission denied signaling PID {pid}.") from exc
        return {
            "peer_id": peer_id_override or target,
            "pid": pid,
            "status": "signaled",
            "signal": sig.name,
            "role": policy.role,
        }

    async def abort_peer(
        self,
        *,
        role: str | None,
        peer_id: str,
        sessions: Any | None = None,
    ) -> dict[str, Any]:
        """Abort an active turn on ``session:<name>`` (coordinator/admin) or SIGINT ``pid:<N>`` (admin)."""
        policy = self.policy_for_role(role)
        target = peer_id.strip()
        sess_match = SESSION_ADDR_RE.match(target)
        if sess_match:
            if not policy.can_manage_gateway_sessions():
                raise PeerPermissionError(
                    f"Role '{policy.role}' cannot abort gateway session '{target}'; "
                    "requires role 'coordinator' or 'admin'."
                )
            if sessions is None:
                raise PeerUnavailableError("Session manager is not configured")
            sess_name = _validate_segment(sess_match.group(1), "session name")
            try:
                res = await sessions.abort_session(sess_name)
            except KeyError as exc:
                raise PeerNotFoundError(f"Unknown session {sess_name!r}") from exc
            return dict(res) if isinstance(res, dict) else {"name": sess_name, "aborted": True}

        known = await self._known_external_pids() if policy.can_signal_external() else None
        return self._signal_external_peer(policy, target, signal.SIGINT, known_pids=known)

    async def stop_peer(
        self,
        *,
        role: str | None,
        peer_id: str,
        sessions: Any | None = None,
    ) -> dict[str, Any]:
        """Stop ``session:<name>`` (coordinator/admin), ``pulse`` (admin), or ``pid:<N>`` (admin)."""
        policy = self.policy_for_role(role)
        target = peer_id.strip()
        sess_match = SESSION_ADDR_RE.match(target)
        if sess_match:
            if not policy.can_manage_gateway_sessions():
                raise PeerPermissionError(
                    f"Role '{policy.role}' cannot stop gateway session '{target}'; "
                    "requires role 'coordinator' or 'admin'."
                )
            if sessions is None:
                raise PeerUnavailableError("Session manager is not configured")
            sess_name = _validate_segment(sess_match.group(1), "session name")
            try:
                res = await sessions.stop_session(sess_name, reason="peers_api")
            except KeyError as exc:
                raise PeerNotFoundError(f"Unknown session {sess_name!r}") from exc
            return dict(res) if isinstance(res, dict) else {"name": sess_name, "stopped": True}

        if target == "pulse":
            if not policy.can_signal_external():
                raise PeerPermissionError(
                    f"Role '{policy.role}' cannot stop external service 'pulse'; "
                    "requires role 'admin'."
                )
            host_procs = await self._scan_host_processes()
            pulse_proc = next((p for p in host_procs if p.get("kind") == "pulse"), None)
            if pulse_proc is None:
                raise PeerNotFoundError("External service 'pulse' is not running.")
            pulse_pid = int(pulse_proc["pid"])
            return self._signal_external_peer(
                policy,
                f"pid:{pulse_pid}",
                signal.SIGTERM,
                known_pids={pulse_pid},
                peer_id_override="pulse",
            )

        known = await self._known_external_pids() if policy.can_signal_external() else None
        return self._signal_external_peer(policy, target, signal.SIGTERM, known_pids=known)


class OmpMeshPusher:
    """Follow-up pusher for ``pid:<N>`` peers (uses GatewayMeshHub when supplied, else one-shot)."""

    def __init__(
        self,
        daemon_dir: Path,
        *,
        sender_name: str = "mypai-gateway",
        build_label: str = "mypai-gateway",
        mesh_hub: GatewayMeshHub | None = None,
    ) -> None:
        self._daemon_dir = daemon_dir
        self._sender_name = sender_name
        self._build_label = build_label
        self._mesh_hub = mesh_hub

    async def send_to_pid(
        self,
        to_pid: int,
        *,
        body: str,
        to_agent: str = "Main",
        timeout_s: float = 5.0,
    ) -> dict[str, Any] | None:
        """Push a message to pid:<to_pid> over omp daemon.sock and await its delivery receipt."""
        if self._mesh_hub is not None:
            return await self._mesh_hub.send_to_pid(
                to_pid,
                body=body,
                to_agent=to_agent,
                timeout_s=timeout_s,
            )
        return await push_mesh_message(
            self._daemon_dir,
            to_pid=to_pid,
            body=body,
            to_agent=to_agent,
            sender_name=self._sender_name,
            build_label=self._build_label,
            timeout_s=timeout_s,
        )


__all__ = [
    "GatewayMeshHub",
    "OmpMeshPusher",
    "PeerConflictError",
    "PeerError",
    "PeerNotFoundError",
    "PeerPermissionError",
    "PeerUnavailableError",
    "PeerValidationError",
    "normalize_peer_role",
    "parse_caller_pid",
    "policy_for_role",
]
