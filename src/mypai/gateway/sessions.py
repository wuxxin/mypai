"""Gateway-managed named RPC sessions (principal-chat, peer-controller, etc.)."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from mypai.gateway.backends import ChatController
from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.chat import PrincipalChatController
from mypai.gateway.config import GatewayConfig, NamedSessionConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.form_bridge import build_ui_cancel_response
from mypai.rpc.process import (
    RPC_UNHANDLED_DIALOG_METHODS,
    OmpRpcProcess,
    extract_assistant_text,
)

if TYPE_CHECKING:
    from mypai.gateway.attachments import AttachmentStore
    from mypai.gateway.events import UiEventBus
    from mypai.gateway.informs import InformService
    from mypai.gateway.presence import PrincipalPresenceState

log = logging.getLogger(__name__)

GATEWAY_ROUTER_CLIENT_ID = "mypai"


def _bind_router_client_id(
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
    ) -> dict[str, Any]: ...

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
    ) -> dict[str, Any]:
        raise SessionDisabledError(f"Session {self._spec.name!r} is disabled")

    async def abort(self) -> bool:
        return False

    def record_restart(self) -> None:
        return None

    async def close_session(self, reason: str = "manual") -> dict[str, Any]:
        return {"closed": False, "reason": "disabled", "state": "disabled"}


class ManagedAgentSession:
    """Headless named RPC session (`kind: agent`, e.g. peer-controller) composing OmpRpcProcess."""

    def __init__(
        self,
        config: GatewayConfig,
        session_config: NamedSessionConfig,
        *,
        cmd_override: list[str] | None = None,
    ) -> None:
        self._cfg = config
        self._lock = asyncio.Lock()
        self._rpc = OmpRpcProcess(
            session_config,
            cmd_override=cmd_override,
            on_frame=self._handle_frame,
            on_unexpected_exit=self._on_unexpected_exit,
            on_idle=lambda: self.close_session(reason="idle"),
        )
        _bind_router_client_id(self._rpc)
        self._rpc_seq: int = 0
        self._turn_done: asyncio.Future[dict[str, Any]] | None = None
        self._turn_req_id: str | None = None
        self._turn_text: str = ""
        self._turn_saw_activity: bool = False

    @property
    def name(self) -> str:
        return self._rpc.name

    @property
    def session_config(self) -> NamedSessionConfig:
        return self._rpc.spec

    @property
    def is_active(self) -> bool:
        return self._rpc.is_active

    @property
    def _proc(self) -> asyncio.subprocess.Process | None:
        return self._rpc.proc

    def status(self) -> dict[str, Any]:
        return self._rpc.status()

    def telemetry(self, *, limit: int = 20) -> list[dict[str, Any]]:
        return self._rpc.telemetry_snapshot(limit=limit)

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        await self._rpc.cancel_and_await_idle_timer()
        if self._rpc.proc is not None:
            await self.close_session(reason="shutdown")

    def record_restart(self) -> None:
        self._rpc.record_restart()

    def _on_unexpected_exit(self, rc: int | None, _prev_state: str) -> None:
        if self._turn_done is not None and not self._turn_done.done():
            self._turn_done.set_result(
                {"status": "exited", "text": self._turn_text, "returncode": rc}
            )

    def _handle_frame(self, frame: dict[str, Any]) -> None:
        ftype = frame.get("type")
        if ftype in ("agent_start", "message_start", "message_update", "tool_execution_start"):
            self._rpc.busy = True
            self._turn_saw_activity = True
            self._rpc.touch_activity()
        elif ftype == "message_end":
            self._turn_saw_activity = True
            msg = frame.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                text = extract_assistant_text(msg.get("content"))
                if text:
                    self._turn_text = text
        elif ftype == "prompt_result":
            req_id = frame.get("id")
            if self._turn_req_id and req_id and req_id != self._turn_req_id:
                return
            self._rpc.busy = False
            self._rpc.touch_activity()
            self._rpc.reset_idle_timer()
            raw_err = frame.get("error")
            err = str(raw_err.get("message") or raw_err) if isinstance(raw_err, dict) else raw_err
            if self._turn_done is not None and not self._turn_done.done():
                self._turn_done.set_result(
                    {
                        "status": str(frame.get("status") or "completed").lower(),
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
            self._rpc.touch_activity()
            self._rpc.reset_idle_timer()
            if self._turn_done is not None and not self._turn_done.done():
                self._turn_done.set_result({"status": "completed", "text": self._turn_text})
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
                if self._turn_done is not None and not self._turn_done.done():
                    self._turn_done.set_result(
                        {
                            "status": "error",
                            "text": self._turn_text,
                            "error": str(frame.get("error") or "RPC error"),
                        }
                    )

    async def ensure_running(self) -> dict[str, Any]:
        """Start the named agent session if not currently active."""
        async with self._lock:
            woke = await self._rpc.ensure_awake()
            if woke:
                self._rpc.reset_idle_timer()
            return self.status()

    async def send_message(
        self,
        message: str,
        *,
        mode: Literal["prompt", "steer", "follow_up"] = "prompt",
        wait_reply: bool = True,
        timeout_s: float = 120.0,
    ) -> dict[str, Any]:
        """Dispatch a prompt, mid-turn steer, or follow_up to this named agent session."""
        if mode in ("steer", "follow_up") and self.is_active and self._rpc.busy:
            await self._rpc.send_rpc({"type": mode, "message": message})
            return {"name": self.name, "dispatched": mode, "status": "running"}

        async with self._lock:
            self._rpc.cancel_idle_timer()
            await self._rpc.ensure_awake()
            self._rpc_seq += 1
            req_id = f"req-{self._rpc_seq}"
            self._turn_req_id = req_id
            self._turn_text = ""
            self._turn_saw_activity = False
            self._rpc.busy = True
            self._rpc.begin_turn_telemetry(req_id=req_id)
            if wait_reply:
                self._turn_done = asyncio.get_running_loop().create_future()

            await self._rpc.send_rpc({"id": req_id, "type": "prompt", "message": message})
            if not wait_reply:
                return {"name": self.name, "dispatched": "prompt", "status": "running"}

            assert self._turn_done is not None
            try:
                done = await asyncio.wait_for(asyncio.shield(self._turn_done), timeout=timeout_s)
                self._rpc.turn_count += 1
                self._rpc.touch_activity()
                res: dict[str, Any] = {
                    "name": self.name,
                    "dispatched": "prompt",
                    "status": str(done.get("status") or "completed").lower(),
                    "text": done.get("text", ""),
                }
                if done.get("error"):
                    res["error"] = done["error"]
                return res
            except TimeoutError as exc:
                await self.abort()
                raise RuntimeError(
                    f"Session {self.name!r} timed out after {int(timeout_s)}s"
                ) from exc
            finally:
                self._turn_done = None
                self._turn_req_id = None
                self._rpc.busy = False
                if self.is_active:
                    self._rpc.reset_idle_timer()

    async def abort(self) -> bool:
        if not self.is_active or not self._rpc.busy:
            return False
        try:
            await self._rpc.send_rpc({"type": "abort"})
            return True
        except Exception:
            return False

    async def close_session(self, reason: str = "manual") -> dict[str, Any]:
        """Gracefully close stdin (EOF) so omp runs session_shutdown and exits cleanly."""
        async with self._lock:
            if not self._rpc.is_active and self._rpc.proc is None:
                self._rpc.state = "idle"
                self._rpc.last_outcome = "idle" if reason == "idle" else "stopped"
                return {"closed": False, "reason": "already_idle", "state": self._rpc.state}

            self._rpc.state = "retaining"
            self._rpc.last_outcome = "retaining"
            sid = await self._rpc.shutdown_eof(reason=reason)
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
    ) -> None:
        self._cfg = config
        self._sessions: dict[str, ManagedSession] = {}
        self._primary_chat: ChatController | None = None
        self._supervisor_task: asyncio.Task[None] | None = None
        self._manual_stopped: set[str] = set()
        self._next_retry_at: dict[str, float] = {}
        self._backoff_seconds: dict[str, float] = {}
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
                )
                _bind_router_client_id(ctrl._rpc)
                self._sessions[spec.name] = ctrl
                self._primary_chat = ctrl
            else:
                self._sessions[spec.name] = ManagedAgentSession(
                    config,
                    spec,
                    cmd_override=overrides.get(spec.name),
                )

    @property
    def primary_chat(self) -> ChatController | None:
        return self._primary_chat

    @property
    def names(self) -> list[str]:
        return list(self._sessions.keys())

    def get(self, name: str) -> ManagedSession | None:
        return self._sessions.get(name)

    def status(self) -> list[dict[str, Any]]:
        return [sess.status() for sess in self._sessions.values()]

    def get_status(self, name: str) -> dict[str, Any] | None:
        sess = self._sessions.get(name)
        return sess.status() if sess is not None else None

    def telemetry(self, *, limit: int = 25) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for sess in self._sessions.values():
            fn = getattr(sess, "telemetry", None)
            if callable(fn):
                items.extend(fn(limit=limit))
        items.sort(key=lambda item: str(item.get("started_at") or ""), reverse=True)
        return items[:limit]

    async def start(self) -> None:
        """Startup hook: initialize all sessions, boot start='always' ones, and start supervisor."""
        for sess in self._sessions.values():
            await sess.start()
        await self.reconcile_always_on(is_startup=True)
        interval = max(0.05, float(self._cfg.session_supervisor_interval_seconds))
        self._supervisor_task = asyncio.create_task(
            self._supervisor_loop(interval),
            name="named-session-supervisor",
        )

    async def stop(self) -> None:
        """Shutdown hook: cancel supervisor and gracefully close all managed sessions."""
        if self._supervisor_task is not None:
            self._supervisor_task.cancel()
            try:
                await self._supervisor_task
            except asyncio.CancelledError:
                pass
            self._supervisor_task = None
        for name, sess in self._sessions.items():
            try:
                await sess.stop()
            except Exception:
                log.warning("Error stopping named session %s", name, exc_info=True)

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

    async def _supervisor_loop(self, interval: float) -> None:
        while True:
            try:
                await asyncio.sleep(interval)
                await self.reconcile_always_on(is_startup=False)
            except asyncio.CancelledError:
                return
            except Exception:
                log.warning("Named session supervisor tick failed", exc_info=True)

    async def start_session(self, name: str) -> dict[str, Any]:
        sess = self._sessions.get(name)
        if sess is None:
            raise KeyError(name)
        self._manual_stopped.discard(name)
        self._backoff_seconds.pop(name, None)
        self._next_retry_at.pop(name, None)
        return await sess.ensure_running()

    async def stop_session(self, name: str, *, reason: str = "api") -> dict[str, Any]:
        sess = self._sessions.get(name)
        if sess is None:
            raise KeyError(name)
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
    ) -> dict[str, Any]:
        sess = self._sessions.get(name)
        if sess is None:
            raise KeyError(name)
        self._manual_stopped.discard(name)
        return await sess.send_message(
            message,
            mode=mode,
            wait_reply=wait_reply,
            timeout_s=timeout_s,
        )

    async def abort_session(self, name: str) -> dict[str, Any]:
        sess = self._sessions.get(name)
        if sess is None:
            raise KeyError(name)
        aborted = await sess.abort()
        return {"name": name, "aborted": aborted, "state": sess.status().get("state")}
