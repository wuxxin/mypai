"""Isolated non-private UDS JSON-RPC daemon hosting ``headless-agy`` for ``session:agy-ops``.

Runs inside the dedicated ``mypai-agy-ops.service`` systemd sandbox (ZERO ``mounts.private``,
``~/agent-private/lifeos`` kernel-unmounted) with strictly ``dbus-secrets.sock`` and
``token:peer`` (``MYPAI_GATEWAY_TOKEN``).

Pre-binds a ``0o600`` Unix domain socket before accepting connections (zero polling loops)
and serves newline-delimited JSON-RPC methods:
``send_turn``, ``steer``, ``follow_up``, ``abort``, ``reset``, ``close``,
``ensure_running``, ``status``, ``live_trace``, ``health``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import socket
import stat
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mypai.defaults import DEFAULT_SESSION_TURN_TIMEOUT_SECONDS, expand_env_path
from mypai.gateway.config import NamedSessionConfig, parse_idle_duration
from mypai.gateway.role_auth import is_reserved_principal_sender
from mypai.gateway.rpc_session_base import (
    DEFAULT_CLOSE_EOF_TIMEOUT_S,
    DEFAULT_CLOSE_TERM_TIMEOUT_S,
    DEFAULT_OPS_MAX_CONTEXT_TOKENS,
    SessionLiveTraceBuffer,
    build_agy_rpc_command,
    ensure_agy_namespace_safe,
    extract_thinking_delta,
    format_peer_envelope,
    is_lifeos_mounted_in_namespace,
    is_private_lifeos_path,
    normalize_turn_status,
    sanitize_agy_child_env,
    sanitize_peer_sender,
)
from mypai.gateway.telemetry import sanitize_call_id
from mypai.rpc.process import (
    RPC_STREAM_LIMIT_BYTES,
    OmpRpcTransport,
    extract_assistant_text,
    extract_text_delta,
    iso_utc,
)

log = logging.getLogger(__name__)

DEFAULT_AGY_OPS_SESSION_NAME = "agy-ops"
DEFAULT_AGY_OPS_UNLOAD_IDLE_S = 1800.0
DEFAULT_AGY_OPS_HARD_CEILING_S = 900.0


def default_agy_ops_socket_path() -> Path:
    """Return canonical ``$XDG_RUNTIME_DIR/mypai/agy-ops/agy-ops.sock`` path."""
    xdg = (os.environ.get("XDG_RUNTIME_DIR") or "").strip() or f"/run/user/{os.getuid()}"
    return Path(xdg) / "mypai" / "agy-ops" / "agy-ops.sock"


def default_agy_ops_cwd() -> Path:
    """Return default non-private workspace for ``mypai-agy-ops``."""
    preferred = Path.home() / "agent-shared" / "code" / "mypai"
    if preferred.is_dir():
        return preferred
    fallback = Path.home() / "agent-shared"
    if fallback.is_dir():
        return fallback
    return Path.home()


def prebind_unix_socket(
    socket_path: Path,
    *,
    mode: int = 0o600,
    backlog: int = 16,
) -> socket.socket:
    """Pre-bind and chmod a Unix stream socket BEFORE accepting any clients (zero chmod race)."""
    socket_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(socket_path.parent, 0o700)
    except OSError:
        pass

    if socket_path.exists() or socket_path.is_symlink():
        st = os.lstat(socket_path)
        if not stat.S_ISSOCK(st.st_mode):
            raise RuntimeError(f"Refusing to remove non-socket path: {socket_path}")
        socket_path.unlink()

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(str(socket_path))
        os.chmod(socket_path, mode)
        sock.listen(backlog)
        sock.setblocking(False)
    except BaseException:
        sock.close()
        raise
    return sock


class AgyOpsDaemon:
    """UDS NDJSON JSON-RPC server hosting one warm ``headless-agy`` session."""

    def __init__(
        self,
        socket_path: Path | str,
        *,
        session_name: str = DEFAULT_AGY_OPS_SESSION_NAME,
        cwd: Path | str | None = None,
        bin_name: str = "headless-agy",
        unload_on_idle: float | None = DEFAULT_AGY_OPS_UNLOAD_IDLE_S,
        turn_timeout_seconds: float = DEFAULT_SESSION_TURN_TIMEOUT_SECONDS,
        hard_turn_timeout_seconds: float = DEFAULT_AGY_OPS_HARD_CEILING_S,
        max_context_tokens: int | None = DEFAULT_OPS_MAX_CONTEXT_TOKENS,
        auto_reset_on_caller_change: bool = True,
        quiet: bool = True,
        extra_args: list[str] | None = None,
        cmd_override: list[str] | None = None,
    ) -> None:
        self._socket_path = expand_env_path(socket_path)
        resolved_cwd = expand_env_path(cwd) if cwd is not None else default_agy_ops_cwd()
        if is_private_lifeos_path(resolved_cwd):
            raise ValueError(
                f"mypai-agy-ops refuses private LifeOS working directory: {resolved_cwd}"
            )
        self._spec = NamedSessionConfig(
            name=session_name,
            kind="agent",
            enabled=True,
            start="on_demand",
            unload_on_idle=unload_on_idle,
            bin=bin_name,
            lane="cloud",
            cwd=resolved_cwd,
            peers_role="peer",
            quiet=quiet,
            extra_args=list(extra_args or []),
            turn_timeout_seconds=turn_timeout_seconds,
            hard_turn_timeout_seconds=hard_turn_timeout_seconds,
            max_context_tokens=max_context_tokens,
            auto_reset_on_caller_change=auto_reset_on_caller_change,
        )
        self._cmd_override = list(cmd_override) if cmd_override is not None else None

        self._transport = OmpRpcTransport(
            name=self._spec.name,
            on_frame=self._handle_frame,
            on_exit=self._handle_unexpected_exit,
        )
        self._lock = asyncio.Lock()
        self._server: asyncio.AbstractServer | None = None
        self._idle_handle: asyncio.TimerHandle | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()

        self._state: str = "idle"
        self._last_outcome: str = "idle"
        self._busy: bool = False
        self._session_id: str | None = None
        self._started_at: datetime | None = None
        self._last_activity_at: datetime | None = None
        self._turn_count: int = 0
        self._restart_count: int = 0
        self._context_tokens: int = 0
        self._active_caller: str | None = None
        self._context_reset_count: int = 0
        self._last_reset_reason: str | None = None

        self._rpc_seq: int = 0
        self._turn_done: asyncio.Future[dict[str, Any]] | None = None
        self._turn_req_id: str | None = None
        self._turn_text: str = ""
        self._turn_stream_chunks: list[str] = []
        self._turn_saw_activity: bool = False
        self._turn_aborted: bool = False
        self._turn_input_tokens: int = 0
        self._turn_cached_tokens: int = 0
        self._turn_output_tokens: int = 0
        self._turn_cost_usd: float | None = None
        self._turn_model: str | None = None
        self._turn_resolved_model: str | None = None

        self._live_trace = SessionLiveTraceBuffer()
        self._live_tool_starts: dict[str, float] = {}
        self._live_tool_names: dict[str, str] = {}
        self._live_tool_seq: int = 0

    @property
    def socket_path(self) -> Path:
        return self._socket_path

    @property
    def is_active(self) -> bool:
        return self._state == "active" and self._transport.is_running

    @property
    def is_busy(self) -> bool:
        return self._busy

    def _track_bg_task(self, task: asyncio.Task[Any]) -> None:
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    log.debug("agy-ops background task failed: %s", exc)

        task.add_done_callback(_done)

    def _cancel_idle_timer(self) -> None:
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None

    def _reset_idle_timer(self) -> None:
        self._cancel_idle_timer()
        timeout = self._spec.unload_on_idle
        if timeout is None or timeout <= 0 or not self.is_active:
            return
        loop = asyncio.get_running_loop()
        self._idle_handle = loop.call_later(timeout, self._on_idle_timer_fired)

    def _on_idle_timer_fired(self) -> None:
        self._idle_handle = None
        if self.is_active and not self._busy:
            log.info("%s idle timeout reached; closing warm child via EOF", self._spec.name)
            task = asyncio.create_task(
                self.close_session(reason="idle"),
                name=f"{self._spec.name}-idle-close",
            )
            self._track_bg_task(task)

    def _touch_activity(self) -> None:
        self._last_activity_at = datetime.now(timezone.utc)

    def _settle_turn_future(self, payload: dict[str, Any]) -> None:
        if self._turn_done is not None and not self._turn_done.done():
            self._turn_done.set_result(payload)

    def _observe_usage(self, frame: dict[str, Any]) -> None:
        ftype = frame.get("type")
        usage: dict[str, Any] | None = None
        msg: dict[str, Any] | None = None
        if ftype == "message_end":
            raw_msg = frame.get("message")
            if isinstance(raw_msg, dict) and raw_msg.get("role") == "assistant":
                msg = raw_msg
                if isinstance(raw_msg.get("usage"), dict):
                    usage = raw_msg["usage"]
        elif ftype in ("assistant", "result"):
            raw_msg = frame.get("message")
            if isinstance(raw_msg, dict):
                msg = raw_msg
                if isinstance(raw_msg.get("usage"), dict):
                    usage = raw_msg["usage"]
            if usage is None and isinstance(frame.get("usage"), dict):
                usage = frame["usage"]

        if msg is not None:
            raw_model = msg.get("model") or frame.get("model")
            if isinstance(raw_model, str) and raw_model.strip():
                self._turn_model = raw_model.strip()
            raw_resolved = msg.get("resolvedModel") or msg.get("resolved_model") or raw_model
            if isinstance(raw_resolved, str) and raw_resolved.strip():
                self._turn_resolved_model = raw_resolved.strip()

        if usage is None:
            return

        inp = int(usage.get("input") or usage.get("inputTokens") or usage.get("input_tokens") or 0)
        cache_read = int(
            usage.get("cacheRead")
            or usage.get("cachedInputTokens")
            or usage.get("cache_read_input_tokens")
            or 0
        )
        cache_write = int(usage.get("cacheWrite") or usage.get("cache_creation_input_tokens") or 0)
        out = int(
            usage.get("output") or usage.get("outputTokens") or usage.get("output_tokens") or 0
        )
        explicit_ctx = usage.get("contextTokens") or usage.get("context_tokens")
        if isinstance(explicit_ctx, (int, float)) and not isinstance(explicit_ctx, bool):
            step_ctx = max(0, int(explicit_ctx))
        else:
            step_ctx = max(0, inp) + max(0, cache_read) + max(0, cache_write) + max(0, out)
        if step_ctx > 0:
            self._context_tokens = step_ctx

        self._turn_input_tokens += max(0, inp) + max(0, cache_read) + max(0, cache_write)
        self._turn_cached_tokens += max(0, cache_read)
        self._turn_output_tokens += max(0, out)

        raw_cost = usage.get("cost")
        cost_val: float | None = None
        if isinstance(raw_cost, dict):
            total = raw_cost.get("total")
            if isinstance(total, (int, float)) and not isinstance(total, bool):
                cost_val = float(total)
        elif isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
            cost_val = float(raw_cost)
        elif isinstance(usage.get("costUsd"), (int, float)):
            cost_val = float(usage["costUsd"])
        elif isinstance(usage.get("cost_usd"), (int, float)):
            cost_val = float(usage["cost_usd"])
        elif isinstance(frame.get("total_cost_usd"), (int, float)):
            cost_val = float(frame["total_cost_usd"])
        if cost_val is not None and cost_val >= 0.0:
            self._turn_cost_usd = round((self._turn_cost_usd or 0.0) + cost_val, 8)

    def _observe_live_trace(self, frame: dict[str, Any]) -> None:
        ftype = frame.get("type")
        if ftype == "message_update":
            thinking = extract_thinking_delta(frame)
            if thinking:
                self._live_trace.record_thinking(thinking)
            return
        if ftype == "tool_execution_start":
            tool_name = str(frame.get("toolName") or "").strip()
            if not tool_name:
                return
            tool_id = str(frame.get("toolCallId") or "").strip()
            if not tool_id:
                self._live_tool_seq += 1
                tool_id = f"tool-{self._live_tool_seq}"
            self._live_tool_starts[tool_id] = time.monotonic()
            self._live_tool_names[tool_id] = tool_name
            self._live_trace.record_tool_start(
                tool_id=tool_id,
                tool_name=tool_name,
                raw_args=frame.get("args"),
            )
            return
        if ftype == "tool_execution_update":
            tool_id = str(frame.get("toolCallId") or "").strip()
            tool_name = str(
                frame.get("toolName") or self._live_tool_names.get(tool_id) or ""
            ).strip()
            if tool_name:
                self._live_trace.record_tool_update(
                    tool_id=tool_id or tool_name,
                    tool_name=tool_name,
                    raw_partial=frame.get("partialResult"),
                )
            return
        if ftype == "tool_execution_end":
            tool_id = str(frame.get("toolCallId") or "").strip()
            tool_name = str(
                frame.get("toolName") or self._live_tool_names.pop(tool_id, "") or ""
            ).strip()
            if tool_id:
                self._live_tool_names.pop(tool_id, None)
            started_mono = self._live_tool_starts.pop(tool_id, None) if tool_id else None
            duration_ms = (
                int(round(max(0.0, (time.monotonic() - started_mono) * 1000.0)))
                if started_mono is not None
                else None
            )
            if tool_name:
                self._live_trace.record_tool_end(
                    tool_id=tool_id or tool_name,
                    tool_name=tool_name,
                    raw_result=frame.get("result"),
                    is_error=bool(frame.get("isError")),
                    duration_ms=duration_ms,
                )

    def _handle_frame(self, frame: dict[str, Any]) -> None:
        self._observe_usage(frame)
        self._observe_live_trace(frame)
        ftype = frame.get("type")
        if ftype in (
            "agent_start",
            "message_start",
            "message_update",
            "tool_execution_start",
            "tool_execution_update",
            "tool_execution_end",
            "stream_event",
            "assistant",
        ):
            self._busy = True
            self._turn_saw_activity = True
            self._touch_activity()
            if ftype == "message_update":
                delta = extract_text_delta(frame)
                if delta:
                    self._turn_stream_chunks.append(delta)
                    self._turn_text = "".join(self._turn_stream_chunks)
            elif ftype in ("assistant", "stream_event"):
                msg = frame.get("message")
                text = (
                    extract_assistant_text(msg.get("content"))
                    if isinstance(msg, dict) and msg.get("role") == "assistant"
                    else ""
                )
                if not text and isinstance(frame.get("text"), str):
                    text = frame["text"]
                if not text and isinstance(frame.get("delta"), str):
                    self._turn_stream_chunks.append(frame["delta"])
                    text = "".join(self._turn_stream_chunks)
                if text:
                    self._turn_text = text
        elif ftype == "message_end":
            self._turn_saw_activity = True
            self._touch_activity()
            msg = frame.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                text = extract_assistant_text(msg.get("content"))
                if text:
                    self._turn_text = text
        elif ftype == "aborted":
            self._busy = False
            self._touch_activity()
            self._reset_idle_timer()
            self._settle_turn_future({"status": "aborted", "text": self._turn_text})
        elif ftype == "result":
            self._busy = False
            self._touch_activity()
            self._reset_idle_timer()
            result_text = str(frame.get("result") or self._turn_text or "")
            if result_text:
                self._turn_text = result_text
            is_err = bool(frame.get("is_error") or frame.get("error"))
            raw_err = frame.get("error")
            err = str(raw_err.get("message") or raw_err) if isinstance(raw_err, dict) else raw_err
            self._settle_turn_future(
                {
                    "status": "error"
                    if is_err
                    else ("aborted" if self._turn_aborted else "completed"),
                    "text": self._turn_text,
                    "error": err,
                }
            )
        elif ftype == "prompt_result":
            req_id = frame.get("id")
            if self._turn_req_id and req_id and req_id != self._turn_req_id:
                return
            self._busy = False
            self._touch_activity()
            self._reset_idle_timer()
            raw_err = frame.get("error")
            err = str(raw_err.get("message") or raw_err) if isinstance(raw_err, dict) else raw_err
            raw_status = str(frame.get("status") or "completed").lower()
            if self._turn_aborted and raw_status != "error":
                raw_status = "aborted"
            self._settle_turn_future(
                {
                    "status": raw_status,
                    "text": self._turn_text,
                    "error": err,
                }
            )
        elif (
            ftype == "agent_end"
            and frame.get("isTerminal") is not False
            and self._turn_saw_activity
        ):
            self._busy = False
            self._touch_activity()
            self._reset_idle_timer()
            self._settle_turn_future(
                {
                    "status": "aborted" if self._turn_aborted else "completed",
                    "text": self._turn_text,
                }
            )
        elif ftype == "response" and frame.get("success") is False:
            req_id = frame.get("id")
            if self._turn_req_id and req_id == self._turn_req_id:
                self._busy = False
                self._settle_turn_future(
                    {
                        "status": "error",
                        "text": self._turn_text,
                        "error": str(frame.get("error") or "RPC error"),
                    }
                )

    def _handle_unexpected_exit(self, rc: int | None, _reader_error: str | None) -> None:
        prev_state = self._state
        if prev_state in ("active", "waking", "retaining"):
            log.warning(
                "%s child exited unexpectedly during %s (rc=%s); resetting to idle",
                self._spec.name,
                prev_state,
                rc,
            )
        self._cancel_idle_timer()
        self._state = "idle"
        self._last_outcome = "crashed"
        self._busy = False
        self._session_id = None
        self._started_at = None
        self._context_tokens = 0
        self._active_caller = None
        self._settle_turn_future(
            {
                "status": "exited",
                "text": self._turn_text,
                "returncode": rc,
                "error": f"Session exited unexpectedly (rc={rc})",
            }
        )

    def health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "service": "mypai-agy-ops",
            "session": self._spec.name,
            "daemon_pid": os.getpid(),
            "socket_path": str(self._socket_path),
            "state": self._state,
            "active": self.is_active,
            "busy": self._busy,
            "lifeos_mounted": is_lifeos_mounted_in_namespace(),
        }

    def status(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        uptime_s: float | None = None
        idle_remaining_s: float | None = None
        if self._started_at is not None and self.is_active:
            uptime_s = round((now - self._started_at).total_seconds(), 1)
        if (
            self._last_activity_at is not None
            and self.is_active
            and self._spec.unload_on_idle is not None
        ):
            elapsed = (now - self._last_activity_at).total_seconds()
            idle_remaining_s = round(max(0.0, self._spec.unload_on_idle - elapsed), 1)
        return {
            "name": self._spec.name,
            "kind": self._spec.kind,
            "enabled": True,
            "start": self._spec.start,
            "unload_on_idle": self._spec.unload_on_idle,
            "peers_role": self._spec.peers_role,
            "approver": self._spec.approver,
            "restart_on_crash": self._spec.should_restart_on_crash,
            "restart_count": self._restart_count,
            "state": self._state,
            "lifecycle": self._last_outcome,
            "active": self.is_active,
            "busy": self._busy,
            "backend": "headless-agy",
            "lane": "cloud",
            "cwd": str(self._spec.cwd),
            "session_id": self._session_id,
            "session_title": self._spec.name,
            "pid": self._transport.pid,
            "daemon_pid": os.getpid(),
            "socket_path": str(self._socket_path),
            "turn_count": self._turn_count,
            "started_at": iso_utc(self._started_at),
            "last_activity_at": iso_utc(self._last_activity_at),
            "uptime_s": uptime_s,
            "idle_remaining_s": idle_remaining_s,
            "context_tokens": self._context_tokens,
            "max_context_tokens": self._spec.max_context_tokens,
            "active_caller": self._active_caller,
            "context_reset_count": self._context_reset_count,
            "last_reset_reason": self._last_reset_reason,
        }

    def live_trace_snapshot(self) -> dict[str, Any]:
        status_override = "running" if self._busy else self._state
        return self._live_trace.snapshot(self._spec.name, status_override=status_override)

    async def _ensure_awake_locked(self, *, parent_call_id: str | None = None) -> bool:
        """Spawn the isolated ``headless-agy`` child if currently idle (caller holds _lock)."""
        ensure_agy_namespace_safe(self._spec.name)
        if is_private_lifeos_path(self._spec.cwd):
            raise ValueError(
                f"Cloud agy session {self._spec.name!r} refused private cwd: {self._spec.cwd}"
            )
        if self.is_active:
            return False

        self._state = "waking"
        self._last_outcome = "waking"

        sid = str(uuid.uuid4())
        cmd = (
            list(self._cmd_override)
            if self._cmd_override is not None
            else build_agy_rpc_command(self._spec, sid)
        )
        env = sanitize_agy_child_env(dict(os.environ), session_name=self._spec.name)
        env["MYPAI_SESSION_ID"] = sid
        env["MYPAI_PRINCIPAL_SOURCE"] = self._spec.name
        env["MYPAI_PRINCIPAL_MODE"] = "headless"
        if self._spec.quiet:
            env["OMP_VOICE"] = "0"
        clean_parent = sanitize_call_id(parent_call_id)
        if clean_parent:
            env["MYPAI_PARENT_CALL_ID"] = clean_parent

        cwd_str = str(self._spec.cwd) if self._spec.cwd.is_dir() else str(default_agy_ops_cwd())
        log.info("Waking isolated %s session=%s via %s", self._spec.name, sid, cmd[0])
        try:
            proc = await self._transport.start(
                cmd,
                cwd=cwd_str,
                env=env,
                headless_notifications=False,
            )
            self._session_id = sid
            self._started_at = datetime.now(timezone.utc)
            self._last_activity_at = self._started_at
            self._turn_count = 0
            self._context_tokens = 0

            await self._transport.wait_ready(timeout=2.0)
            if proc.returncode is not None or self._transport.proc is not proc:
                raise RuntimeError(
                    f"Isolated session {self._spec.name!r} exited during startup "
                    f"(rc={proc.returncode})"
                )
            self._state = "active"
            self._last_outcome = "active"
            self._reset_idle_timer()
            return True
        except BaseException:
            await self._transport.terminate(term_timeout=3.0)
            self._session_id = None
            self._started_at = None
            self._last_activity_at = None
            self._busy = False
            self._turn_count = 0
            self._state = "idle"
            self._last_outcome = "crashed"
            raise

    async def ensure_running(self) -> dict[str, Any]:
        async with self._lock:
            await self._ensure_awake_locked()
            return self.status()

    async def _shutdown_child_locked(self, *, reason: str) -> str | None:
        self._cancel_idle_timer()
        sid = self._session_id
        if not self._transport.is_running and self._transport.proc is None:
            self._state = "idle"
            self._last_outcome = "idle" if reason == "idle" else "stopped"
            return None

        self._state = "retaining"
        self._last_outcome = "retaining"
        eof_t = 3.0 if reason == "shutdown" else DEFAULT_CLOSE_EOF_TIMEOUT_S
        term_t = 1.5 if reason == "shutdown" else DEFAULT_CLOSE_TERM_TIMEOUT_S
        try:
            await self._transport.shutdown_eof(eof_timeout=eof_t, term_timeout=term_t)
        finally:
            self._session_id = None
            self._started_at = None
            self._last_activity_at = None
            self._busy = False
            self._turn_count = 0
            self._context_tokens = 0
            self._active_caller = None
            self._live_trace.clear()
            self._state = "idle"
            self._last_outcome = "idle" if reason == "idle" else "stopped"
        return sid

    async def _maybe_auto_reset_locked(self, caller_id: str | None) -> str | None:
        if not self.is_active:
            return None
        reset_reason: str | None = None
        if (
            self._spec.auto_reset_on_caller_change
            and self._active_caller is not None
            and caller_id is not None
            and caller_id != self._active_caller
        ):
            reset_reason = f"caller_switch:{self._active_caller}->{caller_id}"
        elif (
            self._spec.max_context_tokens is not None
            and self._spec.max_context_tokens > 0
            and self._context_tokens > self._spec.max_context_tokens
        ):
            reset_reason = (
                f"max_context_tokens:{self._context_tokens}>{self._spec.max_context_tokens}"
            )
        if reset_reason is None:
            return None

        log.info("Auto-resetting isolated %s (%s)", self._spec.name, reset_reason)
        await self._shutdown_child_locked(reason="auto-reset")
        self._context_reset_count += 1
        self._last_reset_reason = reset_reason
        return reset_reason

    async def send_turn(
        self,
        message: str,
        *,
        sender: str | None = None,
        parent_call_id: str | None = None,
        timeout_s: float | None = None,
        turn_id: str | None = None,
    ) -> dict[str, Any]:
        """Run one serialized prompt turn against the isolated ``headless-agy`` child."""
        ensure_agy_namespace_safe(self._spec.name)
        clean_sender = sanitize_peer_sender(sender)
        wire_message = format_peer_envelope(message, clean_sender)
        clean_parent = sanitize_call_id(parent_call_id)
        effective_timeout = (
            float(timeout_s)
            if timeout_s is not None and float(timeout_s) > 0
            else float(
                self._spec.hard_turn_timeout_seconds
                or self._spec.turn_timeout_seconds
                or DEFAULT_AGY_OPS_HARD_CEILING_S
            )
        )

        async with self._lock:
            self._cancel_idle_timer()
            await self._maybe_auto_reset_locked(clean_sender)
            await self._ensure_awake_locked(parent_call_id=clean_parent)

            self._active_caller = clean_sender
            self._rpc_seq += 1
            req_id = f"req-{self._rpc_seq}"
            self._turn_req_id = req_id
            self._turn_text = ""
            self._turn_stream_chunks = []
            self._turn_saw_activity = False
            self._turn_aborted = False
            self._turn_input_tokens = 0
            self._turn_cached_tokens = 0
            self._turn_output_tokens = 0
            self._turn_cost_usd = None
            self._turn_model = None
            self._turn_resolved_model = None
            self._busy = True
            self._touch_activity()
            self._live_tool_starts.clear()
            self._live_tool_names.clear()
            self._live_trace.begin_turn(turn_id or req_id)

            done_fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
            self._turn_done = done_fut
            t0 = time.monotonic()

            payload: dict[str, Any] = {
                "id": req_id,
                "type": "prompt",
                "message": wire_message,
            }
            if clean_parent:
                payload["parent_call_id"] = clean_parent

            try:
                await self._transport.send_json(payload)
                try:
                    done = await asyncio.wait_for(
                        asyncio.shield(done_fut), timeout=effective_timeout
                    )
                except TimeoutError:
                    await self.abort()
                    if not done_fut.done():
                        try:
                            await asyncio.wait_for(asyncio.shield(done_fut), timeout=1.5)
                        except TimeoutError:
                            await self._shutdown_child_locked(reason="timeout")
                    done = {
                        "status": "error",
                        "text": self._turn_text,
                        "error": f"Turn timed out after {effective_timeout:.1f}s",
                    }
            finally:
                dur_ms = int(round(max(0.0, (time.monotonic() - t0) * 1000.0)))
                self._turn_done = None
                self._turn_req_id = None
                self._busy = False
                if self.is_active:
                    self._reset_idle_timer()

            norm_status = normalize_turn_status(str(done.get("status") or "completed"))
            final_text = str(done.get("text") or self._turn_text or "")
            raw_err = done.get("error")
            err_str = str(raw_err) if raw_err else None
            if norm_status != "exited":
                self._turn_count += 1
                self._touch_activity()
            self._live_trace.finish_turn(norm_status, duration_ms=dur_ms)

            return {
                "turn_id": turn_id,
                "status": norm_status,
                "text": final_text,
                "error": err_str,
                "duration_ms": dur_ms,
                "session_id": self._session_id,
                "parent_call_id": clean_parent,
                "context_tokens": self._context_tokens,
                "model": self._turn_model,
                "resolved_model": self._turn_resolved_model or self._turn_model,
                "cost_usd": self._turn_cost_usd,
                "usage": {
                    "input_tokens": self._turn_input_tokens,
                    "cached_input_tokens": self._turn_cached_tokens,
                    "output_tokens": self._turn_output_tokens,
                },
                "session_status": self.status(),
            }

    async def _send_mid_turn_control(
        self,
        kind: str,
        message: str,
        *,
        sender: str | None = None,
        principal_verified: bool = False,
        parent_call_id: str | None = None,
    ) -> dict[str, Any]:
        ensure_agy_namespace_safe(self._spec.name)
        clean_sender = sanitize_peer_sender(sender)
        same_or_principal = (
            not self._spec.auto_reset_on_caller_change
            or clean_sender is None
            or self._active_caller is None
            or clean_sender == self._active_caller
            or (principal_verified and is_reserved_principal_sender(clean_sender))
        )
        if not self.is_active or not self._busy:
            return {"dispatched": False, "reason": "not_busy", "status": self._state}
        if not same_or_principal:
            raise PermissionError(
                f"Caller {clean_sender!r} cannot {kind} active turn owned by {self._active_caller!r}"
            )
        wire_message = format_peer_envelope(message, clean_sender)
        payload: dict[str, Any] = {"type": kind, "message": wire_message}
        clean_parent = sanitize_call_id(parent_call_id)
        if clean_parent:
            payload["parent_call_id"] = clean_parent
        await self._transport.send_json(payload)
        self._touch_activity()
        return {
            "dispatched": True,
            "mode": kind,
            "status": "running",
            "partial_text": self._turn_text,
            "session_status": self.status(),
        }

    async def steer(
        self,
        message: str,
        *,
        sender: str | None = None,
        principal_verified: bool = False,
        parent_call_id: str | None = None,
    ) -> dict[str, Any]:
        return await self._send_mid_turn_control(
            "steer",
            message,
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
    ) -> dict[str, Any]:
        return await self._send_mid_turn_control(
            "follow_up",
            message,
            sender=sender,
            principal_verified=principal_verified,
            parent_call_id=parent_call_id,
        )

    async def abort(self) -> dict[str, Any]:
        if not self.is_active or not self._busy:
            return {"aborted": False, "state": self._state}
        self._turn_aborted = True
        self._last_outcome = "aborted"
        try:
            await self._transport.send_json({"type": "abort"})
            return {"aborted": True, "state": self._state}
        except Exception:
            log.debug("Failed to send abort to isolated %s", self._spec.name, exc_info=True)
            return {"aborted": False, "state": self._state}

    async def close_session(self, *, reason: str = "manual") -> dict[str, Any]:
        if self._busy and self._turn_done is not None and not self._turn_done.done():
            await self.abort()
            try:
                await asyncio.wait_for(asyncio.shield(self._turn_done), timeout=1.5)
            except TimeoutError:
                self._settle_turn_future(
                    {
                        "status": "aborted",
                        "text": self._turn_text,
                        "error": f"Closed ({reason})",
                    }
                )
        async with self._lock:
            sid = await self._shutdown_child_locked(reason=reason)
            return {
                "closed": sid is not None,
                "name": self._spec.name,
                "reason": reason,
                "session_id": sid,
                "state": self._state,
                "session_status": self.status(),
            }

    async def reset(self, *, reason: str = "manual") -> dict[str, Any]:
        res = await self.close_session(reason=reason)
        self._context_reset_count += 1
        self._last_reset_reason = reason
        return {"reset": True, **res}

    async def dispatch_rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "health":
            return self.health()
        if method == "status":
            return self.status()
        if method == "live_trace":
            return self.live_trace_snapshot()
        if method == "ensure_running":
            return await self.ensure_running()
        if method == "send_turn":
            msg = str(params.get("message") or "")
            if not msg.strip():
                raise ValueError("send_turn requires non-empty 'message'")
            return await self.send_turn(
                msg,
                sender=params.get("sender"),
                parent_call_id=params.get("parent_call_id"),
                timeout_s=params.get("timeout_s"),
                turn_id=params.get("turn_id"),
            )
        if method == "steer":
            msg = str(params.get("message") or "")
            if not msg.strip():
                raise ValueError("steer requires non-empty 'message'")
            return await self.steer(
                msg,
                sender=params.get("sender"),
                principal_verified=bool(params.get("principal_verified", False)),
                parent_call_id=params.get("parent_call_id"),
            )
        if method == "follow_up":
            msg = str(params.get("message") or "")
            if not msg.strip():
                raise ValueError("follow_up requires non-empty 'message'")
            return await self.follow_up(
                msg,
                sender=params.get("sender"),
                principal_verified=bool(params.get("principal_verified", False)),
                parent_call_id=params.get("parent_call_id"),
            )
        if method == "abort":
            return await self.abort()
        if method == "reset":
            return await self.reset(reason=str(params.get("reason") or "manual"))
        if method == "close":
            return await self.close_session(reason=str(params.get("reason") or "manual"))
        raise KeyError(f"Unknown RPC method: {method!r}")

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            while True:
                raw_line = await reader.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                req_id: Any = None
                try:
                    req = json.loads(line)
                    if not isinstance(req, dict):
                        raise ValueError("JSON-RPC request must be a JSON object")
                    req_id = req.get("id")
                    method = str(req.get("method") or "").strip()
                    raw_params = req.get("params")
                    params = raw_params if isinstance(raw_params, dict) else {}
                    result = await self.dispatch_rpc(method, params)
                    resp: dict[str, Any] = {"id": req_id, "ok": True, "result": result}
                except KeyError as exc:
                    resp = {
                        "id": req_id,
                        "ok": False,
                        "error": {"code": "method_not_found", "message": str(exc)},
                    }
                except PermissionError as exc:
                    resp = {
                        "id": req_id,
                        "ok": False,
                        "error": {"code": "permission_denied", "message": str(exc)},
                    }
                except ValueError as exc:
                    resp = {
                        "id": req_id,
                        "ok": False,
                        "error": {"code": "invalid_params", "message": str(exc)},
                    }
                except Exception as exc:
                    log.warning("agy-ops RPC error: %s", exc, exc_info=True)
                    resp = {
                        "id": req_id,
                        "ok": False,
                        "error": {"code": "runtime_error", "message": str(exc)},
                    }
                writer.write((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                await writer.drain()
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def start(self) -> None:
        """Pre-bind 0o600 UDS socket and start serving NDJSON JSON-RPC."""
        if self._server is not None:
            return
        sock = prebind_unix_socket(self._socket_path, mode=0o600)
        try:
            self._server = await asyncio.start_unix_server(
                self._handle_client,
                sock=sock,
                limit=RPC_STREAM_LIMIT_BYTES,
            )
        except BaseException:
            sock.close()
            raise
        log.info("mypai-agy-ops listening on %s (mode 0600)", self._socket_path)

    async def stop(self) -> None:
        """Stop UDS server, EOF-close any warm child, cancel tasks, and unlink socket."""
        self._cancel_idle_timer()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        await self.close_session(reason="shutdown")
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        self._bg_tasks.clear()
        try:
            if self._socket_path.exists() or self._socket_path.is_symlink():
                st = os.lstat(self._socket_path)
                if stat.S_ISSOCK(st.st_mode):
                    self._socket_path.unlink(missing_ok=True)
        except OSError:
            pass


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="mypai-agy-ops",
        description="Isolated non-private UDS JSON-RPC daemon for session:agy-ops",
    )
    parser.add_argument(
        "--socket",
        default=str(default_agy_ops_socket_path()),
        help="Unix domain socket path (pre-bound with mode 0600)",
    )
    parser.add_argument(
        "--session-name",
        default=DEFAULT_AGY_OPS_SESSION_NAME,
        help="Named session identifier (default: agy-ops)",
    )
    parser.add_argument(
        "--cwd",
        default=str(default_agy_ops_cwd()),
        help="Non-private working directory for headless-agy",
    )
    parser.add_argument(
        "--bin",
        default="headless-agy",
        help="Underlying cloud harness binary (default: headless-agy)",
    )
    parser.add_argument(
        "--unload-on-idle",
        default=str(int(DEFAULT_AGY_OPS_UNLOAD_IDLE_S)),
        help="Idle unload duration in seconds or 'never' (default: 1800)",
    )
    parser.add_argument(
        "--max-context-tokens",
        type=int,
        default=DEFAULT_OPS_MAX_CONTEXT_TOKENS,
        help="Auto-reset context threshold in tokens (0 to disable)",
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("MYPAI_LOG_LEVEL", "INFO"),
        help="Logging level (default: INFO)",
    )
    return parser.parse_args(argv)


async def _serve_forever(daemon: AgyOpsDaemon) -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _request_stop() -> None:
        stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _request_stop)
        except NotImplementedError:
            pass

    await daemon.start()
    try:
        await stop_event.wait()
    finally:
        await daemon.stop()


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    if is_lifeos_mounted_in_namespace():
        log.error(
            "Refusing to start mypai-agy-ops: ~/agent-private/lifeos is mounted in this namespace"
        )
        return 1

    unload_idle = parse_idle_duration(args.unload_on_idle)
    max_ctx = args.max_context_tokens if args.max_context_tokens > 0 else None
    daemon = AgyOpsDaemon(
        socket_path=args.socket,
        session_name=args.session_name,
        cwd=args.cwd,
        bin_name=args.bin,
        unload_on_idle=unload_idle,
        max_context_tokens=max_ctx,
    )
    try:
        asyncio.run(_serve_forever(daemon))
    except KeyboardInterrupt:
        pass
    return 0


__all__ = [
    "DEFAULT_AGY_OPS_HARD_CEILING_S",
    "DEFAULT_AGY_OPS_SESSION_NAME",
    "DEFAULT_AGY_OPS_UNLOAD_IDLE_S",
    "AgyOpsDaemon",
    "default_agy_ops_cwd",
    "default_agy_ops_socket_path",
    "main",
    "prebind_unix_socket",
]
