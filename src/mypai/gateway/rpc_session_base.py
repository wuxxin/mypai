"""Shared OmpRpcProcess supervision base for PrincipalChatController & ManagedAgentSession."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections import OrderedDict
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from mypai.gateway.config import GatewayConfig, NamedSessionConfig
from mypai.gateway.ids import new_turn_id
from mypai.rpc.process import (
    OmpRpcProcess,
    extract_assistant_text,
    extract_text_delta,
    iso_utc,
)

if TYPE_CHECKING:
    from mypai.gateway.events import UiEventBus

log = logging.getLogger(__name__)

GATEWAY_ROUTER_CLIENT_ID = "mypai"
DEFAULT_MAX_TRACKED_TURNS = 100
_MAX_PEER_SENDER_LEN = 120
_SENDER_ALLOWED_RE = re.compile(r"[^A-Za-z0-9_./:@ -]+")

TurnStatus = Literal["running", "completed", "error", "aborted", "exited"]
TurnMode = Literal["prompt", "steer", "follow_up"]


def sanitize_peer_sender(raw: str | None) -> str | None:
    """Sanitize a peer caller identity against newlines, brackets, and prompt injection."""
    if not raw or not isinstance(raw, str):
        return None
    first_line = raw.replace("\r", "\n").split("\n", 1)[0]
    cleaned = _SENDER_ALLOWED_RE.sub("", first_line)
    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned:
        return None
    return cleaned[:_MAX_PEER_SENDER_LEN]


def format_peer_envelope(message: str, sender: str | None) -> str:
    """Prepend a server-side ``[peer:<caller>] `` envelope when *sender* is present."""
    clean_sender = sanitize_peer_sender(sender)
    if not clean_sender:
        return message
    return f"[peer:{clean_sender}] {message}"


def normalize_turn_status(raw: str | None) -> TurnStatus:
    """Normalize an RPC turn completion status into the canonical TurnStatus enum."""
    low = (raw or "").strip().lower()
    if low == "running":
        return "running"
    if low == "completed":
        return "completed"
    if low == "error":
        return "error"
    if low in ("aborted", "cancelled", "canceled"):
        return "aborted"
    if low == "exited":
        return "exited"
    if low in ("failed", "timeout"):
        return "error"
    return "completed"


@dataclass(slots=True)
class SessionTurnRecord:
    """Tracked turn state for a named session dispatch (conforms to SessionTurnResponse)."""

    turn_id: str
    session: str
    status: TurnStatus
    mode: TurnMode
    sender: str | None
    text: str
    error: str | None
    started_at: str
    completed_at: str | None = None

    def to_dict(
        self,
        *,
        dispatched: str | None = None,
        include_partial: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "turn_id": self.turn_id,
            "session": self.session,
            "name": self.session,
            "status": self.status,
            "mode": self.mode,
            "dispatched": dispatched or self.mode,
            "sender": self.sender,
            "text": self.text,
            "error": self.error,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
        }
        if include_partial or self.status == "running":
            payload["partial_text"] = self.text
        return payload


class SessionTurnTracker:
    """Bounded per-session registry of TN-<uuidv7> dispatches."""

    def __init__(self, *, max_turns: int = DEFAULT_MAX_TRACKED_TURNS) -> None:
        self._max_turns = max(1, int(max_turns))
        self._turns: OrderedDict[str, SessionTurnRecord] = OrderedDict()

    def create(
        self,
        session: str,
        *,
        mode: TurnMode = "prompt",
        sender: str | None = None,
    ) -> SessionTurnRecord:
        turn_id = new_turn_id()
        now_iso = iso_utc(datetime.now(timezone.utc)) or ""
        rec = SessionTurnRecord(
            turn_id=turn_id,
            session=session,
            status="running",
            mode=mode,
            sender=sanitize_peer_sender(sender),
            text="",
            error=None,
            started_at=now_iso,
            completed_at=None,
        )
        self._turns[turn_id] = rec
        self._evict_overflow()
        return rec

    def _evict_overflow(self) -> None:
        while len(self._turns) > self._max_turns:
            evict_key: str | None = None
            for tid, rec in self._turns.items():
                if rec.status != "running":
                    evict_key = tid
                    break
            if evict_key is None:
                evict_key = next(iter(self._turns))
            self._turns.pop(evict_key, None)

    def update_partial(self, turn_id: str | None, text: str) -> None:
        if not turn_id:
            return
        rec = self._turns.get(turn_id)
        if rec is not None and rec.status == "running":
            rec.text = text

    def finish(
        self,
        turn_id: str | None,
        *,
        status: TurnStatus,
        text: str | None = None,
        error: str | None = None,
    ) -> SessionTurnRecord | None:
        if not turn_id:
            return None
        rec = self._turns.get(turn_id)
        if rec is None:
            return None
        rec.status = status
        if text is not None:
            rec.text = text
        rec.error = error
        rec.completed_at = iso_utc(datetime.now(timezone.utc))
        return rec

    def get(self, turn_id: str) -> dict[str, Any] | None:
        rec = self._turns.get(turn_id)
        return rec.to_dict() if rec is not None else None

    def list_turns(self, *, limit: int = 20) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), self._max_turns))
        items = list(self._turns.values())
        items.reverse()
        return [rec.to_dict() for rec in items[:capped]]


def bind_router_client_id(
    rpc: OmpRpcProcess,
    client_id: str = GATEWAY_ROUTER_CLIENT_ID,
) -> None:
    """Ensure child processes spawned by *rpc* export ``MYPAI_ROUTER_CLIENT_ID=mypai``."""
    transport = rpc._transport
    orig_start = transport.start

    async def _start_with_client_id(
        cmd: list[str],
        *,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        headless_notifications: bool = True,
    ) -> asyncio.subprocess.Process:
        child_env = dict(os.environ) if env is None else dict(env)
        child_env["MYPAI_ROUTER_CLIENT_ID"] = client_id
        return await orig_start(
            cmd,
            cwd=cwd,
            env=child_env,
            headless_notifications=headless_notifications,
        )

    setattr(transport, "start", _start_with_client_id)


class BaseRpcSession:
    """Shared OmpRpcProcess lifecycle, state publishing, turn tracking, and frame settlement."""

    def __init__(
        self,
        config: GatewayConfig,
        session_config: NamedSessionConfig,
        *,
        default_preamble: str = "",
        cmd_override: list[str] | None = None,
        event_bus: UiEventBus | None = None,
        bind_client_id: bool = False,
    ) -> None:
        self._cfg = config
        self._spec = session_config
        self._event_bus: UiEventBus | None = event_bus
        self._lock = asyncio.Lock()
        self._last_published_session_state: tuple[str, bool, bool] | None = None

        self._rpc = OmpRpcProcess(
            session_config,
            default_preamble=default_preamble,
            cmd_override=cmd_override,
            on_frame=self._handle_rpc_frame,
            on_unexpected_exit=self._on_unexpected_exit,
            on_idle=lambda: self.close_session(reason="idle"),
        )
        if bind_client_id:
            bind_router_client_id(self._rpc)

        self._rpc_seq: int = 0
        self._turn_done: asyncio.Future[dict[str, Any]] | None = None
        self._turn_req_id: str | None = None
        self._turn_stream_chunks: list[str] = []
        self._turn_aborted: bool = False
        self._turns = SessionTurnTracker()
        self._linked_turn_ids: list[str] = []
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    @property
    def name(self) -> str:
        return self._spec.name

    @property
    def session_config(self) -> NamedSessionConfig:
        return self._spec

    @property
    def state(self) -> str:
        return self._rpc.state

    @property
    def is_active(self) -> bool:
        return self._rpc.is_active

    @property
    def is_busy(self) -> bool:
        return self._rpc.busy

    @property
    def _proc(self) -> asyncio.subprocess.Process | None:
        return self._rpc.proc

    def status(self) -> dict[str, Any]:
        return self._rpc.status()

    def telemetry(self, *, limit: int = 20) -> list[dict[str, Any]]:
        return self._rpc.telemetry_snapshot(limit=limit)

    def list_turns(self, *, limit: int = 20) -> list[dict[str, Any]]:
        return self._turns.list_turns(limit=limit)

    def get_turn(self, turn_id: str) -> dict[str, Any] | None:
        return self._turns.get(turn_id)

    def record_restart(self) -> None:
        self._rpc.record_restart()

    def set_event_bus(self, event_bus: UiEventBus | None) -> None:
        self._event_bus = event_bus

    def _publish_session_state(self, *, reason: str | None = None) -> None:
        if self._event_bus is None:
            return
        key = (self._rpc.state, self._rpc.is_active, self._rpc.busy)
        if key == self._last_published_session_state:
            return
        self._last_published_session_state = key
        payload: dict[str, Any] = {
            "name": self._rpc.name,
            "kind": self._rpc.spec.kind,
            "state": self._rpc.state,
            "active": self._rpc.is_active,
            "busy": self._rpc.busy,
            "session_id": self._rpc.session_id,
        }
        if reason:
            payload["reason"] = reason
        try:
            self._event_bus.publish("sessions", payload)
        except Exception:
            log.debug("Failed to publish sessions SSE event", exc_info=True)

    def _track_bg_task(self, task: asyncio.Task[Any]) -> None:
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    log.debug("%s background task ended with error: %s", self.name, exc)

        task.add_done_callback(_done)

    def _spawn_bg(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._track_bg_task(task)

    async def _cancel_bg_tasks(self) -> None:
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        self._bg_tasks.clear()

    def _finish_linked_turns(
        self,
        *,
        status: TurnStatus,
        text: str | None = None,
        error: str | None = None,
    ) -> None:
        for linked_id in self._linked_turn_ids:
            self._turns.finish(linked_id, status=status, text=text, error=error)
        self._linked_turn_ids = []

    async def ensure_running(self) -> dict[str, Any]:
        """Wake the RPC session if currently idle."""
        async with self._lock:
            woke = await self._rpc.ensure_awake()
            if woke:
                self._rpc.reset_idle_timer()
                self._publish_session_state(reason="wake")
            return self.status()

    async def _await_tracked_send(
        self,
        rec: SessionTurnRecord,
        coro_factory: Callable[[], Coroutine[Any, Any, dict[str, Any]]],
        *,
        wait_reply: bool,
        timeout_s: float,
        task_name: str,
    ) -> dict[str, Any]:
        """Run a tracked send task non-wedging and return either full result or running snapshot."""
        task = asyncio.create_task(coro_factory(), name=task_name)
        self._track_bg_task(task)
        if not wait_reply:
            return rec.to_dict(dispatched="prompt", include_partial=True)
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=timeout_s)
        except TimeoutError:
            cur = self._turns.get(rec.turn_id)
            if cur is not None:
                cur["dispatched"] = "prompt"
                cur.setdefault("partial_text", cur.get("text", ""))
                return cur
            return rec.to_dict(dispatched="prompt", include_partial=True)

    async def _abort_active_turn_before_close(self, *, reason: str, current_text: str) -> None:
        """Abort an in-flight turn cleanly before EOF shutdown."""
        if self._rpc.busy and self._turn_done is not None and not self._turn_done.done():
            await self.abort()
            try:
                await asyncio.wait_for(asyncio.shield(self._turn_done), timeout=2.0)
            except TimeoutError:
                if self._turn_done is not None and not self._turn_done.done():
                    self._turn_done.set_result(
                        {
                            "status": "aborted",
                            "text": current_text,
                            "error": f"Closed ({reason})",
                        }
                    )

    def _settle_turn_future(self, payload: dict[str, Any]) -> None:
        if self._turn_done is not None and not self._turn_done.done():
            self._turn_done.set_result(payload)

    def _extract_frame_text_delta(self, frame: dict[str, Any]) -> str | None:
        return extract_text_delta(frame)

    def _extract_frame_assistant_text(self, frame: dict[str, Any]) -> str:
        msg = frame.get("message")
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            return extract_assistant_text(msg.get("content"))
        return ""

    async def abort(self) -> bool:
        """Abort an in-flight RPC turn."""
        if not self.is_active or not self._rpc.busy:
            return False
        self._turn_aborted = True
        self._rpc.last_outcome = "aborted"
        try:
            await self._rpc.send_rpc({"type": "abort"})
            return True
        except Exception:
            log.debug("Failed to send RPC abort for %s", self.name, exc_info=True)
            return False

    def _handle_rpc_frame(self, frame: dict[str, Any]) -> None:
        raise NotImplementedError

    def _on_unexpected_exit(self, rc: int | None, prev_state: str) -> None:
        raise NotImplementedError

    async def close_session(self, reason: str = "manual") -> dict[str, Any]:
        raise NotImplementedError


__all__ = [
    "DEFAULT_MAX_TRACKED_TURNS",
    "GATEWAY_ROUTER_CLIENT_ID",
    "BaseRpcSession",
    "SessionTurnRecord",
    "SessionTurnTracker",
    "TurnMode",
    "TurnStatus",
    "bind_router_client_id",
    "format_peer_envelope",
    "normalize_turn_status",
    "sanitize_peer_sender",
]
