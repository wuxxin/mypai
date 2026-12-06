"""Shared subprocess lifecycle & NDJSON RPC transport for gateway-managed omp/lifeos sessions."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

from mypai.gateway.config import NamedSessionConfig

log = logging.getLogger(__name__)

# 16 MiB line buffer for omp NDJSON frames (default 64 KiB crashes on large tool outputs).
RPC_STREAM_LIMIT_BYTES = 16 * 1024 * 1024

FrameHandler = Callable[[dict[str, Any]], None]
UnexpectedExitHandler = Callable[[int | None, str], None]
IdleHandler = Callable[[], Awaitable[Any]]


class OmpRpcProcess:
    """Owns spawning, NDJSON stdout/stderr draining, idle timing, and EOF shutdown of one RPC session."""

    def __init__(
        self,
        spec: NamedSessionConfig,
        *,
        default_preamble: str = "",
        cmd_override: list[str] | None = None,
        on_frame: FrameHandler | None = None,
        on_unexpected_exit: UnexpectedExitHandler | None = None,
        on_idle: IdleHandler | None = None,
    ) -> None:
        self.spec = spec
        self._default_preamble = default_preamble
        self._cmd_override = cmd_override
        self._on_frame = on_frame
        self._on_unexpected_exit = on_unexpected_exit
        self._on_idle = on_idle

        self.state: str = "IDLE"
        self.last_outcome: str = "idle"
        self.busy: bool = False
        self.restart_count: int = 0
        self.turn_count: int = 0

        self.session_id: str | None = None
        self.started_at: datetime | None = None
        self.last_activity_at: datetime | None = None

        self._proc: asyncio.subprocess.Process | None = None
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._idle_task: asyncio.Task[None] | None = None
        self._ready_event = asyncio.Event()
        self._closing_expected: bool = False

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def proc(self) -> asyncio.subprocess.Process | None:
        return self._proc

    @property
    def is_active(self) -> bool:
        return self.state == "ACTIVE" and self._proc is not None and self._proc.returncode is None

    def record_restart(self) -> None:
        self.restart_count += 1

    def touch_activity(self) -> None:
        self.last_activity_at = datetime.now(timezone.utc)

    def resolve_cmd(self, session_id: str) -> list[str]:
        if self._cmd_override is not None:
            return list(self._cmd_override)
        raw_bin = self.spec.resolved_bin()
        resolved = shutil.which(raw_bin) or raw_bin
        cmd = [
            resolved,
            "--rpc",
            "--name",
            self.spec.name,
            "--session-id",
            session_id,
        ]
        if self.spec.quiet:
            cmd.append("--quiet")
        cmd.extend(["--peers-role", self.spec.peers_role])
        preamble = self.spec.resolved_preamble(self._default_preamble)
        if preamble:
            cmd.extend(["--append-prompt-text", preamble])
        cmd.extend(["--no-title", "--no-judge", "--no-spotlight"])
        if self.spec.extra_args:
            cmd.extend(self.spec.extra_args)
        return cmd

    def status(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        uptime_s: float | None = None
        idle_remaining_s: float | None = None
        if self.started_at is not None and self.is_active:
            uptime_s = round((now - self.started_at).total_seconds(), 1)
        if (
            self.last_activity_at is not None
            and self.is_active
            and self.spec.unload_on_idle is not None
        ):
            elapsed = (now - self.last_activity_at).total_seconds()
            idle_remaining_s = round(max(0.0, self.spec.unload_on_idle - elapsed), 1)
        return {
            "name": self.spec.name,
            "kind": self.spec.kind,
            "enabled": self.spec.enabled,
            "start": self.spec.start,
            "unload_on_idle": self.spec.unload_on_idle,
            "peers_role": self.spec.peers_role,
            "restart_on_crash": self.spec.should_restart_on_crash,
            "restart_count": self.restart_count,
            "state": self.state,
            "lifecycle": self.last_outcome,
            "active": self.is_active,
            "busy": self.busy,
            "session_id": self.session_id,
            "pid": self._proc.pid
            if self._proc is not None and self._proc.returncode is None
            else None,
            "turn_count": self.turn_count,
            "uptime_s": uptime_s,
            "idle_remaining_s": idle_remaining_s,
            "phase": "phase4-rpc",
        }

    async def _cleanup_failed_start(self, proc: asyncio.subprocess.Process | None) -> None:
        self._closing_expected = True
        try:
            if proc is not None and proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
            for task in (self._stdout_task, self._stderr_task):
                if task is not None and not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
        finally:
            self._stdout_task = None
            self._stderr_task = None
            self._proc = None
            self.session_id = None
            self.started_at = None
            self.last_activity_at = None
            self.busy = False
            self.turn_count = 0
            self.state = "IDLE"
            self.last_outcome = "crashed"
            self._closing_expected = False

    async def ensure_awake(self) -> bool:
        """Spawn the RPC subprocess if currently IDLE. Returns True if newly started."""
        if self.is_active:
            return False

        self.state = "WAKING"
        self.last_outcome = "waking"
        self._closing_expected = False
        self._ready_event.clear()

        sid = str(uuid.uuid4())
        cmd = self.resolve_cmd(sid)
        env = dict(os.environ)
        if self.spec.quiet:
            env["OMP_VOICE"] = "0"
        env["PEERS_ROLE"] = self.spec.peers_role
        env["MYPAI_PRINCIPAL_SOURCE"] = self.spec.name
        env["LIFEOS_CWD"] = str(self.spec.cwd)

        cwd = str(self.spec.cwd) if self.spec.cwd.is_dir() else None
        log.info("Waking %s session=%s via %s", self.spec.name, sid, cmd[0])
        proc: asyncio.subprocess.Process | None = None
        try:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=cwd,
                    env=env,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=RPC_STREAM_LIMIT_BYTES,
                )
            except OSError as exc:
                raise RuntimeError(f"Failed to spawn {self.spec.name!r} ({cmd[0]}): {exc}") from exc

            self._proc = proc
            self.session_id = sid
            self.started_at = datetime.now(timezone.utc)
            self.last_activity_at = self.started_at
            self.turn_count = 0
            self._stdout_task = asyncio.create_task(
                self._read_stdout(proc), name=f"{self.spec.name}-stdout"
            )
            self._stderr_task = asyncio.create_task(
                self._drain_stderr(proc), name=f"{self.spec.name}-stderr"
            )

            # Wait briefly for omp's startup `ready` frame (mock processes may omit it)
            try:
                await asyncio.wait_for(self._ready_event.wait(), timeout=2.0)
            except TimeoutError:
                pass

            if proc.returncode is not None or self._proc is not proc:
                raise RuntimeError(
                    f"Named session {self.spec.name!r} exited during startup (rc={proc.returncode})"
                )

            self.state = "ACTIVE"
            self.last_outcome = "active"
            return True
        except BaseException:
            await self._cleanup_failed_start(proc)
            raise

    async def send_rpc(self, payload: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None or self._proc.returncode is not None:
            raise RuntimeError(f"RPC process for {self.spec.name!r} is not running")
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self._proc.stdin.write(line)
        await self._proc.stdin.drain()

    async def _read_stdout(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        try:
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    frame = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(frame, dict):
                    if frame.get("type") == "ready":
                        self._ready_event.set()
                    if self._on_frame is not None:
                        self._on_frame(frame)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("%s stdout reader error", self.spec.name, exc_info=True)
        finally:
            prev_state = self.state
            unexpected = not self._closing_expected and prev_state in (
                "ACTIVE",
                "WAKING",
                "RETAINING",
            )
            # Never orphan a live subprocess if the stdout reader aborted unexpectedly
            if unexpected and proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
            elif proc.returncode is None and not self._closing_expected:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=1.0)
                except TimeoutError:
                    pass

            rc = proc.returncode
            if self._proc is proc:
                self._proc = None
            # Unblock ensure_awake() immediately if child exited during startup
            self._ready_event.set()
            if unexpected:
                log.warning(
                    "%s exited unexpectedly during %s (rc=%s); resetting to IDLE",
                    self.spec.name,
                    prev_state,
                    rc,
                )
                self.state = "IDLE"
                self.last_outcome = "crashed"
                self.busy = False
                self.cancel_idle_timer()
                if self._on_unexpected_exit is not None:
                    self._on_unexpected_exit(rc, prev_state)

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        """Continuously drain child stderr so the OS pipe buffer can never deadlock."""
        if proc.stderr is None:
            return
        try:
            while True:
                raw = await proc.stderr.readline()
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").rstrip()
                if text:
                    log.debug("[%s stderr] %s", self.spec.name, text)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    def reset_idle_timer(self) -> None:
        self.cancel_idle_timer()
        timeout = self.spec.unload_on_idle
        if timeout is None or timeout <= 0 or self._on_idle is None:
            return
        on_idle = self._on_idle

        async def _timer() -> None:
            try:
                await asyncio.sleep(timeout)
            except asyncio.CancelledError:
                return
            if self.is_active and not self.busy:
                log.info("%s idle timeout reached; closing session", self.spec.name)
                await on_idle()

        self._idle_task = asyncio.create_task(_timer(), name=f"{self.spec.name}-idle")

    def cancel_idle_timer(self) -> None:
        current = asyncio.current_task()
        if (
            self._idle_task is not None
            and self._idle_task is not current
            and not self._idle_task.done()
        ):
            self._idle_task.cancel()
        self._idle_task = None

    async def cancel_and_await_idle_timer(self) -> None:
        task = self._idle_task
        current = asyncio.current_task()
        self._idle_task = None
        if task is not None and task is not current and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def shutdown_eof(self, *, reason: str = "manual") -> str | None:
        """Close stdin (EOF) so omp runs session_shutdown, with SIGTERM/SIGKILL fallback."""
        self.cancel_idle_timer()
        proc = self._proc
        sid = self.session_id
        if proc is None or proc.returncode is not None:
            self.state = "IDLE"
            self.last_outcome = "idle" if reason == "idle" else "stopped"
            self._proc = None
            return None

        self._closing_expected = True
        try:
            if proc.stdin is not None and not proc.stdin.is_closing():
                proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), timeout=15.0)
            except TimeoutError:
                log.warning("%s did not exit on EOF within 15s; terminating", self.spec.name)
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
        finally:
            for task in (self._stdout_task, self._stderr_task):
                if task is not None and not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
            self._stdout_task = None
            self._stderr_task = None
            self._proc = None
            self.session_id = None
            self.started_at = None
            self.last_activity_at = None
            self.busy = False
            self.turn_count = 0
            self.state = "IDLE"
            self.last_outcome = "idle" if reason == "idle" else "stopped"
            self._closing_expected = False

        return sid
