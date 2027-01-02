"""Gateway-managed named RPC sessions (principal-chat, lifeos-ops, etc.)."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal, Protocol

from mypai.gateway.backends import ChatController
from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.config import GatewayConfig, NamedSessionConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.form_bridge import build_ui_cancel_response
from mypai.gateway.role_auth import is_reserved_principal_sender
from mypai.gateway.rpc_session_base import (
    DEFAULT_MAX_TRACKED_TURNS,
    GATEWAY_ROUTER_CLIENT_ID,
    BaseRpcSession,
    SessionTurnRecord,
    SessionTurnTracker,
    TurnMode,
    TurnStatus,
    bind_router_client_id,
    ensure_agy_namespace_safe,
    format_peer_envelope,
    is_agy_backend,
    normalize_turn_status,
    sanitize_peer_sender,
)
from mypai.gateway.watchdog import (
    SessionKindClass,
    SessionLifecycleState,
    SessionStallWatchdog,
    WatchdogActionResult,
    WatchdogConfig,
    WatchdogTarget,
    enrich_session_status,
)
from mypai.rpc.process import RPC_UNHANDLED_DIALOG_METHODS

if TYPE_CHECKING:
    from mypai.gateway.attachments import AttachmentStore
    from mypai.gateway.events import UiEventBus
    from mypai.gateway.gateway_llm import GatewayLlmRunner
    from mypai.gateway.informs import InformService
    from mypai.gateway.presence import PrincipalPresenceState

log = logging.getLogger(__name__)

_bind_router_client_id = bind_router_client_id

__all__ = [
    "DEFAULT_MAX_TRACKED_TURNS",
    "GATEWAY_ROUTER_CLIENT_ID",
    "DisabledSessionEntry",
    "ManagedAgentSession",
    "ManagedSession",
    "NamedSessionManager",
    "SessionDisabledError",
    "SessionTurnRecord",
    "SessionTurnTracker",
    "TurnMode",
    "TurnStatus",
    "format_peer_envelope",
    "normalize_turn_status",
    "sanitize_peer_sender",
]


class SessionDisabledError(RuntimeError):
    """Raised when a caller attempts to start or message a session configured with enabled=false."""


class ManagedSession(Protocol):
    """Uniform lifecycle interface for every gateway-managed named session."""

    @property
    def name(self) -> str: ...

    @property
    def session_config(self) -> NamedSessionConfig: ...

    @property
    def is_active(self) -> bool: ...

    def status(self) -> dict[str, Any]: ...

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def ensure_running(self) -> dict[str, Any]: ...

    async def send_message(
        self,
        message: str,
        *,
        mode: Literal["prompt", "steer", "follow_up"] = "prompt",
        wait_reply: bool = True,
        timeout_s: float = 120.0,
        sender: str | None = None,
        principal_verified: bool = False,
    ) -> dict[str, Any]: ...

    def list_turns(self, *, limit: int = 20) -> list[dict[str, Any]]: ...

    def get_turn(self, turn_id: str) -> dict[str, Any] | None: ...

    def live_trace_snapshot(self) -> dict[str, Any]: ...

    async def abort(self) -> bool: ...

    def record_restart(self) -> None: ...

    async def close_session(self, reason: str = "manual") -> dict[str, Any]: ...


class DisabledSessionEntry:
    """Placeholder entry for a configured named session with enabled=false."""

    def __init__(self, spec: NamedSessionConfig) -> None:
        self._spec = spec

    @property
    def name(self) -> str:
        return self._spec.name

    @property
    def session_config(self) -> NamedSessionConfig:
        return self._spec

    @property
    def is_active(self) -> bool:
        return False

    def status(self) -> dict[str, Any]:
        is_agy = is_agy_backend(self._spec)
        return {
            "name": self._spec.name,
            "kind": self._spec.kind,
            "enabled": False,
            "start": self._spec.start,
            "unload_on_idle": self._spec.unload_on_idle,
            "peers_role": self._spec.peers_role,
            "approver": self._spec.approver,
            "restart_on_crash": self._spec.should_restart_on_crash,
            "restart_count": 0,
            "state": "disabled",
            "lifecycle": "disabled",
            "lifecycle_state": SessionLifecycleState.STANDBY.value,
            "stall_reason": None,
            "context_tokens": 0,
            "max_context_tokens": None,
            "idle_standby_remaining_seconds": None,
            "steerable": False,
            "steer_target": None,
            "backend": "headless-agy" if is_agy else "omp-rpc",
            "lane": "cloud" if is_agy else "local",
            "active": False,
            "busy": False,
            "cwd": str(self._spec.cwd),
            "session_id": None,
            "pid": None,
            "turn_count": 0,
            "started_at": None,
            "last_activity_at": None,
            "uptime_s": None,
            "idle_remaining_s": None,
        }

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def ensure_running(self) -> dict[str, Any]:
        raise SessionDisabledError(f"Session {self._spec.name!r} is disabled")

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
        del principal_verified, parent_call_id
        raise SessionDisabledError(f"Session {self._spec.name!r} is disabled")

    def list_turns(self, *, limit: int = 20) -> list[dict[str, Any]]:
        return []

    def get_turn(self, turn_id: str) -> dict[str, Any] | None:
        return None

    def live_trace_snapshot(self) -> dict[str, Any]:
        return {
            "session_name": self._spec.name,
            "status": "disabled",
            "lifecycle_state": SessionLifecycleState.STANDBY.value,
            "stall_reason": None,
            "steerable": False,
            "steer_target": None,
            "active_turn_id": None,
            "started_at": None,
            "thinking_preview": "",
            "tools": [],
            "events": [],
            "read_only": True,
        }

    async def abort(self) -> bool:
        return False

    def record_restart(self) -> None:
        return None

    async def close_session(self, reason: str = "manual") -> dict[str, Any]:
        return {"closed": False, "reason": "disabled", "state": "disabled"}


class ManagedAgentSession(BaseRpcSession):
    """Headless named RPC session (`kind: agent`, e.g. lifeos-ops, agy-ops) inheriting BaseRpcSession."""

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
    ) -> None:
        super().__init__(
            config,
            session_config,
            db=db,
            cmd_override=cmd_override,
            event_bus=event_bus,
            bind_client_id=True,
            max_context_tokens=max_context_tokens,
        )
        self._active_turn_id: str | None = None
        self._turn_text: str = ""
        self._turn_saw_activity: bool = False
        self._watchdog: SessionStallWatchdog | None = watchdog
        self._turn_inactivity_handle: asyncio.TimerHandle | None = None
        self._turn_ceiling_handle: asyncio.TimerHandle | None = None
        self._turn_awaiting: bool = False
        self._turn_escalated: bool = False
        raw_auto_reset = (
            auto_reset_on_caller_switch
            if auto_reset_on_caller_switch is not None
            else getattr(session_config, "auto_reset_on_caller_change", None)
        )
        if raw_auto_reset is None:
            raw_auto_reset = getattr(session_config, "auto_reset_on_caller_switch", None)
        if raw_auto_reset is None:
            raw_auto_reset = session_config.name in ("lifeos-ops", "agy-ops") or (
                session_config.name.endswith("-ops")
            )
        self._auto_reset_on_caller_switch: bool = bool(raw_auto_reset)

    @property
    def auto_reset_on_caller_switch(self) -> bool:
        return self._auto_reset_on_caller_switch

    def set_watchdog(self, watchdog: SessionStallWatchdog | None) -> None:
        self._watchdog = watchdog

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        await self._rpc.cancel_and_await_idle_timer()
        if self._rpc.proc is not None:
            await self.close_session(reason="shutdown")
        await self._cancel_bg_tasks()

    async def reset_context(self, *, reason: str = "context_reset") -> dict[str, Any]:
        """Close the warm subprocess and clear context state so the next turn starts fresh."""
        res = await self.close_session(reason=reason)
        self._context_tokens = 0
        self._active_caller = None
        self._context_reset_count += 1
        self._last_reset_reason = reason
        return {"reset": True, "reason": reason, **res}

    def _on_unexpected_exit(self, rc: int | None, prev_state: str) -> None:
        del prev_state
        self._cancel_turn_timers()
        self._remove_turn_context_file()
        self._stall_reason = None
        self._waiting_on_principal = False
        self._context_tokens = 0
        self._active_caller = None
        self._turn_started_at = None
        self._last_turn_activity_at = None
        self._last_turn_activity_mono = None
        self._publish_session_state(reason="crash")
        self._settle_turn_future(
            {
                "status": "exited",
                "text": self._turn_text,
                "returncode": rc,
                "error": f"Session exited unexpectedly (rc={rc})",
            }
        )

    def _handle_rpc_frame(self, frame: dict[str, Any]) -> None:
        self._observe_frame_durable_telemetry(frame)
        self._observe_live_trace_frame(frame)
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
            self._rpc.busy = True
            self.touch_turn_activity()
            self._publish_session_state(reason="busy")
            self._turn_saw_activity = True
            self._rpc.touch_activity()
            if ftype == "message_update":
                delta = self._extract_frame_text_delta(frame)
                if delta:
                    self._turn_stream_chunks.append(delta)
                    partial = "".join(self._turn_stream_chunks)
                    self._turn_text = partial
                    self._turns.update_partial(self._active_turn_id, partial)
            elif ftype in ("assistant", "stream_event"):
                text = self._extract_frame_assistant_text(frame)
                if not text and isinstance(frame.get("text"), str):
                    text = frame["text"]
                if not text and isinstance(frame.get("delta"), str):
                    self._turn_stream_chunks.append(frame["delta"])
                    text = "".join(self._turn_stream_chunks)
                if text:
                    self._turn_text = text
                    self._turns.update_partial(self._active_turn_id, text)
        elif ftype == "message_end":
            self._turn_saw_activity = True
            self.touch_turn_activity()
            text = self._extract_frame_assistant_text(frame)
            if text:
                self._turn_text = text
                self._turns.update_partial(self._active_turn_id, text)
        elif ftype == "aborted":
            self._rpc.busy = False
            self._stall_reason = None
            self._publish_session_state(reason="aborted")
            self._rpc.touch_activity()
            self._rpc.reset_idle_timer()
            self._settle_turn_future({"status": "aborted", "text": self._turn_text})
        elif ftype == "result":
            # agy stream-json terminal result frame
            self._rpc.busy = False
            self._stall_reason = None
            self._publish_session_state(reason="turn_end")
            self._rpc.touch_activity()
            self._rpc.reset_idle_timer()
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
            self._rpc.busy = False
            self._stall_reason = None
            self._publish_session_state(reason="turn_end")
            self._rpc.touch_activity()
            self._rpc.reset_idle_timer()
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
            self._rpc.busy = False
            self._stall_reason = None
            self._publish_session_state(reason="turn_end")
            self._rpc.touch_activity()
            self._rpc.reset_idle_timer()
            self._settle_turn_future(
                {
                    "status": "aborted" if self._turn_aborted else "completed",
                    "text": self._turn_text,
                }
            )
        elif ftype == "extension_ui_request":
            method = str(frame.get("method") or "")
            req_id = str(frame.get("id") or "")
            if method in RPC_UNHANDLED_DIALOG_METHODS and req_id:
                asyncio.create_task(
                    self._rpc.send_rpc(build_ui_cancel_response(req_id)),
                    name=f"{self.name}-ui-cancel-{req_id}",
                )
        elif ftype == "response" and frame.get("success") is False:
            req_id = frame.get("id")
            if self._turn_req_id and req_id == self._turn_req_id:
                self._rpc.busy = False
                self._stall_reason = None
                self._publish_session_state(reason="error")
                self._settle_turn_future(
                    {
                        "status": "error",
                        "text": self._turn_text,
                        "error": str(frame.get("error") or "RPC error"),
                    }
                )

    async def _maybe_auto_reset_before_turn(self, caller_id: str | None) -> str | None:
        """Reset ops session context on caller switch or context token overflow (caller holds _lock)."""
        if not self.is_active:
            return None

        reset_reason: str | None = None
        if (
            self._auto_reset_on_caller_switch
            and self._active_caller is not None
            and caller_id is not None
            and caller_id != self._active_caller
        ):
            reset_reason = f"caller_switch:{self._active_caller}->{caller_id}"
        elif (
            self._max_context_tokens is not None
            and self._max_context_tokens > 0
            and self._context_tokens > self._max_context_tokens
        ):
            reset_reason = f"max_context_tokens:{self._context_tokens}>{self._max_context_tokens}"

        if reset_reason is None:
            return None

        log.info("Auto-resetting ops session %s (%s)", self.name, reset_reason)
        await self._rpc.shutdown_eof(reason="auto-reset")
        self._live_trace.clear()
        self._context_tokens = 0
        self._stall_reason = None
        self._waiting_on_principal = False
        self._context_reset_count += 1
        self._last_reset_reason = reset_reason
        self._publish_session_state(reason="auto_reset")
        return reset_reason

    def _cancel_turn_timers(self) -> None:
        self._turn_awaiting = False
        if self._turn_inactivity_handle is not None:
            self._turn_inactivity_handle.cancel()
            self._turn_inactivity_handle = None
        if self._turn_ceiling_handle is not None:
            self._turn_ceiling_handle.cancel()
            self._turn_ceiling_handle = None

    def _on_inactivity_timeout(self) -> None:
        self._turn_inactivity_handle = None
        if not self._turn_awaiting or self._turn_escalated:
            return
        self._turn_escalated = True
        self.mark_stalled("turn_inactivity_timeout")
        if self._watchdog is not None:
            self._spawn_bg(
                self._watchdog.evaluate_target(
                    self.watchdog_target(),
                    on_mark_stalled=lambda _tid, r: self.mark_stalled(r),
                )
            )

    def _arm_inactivity_timer(self) -> None:
        if self._turn_inactivity_handle is not None:
            self._turn_inactivity_handle.cancel()
            self._turn_inactivity_handle = None
        if not self._turn_awaiting or self._turn_escalated:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        delay = max(0.01, float(self.turn_timeout_seconds))
        self._turn_inactivity_handle = loop.call_later(delay, self._on_inactivity_timeout)

    def touch_turn_activity(self) -> None:
        """Record fresh turn activity and reset the event-driven inactivity TimerHandle."""
        super().touch_turn_activity()
        if self._turn_awaiting:
            self._turn_escalated = False
            self._arm_inactivity_timer()

    async def _await_turn_with_watchdog(
        self,
        done_fut: asyncio.Future[dict[str, Any]],
    ) -> dict[str, Any]:
        """Await turn settlement via resettable ``loop.call_later`` inactivity & hard-ceiling timers."""
        if done_fut.done():
            return done_fut.result()

        hard_ceiling = self.hard_turn_timeout_seconds
        turn_start_mono = time.monotonic()
        self._last_turn_activity_mono = turn_start_mono
        self._turn_awaiting = True
        self._turn_escalated = False
        self._arm_inactivity_timer()

        loop = asyncio.get_running_loop()
        ceiling_event = asyncio.Event()
        if hard_ceiling > 0:
            self._turn_ceiling_handle = loop.call_later(float(hard_ceiling), ceiling_event.set)

        ceiling_wait: asyncio.Task[bool] | None = None
        try:
            if hard_ceiling > 0:
                ceiling_wait = asyncio.create_task(
                    ceiling_event.wait(), name=f"{self.name}-hard-ceiling"
                )
                done, _pending = await asyncio.wait(
                    {done_fut, ceiling_wait},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if done_fut in done:
                    return done_fut.result()

                now_mono = time.monotonic()
                elapsed_s = max(0.0, now_mono - turn_start_mono)
                inactivity_s = max(
                    0.0, now_mono - (self._last_turn_activity_mono or turn_start_mono)
                )
                log.warning(
                    "%s exceeded hard turn ceiling (elapsed=%.1fs, inactivity=%.1fs, ceiling=%.1fs); auto-aborting",
                    self.name,
                    elapsed_s,
                    inactivity_s,
                    hard_ceiling,
                )
                await self.abort()
                if not done_fut.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(done_fut), timeout=1.5)
                    except TimeoutError:
                        await self._rpc.shutdown_eof(reason="timeout")
                return {
                    "status": "error",
                    "text": self._turn_text,
                    "error": (
                        f"Turn auto-aborted at hard safety ceiling ({hard_ceiling:.1f}s; "
                        f"stall_reason={self._stall_reason or 'hard_ceiling_exceeded'})"
                    ),
                }
            return await asyncio.shield(done_fut)
        finally:
            self._cancel_turn_timers()
            if ceiling_wait is not None and not ceiling_wait.done():
                ceiling_wait.cancel()
                try:
                    await ceiling_wait
                except asyncio.CancelledError:
                    pass

    async def _run_prompt_turn(
        self,
        rec: SessionTurnRecord,
        wire_message: str,
        *,
        parent_call_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute one RPC prompt turn to full completion under lock (serialized single-active-caller)."""
        if self._is_agy_backend:
            ensure_agy_namespace_safe(self._spec.name)
        async with self._lock:
            self._rpc.cancel_idle_timer()
            await self._maybe_auto_reset_before_turn(rec.sender)
            try:
                woke = await self._rpc.ensure_awake()
            except Exception as exc:
                self._turns.finish(rec.turn_id, status="error", text="", error=str(exc))
                raise
            if woke:
                self._context_tokens = 0
                self._publish_session_state(reason="wake")

            self._active_caller = rec.sender
            self._rpc_seq += 1
            req_id = f"req-{self._rpc_seq}"
            self._turn_req_id = req_id
            self._active_turn_id = rec.turn_id
            self._linked_turn_ids = []
            self._turn_text = ""
            self._turn_stream_chunks = []
            self._turn_saw_activity = False
            self._turn_aborted = False
            self._stall_reason = None
            self._turn_started_at = datetime.now(timezone.utc)
            self.touch_turn_activity()
            self._rpc.busy = True
            self._publish_session_state(reason="turn_start")
            turn_meta: dict[str, Any] = {"mode": rec.mode, "sender": rec.sender}
            if parent_call_id:
                turn_meta["parent_call_id"] = parent_call_id
            begin_kwargs: dict[str, Any] = {"turn_id": rec.turn_id, "metadata": turn_meta}
            if (
                parent_call_id is not None
                and "parent_call_id"
                in inspect.signature(self._begin_durable_turn_telemetry).parameters
            ):
                begin_kwargs["parent_call_id"] = parent_call_id
            durable_call_id = await self._begin_durable_turn_telemetry(**begin_kwargs)
            self._rpc.begin_turn_telemetry(req_id=req_id, call_id=durable_call_id)
            self._start_live_trace_turn(rec.turn_id)
            done_fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
            self._turn_done = done_fut

            rpc_settled = False
            try:
                await self._rpc.send_rpc({"id": req_id, "type": "prompt", "message": wire_message})
                done = await self._await_turn_with_watchdog(done_fut)
                rpc_settled = True
            except Exception as exc:
                err_text = str(exc)
                dur_ms = await self._finish_durable_turn_telemetry(
                    status="error",
                    error_summary=err_text,
                )
                self._finish_live_trace_turn("error", duration_ms=dur_ms)
                self._turns.finish(
                    rec.turn_id,
                    status="error",
                    text=self._turn_text,
                    error=err_text,
                )
                self._finish_linked_turns(status="error", text=self._turn_text, error=err_text)
                rpc_settled = done_fut.done() or not self.is_active
                raise
            else:
                norm_status = normalize_turn_status(str(done.get("status") or "completed"))
                final_text = str(done.get("text") or self._turn_text or "")
                raw_err = done.get("error")
                err_str = str(raw_err) if raw_err else None
                if norm_status != "exited":
                    self._rpc.turn_count += 1
                    self._rpc.touch_activity()
                dur_ms = await self._finish_durable_turn_telemetry(
                    status=norm_status,
                    error_summary=err_str,
                )
                self._finish_live_trace_turn(norm_status, duration_ms=dur_ms)
                self._turns.finish(
                    rec.turn_id,
                    status=norm_status,
                    text=final_text,
                    error=err_str,
                )
                self._finish_linked_turns(status=norm_status, text=final_text, error=err_str)
                return rec.to_dict(dispatched="prompt")
            finally:
                if rpc_settled or done_fut.done() or not self.is_active:
                    self._cancel_turn_timers()
                    self._remove_turn_context_file()
                    self._turn_done = None
                    self._turn_req_id = None
                    self._active_turn_id = None
                    self._linked_turn_ids = []
                    self._turn_started_at = None
                    self._last_turn_activity_mono = None
                    self._stall_reason = None
                    self._rpc.busy = False
                    self._publish_session_state(reason="turn_end")
                    if self.is_active:
                        self._rpc.reset_idle_timer()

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
        """Dispatch a tracked prompt, mid-turn steer, or follow_up to this named agent session."""
        if self._is_agy_backend:
            ensure_agy_namespace_safe(self._spec.name)
        clean_sender = sanitize_peer_sender(sender)
        wire_message = format_peer_envelope(message, clean_sender)

        # On serialized ops sessions, only the active caller or a verified Principal may steer mid-turn.
        same_or_principal = (
            not self._auto_reset_on_caller_switch
            or clean_sender is None
            or self._active_caller is None
            or clean_sender == self._active_caller
            or (principal_verified and is_reserved_principal_sender(clean_sender))
        )
        if (
            mode in ("steer", "follow_up")
            and self.is_active
            and self._rpc.busy
            and same_or_principal
        ):
            rec = self._turns.create(self.name, mode=mode, sender=clean_sender)
            await self._rpc.send_rpc({"type": mode, "message": wire_message})
            if self._active_turn_id is not None:
                self._linked_turn_ids.append(rec.turn_id)
            return rec.to_dict(dispatched=mode, include_partial=True)

        rec = self._turns.create(self.name, mode=mode, sender=clean_sender)
        return await self._await_tracked_send(
            rec,
            lambda: self._run_prompt_turn(rec, wire_message, parent_call_id=parent_call_id),
            wait_reply=wait_reply,
            timeout_s=timeout_s,
            task_name=f"{self.name}-turn-{rec.turn_id}",
        )

    async def close_session(self, reason: str = "manual") -> dict[str, Any]:
        """Gracefully close stdin (EOF) so omp/agy runs shutdown and exits cleanly."""
        self._cancel_turn_timers()
        await self._abort_active_turn_before_close(reason=reason, current_text=self._turn_text)
        async with self._lock:
            self._context_tokens = 0
            self._stall_reason = None
            self._waiting_on_principal = False
            self._turn_started_at = None
            self._last_turn_activity_at = None
            self._last_turn_activity_mono = None
            self._active_caller = None
            self._remove_turn_context_file()
            if not self._rpc.is_active and self._rpc.proc is None:
                self._rpc.state = "idle"
                self._rpc.last_outcome = "idle" if reason == "idle" else "stopped"
                return {"closed": False, "reason": "already_idle", "state": self._rpc.state}

            self._rpc.state = "retaining"
            self._rpc.last_outcome = "retaining"
            sid = await self._rpc.shutdown_eof(reason=reason)
            self._remove_turn_context_file()
            self._live_trace.clear()
            self._publish_session_state(reason=reason)
            return {
                "closed": sid is not None,
                "name": self._rpc.name,
                "reason": reason,
                "session_id": sid,
                "state": self._rpc.state,
            }


