"""UDS JSON-RPC client implementing the Gateway ``ManagedSession`` interface for isolated sessions.

Used by ``mypai-gateway`` to route ``session:agy-ops`` over a ``0600`` Unix domain socket to
``mypai-agy-ops.service`` (which runs in an isolated non-private sandbox with zero
``mounts.private``) instead of spawning ``headless-agy`` inside ``lifeos``-mounted gateway.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from mypai.defaults import expand_env_path
from mypai.gateway.config import GatewayConfig, NamedSessionConfig
from mypai.gateway.rpc_session_base import (
    DEFAULT_HARD_CEILING_MULTIPLIER,
    DEFAULT_OPS_MAX_CONTEXT_TOKENS,
    SessionTurnRecord,
    SessionTurnTracker,
    TurnStatus,
    is_agy_backend,
    normalize_turn_status,
    sanitize_peer_sender,
)
from mypai.gateway.telemetry import (
    TurnTelemetryService,
    TurnTelemetryStatus,
    TurnTelemetryUpsertRequest,
    sanitize_call_id,
)
from mypai.gateway.watchdog import (
    SessionKindClass,
    SessionLifecycleState,
    SessionStallWatchdog,
    WatchdogTarget,
    compute_steerability,
    derive_lifecycle_state,
)
from mypai.ids import new_call_id
from mypai.rpc.process import RPC_STREAM_LIMIT_BYTES

if TYPE_CHECKING:
    from mypai.gateway.db import GatewayDatabase
    from mypai.gateway.events import UiEventBus

log = logging.getLogger(__name__)


def _map_turn_status_to_telemetry(status: TurnStatus) -> TurnTelemetryStatus:
    if status == "completed":
        return "done"
    if status == "aborted":
        return "cancelled"
    return "error"


class RemoteSocketSession:
    """Gateway ``ManagedSession`` adapter forwarding lifecycle & turns over a 0600 UDS socket."""

    def __init__(
        self,
        config: GatewayConfig,
        session_config: NamedSessionConfig,
        *,
        db: GatewayDatabase | None = None,
        cmd_override: list[str] | None = None,
        event_bus: UiEventBus | None = None,
        max_context_tokens: int | None = None,
        auto_reset_on_caller_switch: bool | None = None,
        watchdog: SessionStallWatchdog | None = None,
        socket_path: str | Path | None = None,
        connect_timeout_s: float = 5.0,
    ) -> None:
        del cmd_override  # Isolated remote sessions never spawn a local subprocess
        self._cfg = config
        self._spec = session_config
        self._db: GatewayDatabase | None = db
        self._event_bus: UiEventBus | None = event_bus
        self._watchdog: SessionStallWatchdog | None = watchdog
        self._connect_timeout_s = max(0.2, float(connect_timeout_s))

        raw_sock = (
            str(socket_path).strip()
            if socket_path is not None and str(socket_path).strip()
            else str(session_config.socket_path or "").strip()
        )
        if not raw_sock:
            raise ValueError(
                f"RemoteSocketSession for {session_config.name!r} requires a non-empty socket_path"
            )
        self._socket_path: Path = expand_env_path(raw_sock)

        self._is_agy_backend: bool = is_agy_backend(session_config)
        raw_max_ctx = (
            max_context_tokens
            if max_context_tokens is not None
            else getattr(session_config, "max_context_tokens", None)
        )
        if raw_max_ctx is None and session_config.name in ("lifeos-ops", "agy-ops"):
            raw_max_ctx = DEFAULT_OPS_MAX_CONTEXT_TOKENS
        self._max_context_tokens: int | None = (
            int(raw_max_ctx) if raw_max_ctx is not None and int(raw_max_ctx) > 0 else None
        )
        raw_auto_reset = (
            auto_reset_on_caller_switch
            if auto_reset_on_caller_switch is not None
            else getattr(session_config, "auto_reset_on_caller_change", None)
        )
        self._auto_reset_on_caller_switch: bool = (
            bool(raw_auto_reset) if raw_auto_reset is not None else True
        )

        self._turns = SessionTurnTracker()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._active_turn_id: str | None = None
        self._linked_turn_ids: list[str] = []

        self._state: str = "idle"
        self._last_outcome: str = "idle"
        self._active: bool = False
        self._busy: bool = False
        self._stall_reason: str | None = None
        self._waiting_on_principal: bool = False
        self._context_tokens: int = 0
        self._restart_count: int = 0
        self._turn_count: int = 0
        self._session_id: str | None = None
        self._pid: int | None = None
        self._daemon_pid: int | None = None
        self._started_at: str | None = None
        self._last_activity_at: str | None = None
        self._uptime_s: float | None = None
        self._idle_remaining_s: float | None = None
        self._active_caller: str | None = None
        self._context_reset_count: int = 0
        self._last_reset_reason: str | None = None
        self._turn_started_at: datetime | None = None
        self._last_turn_activity_at: datetime | None = None
        self._last_published_state: tuple[str, bool, bool, str, str | None] | None = None
        self._last_live_trace: dict[str, Any] = {
            "session_name": self._spec.name,
            "status": "idle",
            "active_turn_id": None,
            "started_at": None,
            "thinking_preview": "",
            "tools": [],
            "events": [],
            "read_only": True,
        }

    @property
    def name(self) -> str:
        return self._spec.name

    @property
    def session_config(self) -> NamedSessionConfig:
        return self._spec

    @property
    def socket_path(self) -> Path:
        return self._socket_path

    @property
    def state(self) -> str:
        return self._state

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def is_running(self) -> bool:
        return self._active

    @property
    def is_busy(self) -> bool:
        return self._busy

    @property
    def is_agy_backend(self) -> bool:
        return self._is_agy_backend

    @property
    def stall_reason(self) -> str | None:
        return self._stall_reason

    @property
    def context_tokens(self) -> int:
        return self._context_tokens

    @property
    def max_context_tokens(self) -> int | None:
        return self._max_context_tokens

    @property
    def auto_reset_on_caller_switch(self) -> bool:
        return self._auto_reset_on_caller_switch

    @property
    def turn_timeout_seconds(self) -> float:
        raw = self._spec.turn_timeout_seconds
        if raw is not None and float(raw) > 0:
            return float(raw)
        return max(0.05, float(self._cfg.chat_turn_timeout_seconds))

    @property
    def hard_turn_timeout_seconds(self) -> float:
        raw = getattr(self._spec, "hard_turn_timeout_seconds", None)
        if raw is not None and float(raw) > 0:
            return float(raw)
        return self.turn_timeout_seconds * DEFAULT_HARD_CEILING_MULTIPLIER

    @property
    def lifecycle_state(self) -> SessionLifecycleState:
        return derive_lifecycle_state(
            raw_state=self._state,
            active=self._active,
            busy=self._busy,
            enabled=self._spec.enabled,
            last_outcome=self._last_outcome,
            waiting_on_principal=self._waiting_on_principal,
            stalled=self._stall_reason is not None,
            session_class=SessionKindClass.NAMED_PERSISTENT,
        )

    def set_event_bus(self, event_bus: UiEventBus | None) -> None:
        self._event_bus = event_bus

    def set_watchdog(self, watchdog: SessionStallWatchdog | None) -> None:
        self._watchdog = watchdog

    def record_restart(self) -> None:
        self._restart_count += 1

    def mark_stalled(self, reason: str) -> None:
        self._stall_reason = reason
        self._publish_session_state(reason="stalled")

    def clear_stall(self) -> None:
        if self._stall_reason is not None:
            self._stall_reason = None
            self._publish_session_state(reason="stall_cleared")

    def set_waiting_on_principal(self, waiting: bool) -> None:
        next_val = bool(waiting)
        if next_val != self._waiting_on_principal:
            self._waiting_on_principal = next_val
            self._publish_session_state(reason="waiting" if next_val else "resumed")

    def _publish_session_state(self, *, reason: str | None = None) -> None:
        if self._event_bus is None:
            return
        lc = self.lifecycle_state.value
        key = (self._state, self._active, self._busy, lc, self._stall_reason)
        if key == self._last_published_state:
            return
        self._last_published_state = key
        payload: dict[str, Any] = {
            "name": self._spec.name,
            "kind": self._spec.kind,
            "state": self._state,
            "lifecycle_state": lc,
            "stall_reason": self._stall_reason,
            "active": self._active,
            "busy": self._busy,
            "session_id": self._session_id,
        }
        if reason:
            payload["reason"] = reason
        try:
            self._event_bus.publish("sessions", payload)
        except Exception:
            log.debug("Failed to publish remote session SSE state", exc_info=True)

    def _apply_remote_status(self, remote: dict[str, Any], *, reason: str | None = None) -> None:
        if not isinstance(remote, dict):
            return
        if "state" in remote:
            self._state = str(remote["state"] or "idle")
        if "lifecycle" in remote:
            self._last_outcome = str(remote["lifecycle"] or self._state)
        if "active" in remote:
            self._active = bool(remote["active"])
        if "busy" in remote:
            self._busy = bool(remote["busy"])
        if "session_id" in remote:
            self._session_id = str(remote["session_id"]) if remote["session_id"] else None
        if "pid" in remote:
            self._pid = int(remote["pid"]) if remote["pid"] is not None else None
        if "daemon_pid" in remote:
            self._daemon_pid = (
                int(remote["daemon_pid"]) if remote["daemon_pid"] is not None else None
            )
        if "turn_count" in remote and remote["turn_count"] is not None:
            self._turn_count = int(remote["turn_count"])
        if "started_at" in remote:
            self._started_at = str(remote["started_at"]) if remote["started_at"] else None
        if "last_activity_at" in remote:
            self._last_activity_at = (
                str(remote["last_activity_at"]) if remote["last_activity_at"] else None
            )
        if "uptime_s" in remote:
            self._uptime_s = float(remote["uptime_s"]) if remote["uptime_s"] is not None else None
        if "idle_remaining_s" in remote:
            self._idle_remaining_s = (
                float(remote["idle_remaining_s"])
                if remote["idle_remaining_s"] is not None
                else None
            )
        if "context_tokens" in remote and remote["context_tokens"] is not None:
            self._context_tokens = int(remote["context_tokens"])
        if "active_caller" in remote:
            self._active_caller = (
                str(remote["active_caller"]) if remote["active_caller"] is not None else None
            )
        if "context_reset_count" in remote and remote["context_reset_count"] is not None:
            self._context_reset_count = int(remote["context_reset_count"])
        if "last_reset_reason" in remote:
            self._last_reset_reason = (
                str(remote["last_reset_reason"])
                if remote["last_reset_reason"] is not None
                else None
            )
        self._publish_session_state(reason=reason)

    async def _rpc_call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Execute one newline-delimited JSON-RPC request over the UDS socket (zero polling)."""
        read_timeout = (
            max(0.2, float(timeout_s)) if timeout_s is not None else self._connect_timeout_s
        )
        req_id = f"rpc-{uuid.uuid4().hex[:12]}"
        req_payload = {
            "id": req_id,
            "method": method,
            "params": params or {},
        }
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(
                    str(self._socket_path),
                    limit=RPC_STREAM_LIMIT_BYTES,
                ),
                timeout=self._connect_timeout_s,
            )
        except OSError as exc:
            raise ConnectionError(
                f"Isolated session {self._spec.name!r} socket unavailable ({self._socket_path}): {exc}"
            ) from exc

        try:
            raw_req = (json.dumps(req_payload, ensure_ascii=False) + "\n").encode("utf-8")
            writer.write(raw_req)
            await asyncio.wait_for(writer.drain(), timeout=self._connect_timeout_s)
            raw_resp = await asyncio.wait_for(reader.readline(), timeout=read_timeout)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

        if not raw_resp:
            raise ConnectionError(
                f"Isolated session {self._spec.name!r} closed connection before replying to {method!r}"
            )
        try:
            resp = json.loads(raw_resp.decode("utf-8", errors="replace"))
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"Malformed JSON-RPC response from {self._spec.name!r}: {exc}"
            ) from exc

        if not isinstance(resp, dict):
            raise RuntimeError(f"Non-object JSON-RPC response from {self._spec.name!r}")
        if not resp.get("ok"):
            err_obj = resp.get("error")
            if isinstance(err_obj, dict):
                code = str(err_obj.get("code") or "runtime_error")
                msg = str(err_obj.get("message") or "Remote RPC error")
            else:
                code = "runtime_error"
                msg = str(err_obj or "Remote RPC error")
            if code == "permission_denied":
                raise PermissionError(msg)
            if code == "invalid_params":
                raise ValueError(msg)
            raise RuntimeError(f"{self._spec.name} RPC {method} failed ({code}): {msg}")

        result = resp.get("result")
        return result if isinstance(result, dict) else {"value": result}

    def status(self) -> dict[str, Any]:
        lc = self.lifecycle_state
        target_id = f"session:{self._spec.name}"
        steerable, steer_target = compute_steerability(
            target_id=target_id,
            enabled=self._spec.enabled,
            raw_state=self._state,
            lifecycle_state=lc,
        )
        return {
            "name": self._spec.name,
            "kind": self._spec.kind,
            "enabled": self._spec.enabled,
            "start": self._spec.start,
            "unload_on_idle": self._spec.unload_on_idle,
            "peers_role": self._spec.peers_role,
            "approver": self._spec.approver,
            "restart_on_crash": self._spec.should_restart_on_crash,
            "restart_count": self._restart_count,
            "state": self._state,
            "lifecycle": self._last_outcome,
            "lifecycle_state": lc.value,
            "stall_reason": self._stall_reason,
            "context_tokens": self._context_tokens,
            "max_context_tokens": self._max_context_tokens,
            "idle_standby_remaining_seconds": self._idle_remaining_s,
            "steerable": steerable,
            "steer_target": steer_target,
            "turn_timeout_seconds": self.turn_timeout_seconds,
            "hard_turn_timeout_seconds": self.hard_turn_timeout_seconds,
            "backend": "headless-agy" if self._is_agy_backend else "omp-rpc",
            "lane": "cloud" if self._is_agy_backend else "local",
            "remote_socket": str(self._socket_path),
            "active": self._active,
            "busy": self._busy,
            "cwd": str(self._spec.cwd),
            "session_id": self._session_id,
            "session_title": self._spec.name,
            "pid": self._pid,
            "daemon_pid": self._daemon_pid,
            "turn_count": self._turn_count,
            "started_at": self._started_at,
            "last_activity_at": self._last_activity_at,
            "uptime_s": self._uptime_s,
            "idle_remaining_s": self._idle_remaining_s,
            "active_caller": self._active_caller,
            "context_reset_count": self._context_reset_count,
            "last_reset_reason": self._last_reset_reason,
        }

    def watchdog_target(self) -> WatchdogTarget:
        lc = self.lifecycle_state
        target_id = f"session:{self._spec.name}"
        steerable, steer_target = compute_steerability(
            target_id=target_id,
            enabled=self._spec.enabled,
            raw_state=self._state,
            lifecycle_state=lc,
        )
        return WatchdogTarget(
            target_id=target_id,
            session_name=self._spec.name,
            session_class=SessionKindClass.NAMED_PERSISTENT,
            lifecycle_state=lc,
            pid=self._pid,
            busy=self._busy,
            turn_id=self._active_turn_id,
            turn_started_at=self._turn_started_at,
            last_activity_at=self._last_turn_activity_at,
            turn_timeout_seconds=self.turn_timeout_seconds,
            hard_abort_ceiling_seconds=self.hard_turn_timeout_seconds,
            steerable=steerable,
            steer_target=steer_target,
        )

    def telemetry(self, *, limit: int = 20) -> list[dict[str, Any]]:
        del limit
        return []

    def list_turns(self, *, limit: int = 20) -> list[dict[str, Any]]:
        return self._turns.list_turns(limit=limit)

    def get_turn(self, turn_id: str) -> dict[str, Any] | None:
        return self._turns.get(turn_id)

    def live_trace_snapshot(self) -> dict[str, Any]:
        snap = dict(self._last_live_trace)
        lc = self.lifecycle_state
        steerable, steer_target = compute_steerability(
            target_id=f"session:{self._spec.name}",
            enabled=self._spec.enabled,
            raw_state=self._state,
            lifecycle_state=lc,
        )
        snap["session_name"] = self._spec.name
        snap["status"] = "running" if self._busy else self._state
        snap["active_turn_id"] = self._active_turn_id if self._busy else None
        snap["lifecycle_state"] = lc.value
        snap["stall_reason"] = self._stall_reason
        snap["steerable"] = steerable
        snap["steer_target"] = steer_target
        snap["context_tokens"] = self._context_tokens
        snap["max_context_tokens"] = self._max_context_tokens
        snap["read_only"] = True
        return snap

    async def health(self) -> dict[str, Any]:
        res = await self._rpc_call("health", timeout_s=self._connect_timeout_s)
        return res

    async def refresh_status(self) -> dict[str, Any]:
        remote = await self._rpc_call("status", timeout_s=self._connect_timeout_s)
        self._apply_remote_status(remote)
        return self.status()

    async def start(self) -> None:
        """Non-fatal startup probe refreshing cached daemon state if the UDS socket is up."""
        try:
            await self.refresh_status()
        except Exception as exc:
            log.debug(
                "Remote session %s not reachable during gateway start (%s): %s",
                self._spec.name,
                self._socket_path,
                exc,
            )

    async def stop(self) -> None:
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        self._bg_tasks.clear()

    async def ensure_running(self) -> dict[str, Any]:
        remote = await self._rpc_call(
            "ensure_running", timeout_s=max(10.0, self._connect_timeout_s)
        )
        self._apply_remote_status(remote, reason="wake")
        return self.status()

    def _track_bg_task(self, task: asyncio.Task[Any]) -> None:
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    log.debug("%s remote background task failed: %s", self._spec.name, exc)

        task.add_done_callback(_done)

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

    async def _persist_turn_telemetry(
        self,
        *,
        call_id: str,
        parent_call_id: str | None,
        turn_id: str,
        status: TurnTelemetryStatus,
        started_at: datetime,
        finished_at: datetime | None = None,
        duration_ms: int | None = None,
        model: str | None = None,
        resolved_model: str | None = None,
        input_tokens: int = 0,
        cached_input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float | None = None,
        error_summary: str | None = None,
        sender: str | None = None,
    ) -> None:
        if self._db is None or not hasattr(self._db, "upsert_turn_telemetry"):
            return
        try:
            retention_days = getattr(getattr(self._cfg, "telemetry", None), "retention_days", 30)
            svc = TurnTelemetryService(
                self._db, event_bus=self._event_bus, retention_days=retention_days
            )
            await svc.upsert_turn(
                TurnTelemetryUpsertRequest(
                    call_id=call_id,
                    parent_call_id=sanitize_call_id(parent_call_id),
                    source=f"session:{self._spec.name}",
                    caller_type="session",
                    client_id="agy" if self._is_agy_backend else "mypai",
                    lane="cloud" if self._is_agy_backend else "local",
                    runner="headless-agy" if self._is_agy_backend else "omp-rpc",
                    model=model,
                    resolved_model=resolved_model or model,
                    session_id=self._session_id,
                    title=self._spec.name,
                    harness_call=f"mypai-agy-ops --session {self._spec.name}",
                    status=status,
                    input_tokens=input_tokens,
                    cached_input_tokens=cached_input_tokens,
                    output_tokens=output_tokens,
                    cost_usd=cost_usd,
                    duration_ms=duration_ms,
                    error_summary=(error_summary[:500] if error_summary else None),
                    metadata={"session": self._spec.name, "turn_id": turn_id, "sender": sender},
                    started_at=started_at,
                    finished_at=finished_at,
                )
            )
        except Exception:
            log.debug(
                "Failed to persist remote turn telemetry for %s",
                self._spec.name,
                exc_info=True,
            )

    async def _run_remote_prompt_turn(
        self,
        rec: SessionTurnRecord,
        *,
        message: str,
        parent_call_id: str | None,
        rpc_timeout_s: float,
    ) -> dict[str, Any]:
        call_id = new_call_id()
        started_at = datetime.now(timezone.utc)
        t0 = time.monotonic()
        self._active_turn_id = rec.turn_id
        self._linked_turn_ids = []
        self._turn_started_at = started_at
        self._last_turn_activity_at = started_at
        self._stall_reason = None
        self._busy = True
        self._active = True
        self._state = "active"
        self._publish_session_state(reason="turn_start")

        await self._persist_turn_telemetry(
            call_id=call_id,
            parent_call_id=parent_call_id,
            turn_id=rec.turn_id,
            status="running",
            started_at=started_at,
            sender=rec.sender,
        )

        try:
            remote_res = await self._rpc_call(
                "send_turn",
                {
                    "message": message,
                    "sender": rec.sender,
                    "parent_call_id": sanitize_call_id(parent_call_id),
                    "timeout_s": rpc_timeout_s,
                    "turn_id": rec.turn_id,
                },
                timeout_s=rpc_timeout_s + 5.0,
            )
        except Exception as exc:
            dur_ms = int(round(max(0.0, (time.monotonic() - t0) * 1000.0)))
            err_text = str(exc)
            self._busy = False
            self._active_turn_id = None
            self._turn_started_at = None
            self._publish_session_state(reason="error")
            self._turns.finish(rec.turn_id, status="error", text="", error=err_text)
            self._finish_linked_turns(status="error", text="", error=err_text)
            await self._persist_turn_telemetry(
                call_id=call_id,
                parent_call_id=parent_call_id,
                turn_id=rec.turn_id,
                status="error",
                started_at=started_at,
                finished_at=datetime.now(timezone.utc),
                duration_ms=dur_ms,
                error_summary=err_text,
                sender=rec.sender,
            )
            raise

        session_status = remote_res.get("session_status")
        if isinstance(session_status, dict):
            self._apply_remote_status(session_status, reason="turn_end")
        else:
            self._busy = False
            self._publish_session_state(reason="turn_end")

        norm_status = normalize_turn_status(str(remote_res.get("status") or "completed"))
        final_text = str(remote_res.get("text") or "")
        raw_err = remote_res.get("error")
        err_str = str(raw_err) if raw_err else None
        raw_dur = remote_res.get("duration_ms")
        dur_ms = (
            int(raw_dur)
            if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool)
            else int(round(max(0.0, (time.monotonic() - t0) * 1000.0)))
        )
        raw_usage = remote_res.get("usage")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        if remote_res.get("context_tokens") is not None:
            self._context_tokens = int(remote_res["context_tokens"])

        self._active_turn_id = None
        self._turn_started_at = None
        self._last_turn_activity_at = datetime.now(timezone.utc)
        self._turns.finish(rec.turn_id, status=norm_status, text=final_text, error=err_str)
        self._finish_linked_turns(status=norm_status, text=final_text, error=err_str)

        await self._persist_turn_telemetry(
            call_id=call_id,
            parent_call_id=parent_call_id,
            turn_id=rec.turn_id,
            status=_map_turn_status_to_telemetry(norm_status),
            started_at=started_at,
            finished_at=datetime.now(timezone.utc),
            duration_ms=dur_ms,
            model=remote_res.get("model"),
            resolved_model=remote_res.get("resolved_model"),
            input_tokens=int(usage.get("input_tokens") or 0),
            cached_input_tokens=int(usage.get("cached_input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            cost_usd=(
                float(remote_res["cost_usd"])
                if isinstance(remote_res.get("cost_usd"), (int, float))
                else None
            ),
            error_summary=err_str,
            sender=rec.sender,
        )
        return rec.to_dict(dispatched="prompt")

    async def send_message(
        self,
        message: str,
        *,
        mode: Literal["prompt", "steer", "follow_up"] = "prompt",
        wait_reply: bool = True,
        timeout_s: float = 120.0,
        sender: str | None = None,
        principal_verified: bool = False,
        parent_call_id: str | None = None,
    ) -> dict[str, Any]:
        """Dispatch a tracked prompt, mid-turn steer, or follow_up over UDS."""
        clean_sender = sanitize_peer_sender(sender)
        if mode in ("steer", "follow_up") and self._busy:
            res = await self._rpc_call(
                mode,
                {
                    "message": message,
                    "sender": clean_sender,
                    "principal_verified": principal_verified,
                    "parent_call_id": sanitize_call_id(parent_call_id),
                },
                timeout_s=min(float(timeout_s), 30.0),
            )
            if isinstance(res.get("session_status"), dict):
                self._apply_remote_status(res["session_status"])
            if res.get("dispatched"):
                rec = self._turns.create(self.name, mode=mode, sender=clean_sender)
                if self._active_turn_id is not None:
                    self._linked_turn_ids.append(rec.turn_id)
                out = rec.to_dict(dispatched=mode, include_partial=True)
                if isinstance(res.get("partial_text"), str):
                    out["partial_text"] = res["partial_text"]
                return out

        rec = self._turns.create(self.name, mode=mode, sender=clean_sender)
        rpc_timeout = max(float(timeout_s), self.hard_turn_timeout_seconds)
        task = asyncio.create_task(
            self._run_remote_prompt_turn(
                rec,
                message=message,
                parent_call_id=parent_call_id,
                rpc_timeout_s=rpc_timeout,
            ),
            name=f"{self.name}-remote-turn-{rec.turn_id}",
        )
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

    async def send_turn(
        self,
        message: str,
        *,
        wait_reply: bool = True,
        timeout_s: float = 120.0,
        sender: str | None = None,
        principal_verified: bool = False,
        parent_call_id: str | None = None,
    ) -> dict[str, Any]:
        """Convenience wrapper dispatching a prompt turn."""
        return await self.send_message(
            message,
            mode="prompt",
            wait_reply=wait_reply,
            timeout_s=timeout_s,
            sender=sender,
            principal_verified=principal_verified,
            parent_call_id=parent_call_id,
        )

    async def steer(
        self,
        message: str,
        *,
        sender: str | None = None,
        principal_verified: bool = False,
        parent_call_id: str | None = None,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Send a mid-turn steer message to the isolated daemon."""
        return await self.send_message(
            message,
            mode="steer",
            wait_reply=False,
            timeout_s=timeout_s,
            sender=sender,
            principal_verified=principal_verified,
            parent_call_id=parent_call_id,
        )

    async def follow_up(
        self,
        message: str,
        *,
        sender: str | None = None,
        principal_verified: bool = False,
        parent_call_id: str | None = None,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Queue a follow-up message on the isolated daemon."""
        return await self.send_message(
            message,
            mode="follow_up",
            wait_reply=False,
            timeout_s=timeout_s,
            sender=sender,
            principal_verified=principal_verified,
            parent_call_id=parent_call_id,
        )

    async def abort(self) -> bool:
        try:
            res = await self._rpc_call("abort", timeout_s=self._connect_timeout_s)
        except Exception:
            log.debug("Failed to send remote abort for %s", self._spec.name, exc_info=True)
            return False
        aborted = bool(res.get("aborted"))
        if aborted:
            self._stall_reason = None
            self._last_outcome = "aborted"
            self._publish_session_state(reason="abort")
        return aborted

    async def close_session(self, reason: str = "manual") -> dict[str, Any]:
        res = await self._rpc_call(
            "close",
            {"reason": reason},
            timeout_s=max(10.0, self._connect_timeout_s),
        )
        if isinstance(res.get("session_status"), dict):
            self._apply_remote_status(res["session_status"], reason=reason)
        else:
            self._active = False
            self._busy = False
            self._state = "idle"
            self._context_tokens = 0
            self._publish_session_state(reason=reason)
        return {
            "closed": bool(res.get("closed")),
            "name": self._spec.name,
            "reason": reason,
            "session_id": res.get("session_id"),
            "state": self._state,
        }

    async def reset_context(self, *, reason: str = "context_reset") -> dict[str, Any]:
        res = await self._rpc_call(
            "reset",
            {"reason": reason},
            timeout_s=max(10.0, self._connect_timeout_s),
        )
        if isinstance(res.get("session_status"), dict):
            self._apply_remote_status(res["session_status"], reason="reset")
        else:
            self._active = False
            self._busy = False
            self._state = "idle"
            self._context_tokens = 0
            self._active_caller = None
            self._context_reset_count += 1
            self._last_reset_reason = reason
            self._publish_session_state(reason="reset")
        return {
            "reset": True,
            "closed": bool(res.get("closed")),
            "name": self._spec.name,
            "reason": reason,
            "session_id": res.get("session_id"),
            "state": self._state,
        }

    async def reset(self, *, reason: str = "manual") -> dict[str, Any]:
        """Alias for ``reset_context`` matching daemon ``reset`` RPC method."""
        return await self.reset_context(reason=reason)


__all__ = ["RemoteSocketSession"]
