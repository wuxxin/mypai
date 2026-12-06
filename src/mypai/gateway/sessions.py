"""Gateway-managed named RPC sessions (principal-chat, principal-controller, etc.)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Protocol

from mypai.gateway.backends import ChatController, StubChatController
from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.chat import LifeOSChatController
from mypai.gateway.config import GatewayConfig, NamedSessionConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.rpc_process import OmpRpcProcess

log = logging.getLogger(__name__)


class SessionDisabledError(RuntimeError):
    """Raised when a caller attempts to start a session configured with enabled=false."""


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
            "restart_on_crash": self._spec.should_restart_on_crash,
            "restart_count": 0,
            "state": "DISABLED",
            "lifecycle": "disabled",
            "active": False,
            "busy": False,
            "session_id": None,
            "pid": None,
            "turn_count": 0,
            "uptime_s": None,
            "idle_remaining_s": None,
            "phase": "phase4-rpc",
        }

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def ensure_running(self) -> dict[str, Any]:
        raise SessionDisabledError(f"Session {self._spec.name!r} is disabled in mypai.yml")

    def record_restart(self) -> None:
        return None

    async def close_session(self, reason: str = "manual") -> dict[str, Any]:
        return {"closed": False, "reason": "disabled", "state": "DISABLED"}


class ManagedAgentSession:
    """Headless named RPC session (`kind: agent`, e.g. principal-controller) composing OmpRpcProcess."""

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
            on_idle=lambda: self.close_session(reason="idle"),
        )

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

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        await self._rpc.cancel_and_await_idle_timer()
        if self._rpc.proc is not None:
            await self.close_session(reason="shutdown")

    def record_restart(self) -> None:
        self._rpc.record_restart()

    def _handle_frame(self, frame: dict[str, Any]) -> None:
        ftype = frame.get("type")
        if ftype in ("agent_start", "message_start", "tool_execution_start"):
            self._rpc.busy = True
            self._rpc.touch_activity()
        elif ftype == "prompt_result" or (
            ftype == "agent_end" and frame.get("isTerminal") is not False
        ):
            self._rpc.busy = False
            self._rpc.touch_activity()
            self._rpc.reset_idle_timer()

    async def ensure_running(self) -> dict[str, Any]:
        """Start the named agent session if not currently active."""
        async with self._lock:
            woke = await self._rpc.ensure_awake()
            if woke:
                self._rpc.reset_idle_timer()
            return self.status()

    async def close_session(self, reason: str = "manual") -> dict[str, Any]:
        """Gracefully close stdin (EOF) so omp runs session_shutdown and exits cleanly."""
        async with self._lock:
            if not self._rpc.is_active and self._rpc.proc is None:
                self._rpc.state = "IDLE"
                self._rpc.last_outcome = "idle" if reason == "idle" else "stopped"
                return {"closed": False, "reason": "already_idle", "state": self._rpc.state}

            self._rpc.state = "RETAINING"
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
    """Supervises all named RPC sessions configured in mypai.yml."""

    def __init__(
        self,
        config: GatewayConfig,
        db: GatewayDatabase | None,
        channel: ChannelAdapter,
        specs: list[NamedSessionConfig],
        *,
        cmd_overrides: dict[str, list[str]] | None = None,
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
                ctrl = LifeOSChatController(
                    config,
                    db,
                    channel,
                    session_config=spec,
                    lifeos_cmd_override=overrides.get(spec.name),
                )
                self._sessions[spec.name] = ctrl
                self._primary_chat = ctrl
            else:
                self._sessions[spec.name] = ManagedAgentSession(
                    config,
                    spec,
                    cmd_override=overrides.get(spec.name),
                )

        if self._primary_chat is None:
            self._primary_chat = StubChatController()

    @property
    def primary_chat(self) -> ChatController:
        assert self._primary_chat is not None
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