class NamedSessionManager:
    """Supervises all named RPC sessions configured for the gateway."""

    def __init__(
        self,
        config: GatewayConfig,
        db: GatewayDatabase | None,
        channel: ChannelAdapter,
        specs: list[NamedSessionConfig],
        *,
        cmd_overrides: dict[str, list[str]] | None = None,
        event_bus: UiEventBus | None = None,
        attachments: AttachmentStore | None = None,
        informs: InformService | None = None,
        presence: PrincipalPresenceState | None = None,
        approvals: Any = None,
        asks: Any = None,
        watchdog: SessionStallWatchdog | None = None,
        gateway_llm: GatewayLlmRunner | None = None,
        shutdown_timeout_seconds: float = 10.0,
    ) -> None:
        self._cfg = config
        self._sessions: dict[str, ManagedSession] = {}
        self._primary_chat: ChatController | None = None
        self._stopping: bool = False
        self._manual_stopped: set[str] = set()
        self._next_retry_at: dict[str, float] = {}
        self._backoff_seconds: dict[str, float] = {}
        self._retry_handles: dict[str, asyncio.TimerHandle] = {}
        self._uptime_handles: dict[str, asyncio.TimerHandle] = {}
        self._restart_tasks: set[asyncio.Task[Any]] = set()
        self._shutdown_timeout_s: float = max(1.0, float(shutdown_timeout_seconds))
        wcfg = config.watchdog
        self._watchdog: SessionStallWatchdog = watchdog or SessionStallWatchdog(
            WatchdogConfig(
                default_turn_timeout_seconds=wcfg.default_turn_timeout_seconds
                or config.chat_turn_timeout_seconds,
                hard_abort_ceiling_seconds=wcfg.hard_abort_ceiling_seconds,
                workflow_idle_stall_seconds=wcfg.workflow_idle_stall_seconds,
                alert_cooldown_seconds=wcfg.alert_cooldown_seconds,
            ),
            informs=informs,
            approvals=approvals,
            asks=asks,
            event_bus=event_bus,
        )
        overrides = cmd_overrides or {}

        for spec in specs:
            if not spec.enabled:
                self._sessions[spec.name] = DisabledSessionEntry(spec)
                continue
            if spec.kind == "chat":
                if self._primary_chat is not None:
                    raise ValueError(
                        f"Multiple enabled kind='chat' sessions configured ({spec.name!r}); "
                        "only one primary chat session is supported."
                    )
                from mypai.gateway.chat import PrincipalChatController

                ctrl = PrincipalChatController(
                    config,
                    db,
                    channel,
                    session_config=spec,
                    lifeos_cmd_override=overrides.get(spec.name),
                    event_bus=event_bus,
                    attachments=attachments,
                    informs=informs,
                    presence=presence,
                    gateway_llm=gateway_llm,
                )
                _bind_router_client_id(ctrl._rpc)
                self._sessions[spec.name] = ctrl
                self._primary_chat = ctrl
            elif str(getattr(spec, "socket_path", "") or "").strip():
                remote_mod = importlib.import_module("mypai.gateway.remote_session")
                remote_cls = getattr(remote_mod, "RemoteSocketSession")

                self._sessions[spec.name] = remote_cls(
                    config,
                    spec,
                    db=db,
                    event_bus=event_bus,
                    watchdog=self._watchdog,
                )
            else:
                self._sessions[spec.name] = ManagedAgentSession(
                    config,
                    spec,
                    db=db,
                    cmd_override=overrides.get(spec.name),
                    event_bus=event_bus,
                    watchdog=self._watchdog,
                )
        self._bind_exit_restart_callbacks()

    @property
    def watchdog(self) -> SessionStallWatchdog:
        return self._watchdog

    @property
    def primary_chat(self) -> ChatController | None:
        return self._primary_chat

    @property
    def names(self) -> list[str]:
        return list(self._sessions.keys())

    def get(self, name: str) -> ManagedSession | None:
        return self._sessions.get(name)

    def status(self) -> list[dict[str, Any]]:
        return [
            enrich_session_status(sess.status(), session_class=SessionKindClass.NAMED_PERSISTENT)
            for sess in self._sessions.values()
        ]

    def get_status(self, name: str) -> dict[str, Any] | None:
        sess = self._sessions.get(name)
        if sess is None:
            return None
        return enrich_session_status(sess.status(), session_class=SessionKindClass.NAMED_PERSISTENT)

    def telemetry(self, *, limit: int = 25) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for sess in self._sessions.values():
            fn = getattr(sess, "telemetry", None)
            if callable(fn):
                items.extend(fn(limit=limit))
        items.sort(key=lambda item: str(item.get("started_at") or ""), reverse=True)
        return items[:limit]

    def _bind_exit_restart_callbacks(self) -> None:
        """Attach event-driven EOF/exit restart callbacks directly to each session's RPC manager."""
        for name, sess in self._sessions.items():
            rpc = getattr(sess, "_rpc", None)
            if rpc is None:
                continue
            orig_cb = getattr(rpc, "_on_unexpected_exit", None)

            def _make_exit_hook(
                sess_name: str,
                prev_cb: Any,
            ) -> Any:
                def _on_exit(rc: int | None, prev_state: str) -> None:
                    if callable(prev_cb):
                        prev_cb(rc, prev_state)
                    self._on_session_unexpected_exit(sess_name)

                return _on_exit

            setattr(rpc, "_on_unexpected_exit", _make_exit_hook(name, orig_cb))

    def _cancel_session_timers(self, name: str) -> None:
        retry_h = self._retry_handles.pop(name, None)
        if retry_h is not None:
            retry_h.cancel()
        up_h = self._uptime_handles.pop(name, None)
        if up_h is not None:
            up_h.cancel()

    def _arm_uptime_reset_timer(self, name: str) -> None:
        old = self._uptime_handles.pop(name, None)
        if old is not None:
            old.cancel()
        if self._stopping:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        def _clear_backoff() -> None:
            self._uptime_handles.pop(name, None)
            sess = self._sessions.get(name)
            if sess is not None and sess.is_active:
                self._backoff_seconds.pop(name, None)
                self._next_retry_at.pop(name, None)

        self._uptime_handles[name] = loop.call_later(60.0, _clear_backoff)

    def _schedule_session_restart(self, name: str, *, delay: float) -> None:
        if self._stopping or name in self._manual_stopped:
            return
        old = self._retry_handles.pop(name, None)
        if old is not None:
            old.cancel()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        def _fire() -> None:
            self._retry_handles.pop(name, None)
            if self._stopping or name in self._manual_stopped:
                return
            task = asyncio.create_task(
                self._restart_single_session(name),
                name=f"session-restart-{name}",
            )
            self._restart_tasks.add(task)
            task.add_done_callback(self._restart_tasks.discard)

        self._retry_handles[name] = loop.call_later(max(0.0, float(delay)), _fire)

    def _on_session_unexpected_exit(self, name: str) -> None:
        """Immediate EOF/exit callback replacing the legacy 30s supervisor polling loop."""
        up_h = self._uptime_handles.pop(name, None)
        if up_h is not None:
            up_h.cancel()
        if self._stopping or name in self._manual_stopped:
            return
        sess = self._sessions.get(name)
        if sess is None:
            return
        spec = sess.session_config
        if not spec.enabled or spec.start != "always" or not spec.should_restart_on_crash:
            return
        try:
            now = asyncio.get_running_loop().time()
        except RuntimeError:
            return
        retry_at = self._next_retry_at.get(name, 0.0)
        delay = max(0.0, retry_at - now)
        self._schedule_session_restart(name, delay=delay)

    async def _restart_single_session(self, name: str) -> None:
        if self._stopping or name in self._manual_stopped:
            return
        sess = self._sessions.get(name)
        if sess is None:
            return
        spec = sess.session_config
        if not spec.enabled or spec.start != "always" or not spec.should_restart_on_crash:
            return
        if sess.is_active:
            return
        now = asyncio.get_running_loop().time()
        try:
            sess.record_restart()
            await sess.ensure_running()
            self._next_retry_at.pop(name, None)
            self._arm_uptime_reset_timer(name)
        except asyncio.CancelledError:
            raise
        except Exception:
            delay = min(60.0, self._backoff_seconds.get(name, 1.0) * 2.0)
            self._backoff_seconds[name] = delay
            self._next_retry_at[name] = now + delay
            log.warning(
                "Failed to restart always-on session %s; retrying in %.1fs",
                name,
                delay,
                exc_info=True,
            )
            self._schedule_session_restart(name, delay=delay)

    async def start(self) -> None:
        """Startup hook: initialize all sessions and boot start='always' sessions (zero polling)."""
        self._stopping = False
        for sess in self._sessions.values():
            await sess.start()
        await self.reconcile_always_on(is_startup=True)

    async def stop(self) -> None:
        """Shutdown hook: cancel pending restart timers and close all managed sessions within budget."""
        self._stopping = True
        for name in list(self._retry_handles.keys()):
            self._cancel_session_timers(name)
        for name in list(self._uptime_handles.keys()):
            self._cancel_session_timers(name)
        for task in list(self._restart_tasks):
            if not task.done():
                task.cancel()
        if self._restart_tasks:
            await asyncio.gather(*list(self._restart_tasks), return_exceptions=True)
        self._restart_tasks.clear()

        async def _stop_one(name: str, sess: ManagedSession) -> None:
            try:
                await sess.stop()
            except Exception:
                log.warning("Error stopping named session %s", name, exc_info=True)

        if self._sessions:
            coros = [_stop_one(name, sess) for name, sess in self._sessions.items()]
            try:
                await asyncio.wait_for(
                    asyncio.gather(*coros, return_exceptions=True),
                    timeout=self._shutdown_timeout_s,
                )
            except TimeoutError:
                log.warning(
                    "NamedSessionManager.stop exceeded %.1fs shutdown budget; forcing termination",
                    self._shutdown_timeout_s,
                )

    async def run_watchdog_sweep(
        self,
        *,
        now: datetime | None = None,
    ) -> list[WatchdogActionResult]:
        """Run a Two-Stage Stall Watchdog sweep over all active managed sessions."""
        targets: list[WatchdogTarget] = []
        by_target_id: dict[str, ManagedSession] = {}
        for name, sess in self._sessions.items():
            fn = getattr(sess, "watchdog_target", None)
            if callable(fn):
                target = fn()
                if isinstance(target, WatchdogTarget):
                    targets.append(target)
                    by_target_id[target.target_id] = sess
        if not targets:
            return []

        def _mark(tid: str, reason: str) -> None:
            sess = by_target_id.get(tid)
            mark_fn = getattr(sess, "mark_stalled", None) if sess is not None else None
            if callable(mark_fn):
                mark_fn(reason)

        def _clear(tid: str) -> None:
            sess = by_target_id.get(tid)
            clear_fn = getattr(sess, "clear_stall", None) if sess is not None else None
            if callable(clear_fn):
                clear_fn()

        async def _abort(target: WatchdogTarget) -> bool:
            sess = by_target_id.get(target.target_id)
            if sess is None:
                return False
            return await sess.abort()

        return await self._watchdog.sweep(
            targets,
            now=now,
            on_mark_stalled=_mark,
            on_clear_stall=_clear,
            on_abort=_abort,
        )

    async def reconcile_always_on(self, *, is_startup: bool = False) -> None:
        """Ensure every enabled start='always' session is running (respecting crash backoff)."""
        loop = asyncio.get_running_loop()
        now = loop.time()
        for name, sess in self._sessions.items():
            spec = sess.session_config
            if not spec.enabled or spec.start != "always":
                continue
            if name in self._manual_stopped:
                continue
            if sess.is_active:
                st = sess.status()
                uptime_s = st.get("uptime_s")
                if uptime_s is not None and float(uptime_s) >= 60.0:
                    self._backoff_seconds.pop(name, None)
                    self._next_retry_at.pop(name, None)
                continue
            if not is_startup and not spec.should_restart_on_crash:
                continue
            retry_at = self._next_retry_at.get(name, 0.0)
            if now < retry_at:
                continue
            try:
                if not is_startup:
                    sess.record_restart()
                await sess.ensure_running()
                self._next_retry_at.pop(name, None)
                self._arm_uptime_reset_timer(name)
            except Exception:
                delay = min(60.0, self._backoff_seconds.get(name, 1.0) * 2.0)
                self._backoff_seconds[name] = delay
                self._next_retry_at[name] = now + delay
                log.warning(
                    "Failed to start always-on session %s; retrying in %.1fs",
                    name,
                    delay,
                    exc_info=True,
                )
                if spec.should_restart_on_crash:
                    self._schedule_session_restart(name, delay=delay)

    async def start_session(self, name: str) -> dict[str, Any]:
        sess = self._sessions.get(name)
        if sess is None:
            raise KeyError(name)
        self._manual_stopped.discard(name)
        self._cancel_session_timers(name)
        self._backoff_seconds.pop(name, None)
        self._next_retry_at.pop(name, None)
        return await sess.ensure_running()

    async def stop_session(self, name: str, *, reason: str = "api") -> dict[str, Any]:
        sess = self._sessions.get(name)
        if sess is None:
            raise KeyError(name)
        self._cancel_session_timers(name)
        if reason in ("api", "manual"):
            self._manual_stopped.add(name)
        return await sess.close_session(reason=reason)

    async def send_session(
        self,
        name: str,
        *,
        message: str,
        mode: Literal["prompt", "steer", "follow_up"] = "prompt",
        wait_reply: bool = True,
        timeout_s: float = 120.0,
        sender: str | None = None,
        principal_verified: bool = False,
        parent_call_id: str | None = None,
    ) -> dict[str, Any]:
        sess = self._sessions.get(name)
        if sess is None:
            raise KeyError(name)
        self._manual_stopped.discard(name)
        send_kwargs: dict[str, Any] = {
            "mode": mode,
            "wait_reply": wait_reply,
            "timeout_s": timeout_s,
            "sender": sender,
            "principal_verified": principal_verified,
        }
        if (
            parent_call_id is not None
            and "parent_call_id" in inspect.signature(sess.send_message).parameters
        ):
            send_kwargs["parent_call_id"] = parent_call_id
        return await sess.send_message(message, **send_kwargs)

    def list_turns(self, name: str, *, limit: int = 20) -> list[dict[str, Any]]:
        sess = self._sessions.get(name)
        if sess is None:
            raise KeyError(name)
        return sess.list_turns(limit=limit)

    def get_turn(self, name: str, turn_id: str) -> dict[str, Any] | None:
        sess = self._sessions.get(name)
        if sess is None:
            raise KeyError(name)
        return sess.get_turn(turn_id)

    def get_live_trace(self, name: str) -> dict[str, Any]:
        """Return strictly in-memory, redacted live trace snapshot for a managed session."""
        sess = self._sessions.get(name)
        if sess is None:
            raise KeyError(name)
        return sess.live_trace_snapshot()

    async def abort_session(self, name: str) -> dict[str, Any]:
        sess = self._sessions.get(name)
        if sess is None:
            raise KeyError(name)
        aborted = await sess.abort()
        return {"name": name, "aborted": aborted, "state": sess.status().get("state")}
