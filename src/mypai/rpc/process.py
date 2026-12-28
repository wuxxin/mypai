"""Shared NDJSON RPC subprocess transport & lifecycle for omp/lifeos/acp workers."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import sqlite3
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from mypai.gateway.config import NamedSessionConfig
from mypai.gateway.role_auth import sanitize_child_gateway_env

log = logging.getLogger(__name__)

# 16 MiB line buffer for omp/lifeos/acp NDJSON frames (default 64 KiB crashes on large frames).
RPC_STREAM_LIMIT_BYTES = 16 * 1024 * 1024
# Strictly below omp v19.4.4's 30 s hard shutdown deadline (128 MiB spool / 30 s exit 1).
RPC_SHUTDOWN_DEADLINE_S = 25.0
# Interactive RPC dialog methods that require a response so omp never hangs (includes v19.6.1 searchSelect).
RPC_UNHANDLED_DIALOG_METHODS = ("select", "searchSelect", "confirm", "input", "editor", "ask")

_SESSION_FILE_UUID_RE = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:\.jsonl)?$",
    re.IGNORECASE,
)


def is_rpc_approval_select(frame: dict[str, Any]) -> bool:
    """Return True for omp v19.5.1+ RPC `select` prompts marked `approval: true`."""
    return (
        frame.get("type") == "extension_ui_request"
        and frame.get("method") == "select"
        and bool(frame.get("approval"))
    )


def pick_approval_select_option(options: list[Any], *, approved: bool) -> str | None:
    """Pick the best matching option label for an omp `approval: true` `select` prompt."""
    labels: list[str] = []
    for item in options:
        if isinstance(item, str) and item.strip():
            labels.append(item.strip())
        elif isinstance(item, dict):
            label = str(item.get("label") or item.get("value") or "").strip()
            if label:
                labels.append(label)
    if not labels:
        return None

    if approved:
        for needle in ("allow once", "approve once", "once", "allow", "approve", "yes"):
            for label in labels:
                if needle in label.lower():
                    return label
        return labels[0]

    for needle in ("deny", "reject", "no", "cancel", "block"):
        for label in labels:
            if needle in label.lower():
                return label
    return None


def extract_session_id_from_file(session_file: str | Path | None) -> str | None:
    """Extract the session UUID from an omp session JSONL path, if present."""
    if not session_file:
        return None
    name = Path(str(session_file)).name
    match = _SESSION_FILE_UUID_RE.search(name)
    return match.group(1) if match else None


def default_omp_history_db() -> Path:
    """Return the canonical omp `history.db` path (`$OMP_AGENT_DIR/history.db` or `~/.omp/agent/history.db`)."""
    agent_dir = os.environ.get("OMP_AGENT_DIR") or os.environ.get("PI_CODING_AGENT_DIR")
    if agent_dir:
        return Path(agent_dir).expanduser() / "history.db"
    return Path.home() / ".omp" / "agent" / "history.db"


def read_omp_session_titles(history_db: Path | None = None) -> dict[str, str]:
    """Read `session_id -> title` from omp's `history.db` (`session_titles` table) read-only.

    Never writes to or creates `history.db`; returns an empty dict on missing or unreadable DB.
    """
    db_path = history_db if history_db is not None else default_omp_history_db()
    if not db_path.is_file():
        return {}
    uri = f"file:{quote(str(db_path))}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.2)
    except sqlite3.Error:
        return {}
    try:
        cur = conn.execute(
            "SELECT session_id, title FROM session_titles "
            "WHERE typeof(session_id) = 'text' AND typeof(title) = 'text'"
        )
        out: dict[str, str] = {}
        for sid, title in cur.fetchall():
            sid_s = str(sid).strip()
            title_s = str(title).strip()
            if sid_s and title_s:
                out[sid_s] = title_s
        return out
    except sqlite3.Error:
        return {}
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass


FrameHandler = Callable[[dict[str, Any]], None]
ExitHandler = Callable[[int | None, str | None], None]
UnexpectedExitHandler = Callable[[int | None, str], None]
IdleHandler = Callable[[], Awaitable[Any]]


def iso_utc(dt: datetime | None) -> str | None:
    """Format a datetime as compact ISO-8601 UTC string ending in 'Z'."""
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def extract_assistant_text(content: Any) -> str:
    """Extract concatenated text blocks from an omp/lifeos assistant message payload."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


def extract_text_delta(frame: dict[str, Any]) -> str | None:
    """Extract a streamed assistant text delta from an omp RPC ``message_update`` frame."""
    if frame.get("type") != "message_update":
        return None
    ev = frame.get("assistantMessageEvent")
    if isinstance(ev, dict):
        if ev.get("type") == "text_delta" and isinstance(ev.get("delta"), str):
            return ev["delta"]
        return None
    raw_delta = frame.get("delta")
    if isinstance(raw_delta, str):
        return raw_delta
    return None


class OmpRpcTransport:
    """Low-level NDJSON subprocess transport with 16 MiB frames, async stderr drain, and EOF cleanup.

    Used by ``mypai-gateway`` (``OmpRpcProcess``) for persistent named RPC sessions.
    """

    def __init__(
        self,
        *,
        name: str,
        on_frame: FrameHandler | None = None,
        on_exit: ExitHandler | None = None,
        stream_limit_bytes: int = RPC_STREAM_LIMIT_BYTES,
    ) -> None:
        self.name = name
        self._on_frame = on_frame
        self._on_exit = on_exit
        self._stream_limit_bytes = stream_limit_bytes

        self._proc: asyncio.subprocess.Process | None = None
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._ready_event = asyncio.Event()
        self._cmd_update_event = asyncio.Event()
        self._last_cmd_update_ts: float = 0.0
        self._cmd_update_count: int = 0
        self._closing_expected = False
        self.last_error: str | None = None
        self.recent_stderr: deque[str] = deque(maxlen=30)

    @property
    def proc(self) -> asyncio.subprocess.Process | None:
        return self._proc

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None and self._proc.returncode is None else None

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode if self._proc is not None else None

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(
        self,
        cmd: list[str],
        *,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        headless_notifications: bool = True,
    ) -> asyncio.subprocess.Process:
        """Spawn the subprocess and launch async stdout NDJSON reader & stderr drainer."""
        self._closing_expected = False
        self._ready_event.clear()
        self._cmd_update_event.clear()
        self._last_cmd_update_ts = 0.0
        self._cmd_update_count = 0
        self.last_error = None
        self.recent_stderr.clear()

        child_env = dict(os.environ) if env is None else dict(env)
        if headless_notifications:
            child_env.setdefault("LIFEOS_NOTIFICATION_CHANNEL", "headless")

        cwd_str = str(cwd) if cwd is not None else None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=cwd_str,
                env=child_env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=self._stream_limit_bytes,
            )
        except OSError as exc:
            raise RuntimeError(f"Failed to spawn {self.name!r} ({cmd[0]}): {exc}") from exc

        self._proc = proc
        self._stdout_task = asyncio.create_task(self._read_stdout(proc), name=f"{self.name}-stdout")
        self._stderr_task = asyncio.create_task(
            self._drain_stderr(proc), name=f"{self.name}-stderr"
        )
        return proc

    async def wait_ready(self, *, timeout: float = 2.0) -> bool:
        """Wait briefly for an omp `ready` frame (returns True if seen before timeout)."""
        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout=timeout)
            return True
        except TimeoutError:
            return False

    async def wait_mcp_settle(
        self,
        *,
        max_wait: float = 2.5,
        quiet_window: float = 0.45,
    ) -> None:
        """Wait briefly after `ready` for async MCP server connections to settle before Turn 1.

        In omp --mode=rpc, each MCP server emits `available_commands_update` as it connects.
        Waiting until updates go quiet avoids sending Turn 1 before MCP schemas are registered
        (which otherwise triggers tool misses and busts the prompt KV cache mid-turn).
        """
        if not self.is_running:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max_wait
        # Wait briefly for the first available_commands_update if it hasn't arrived yet
        if self._cmd_update_count == 0:
            self._cmd_update_event.clear()
            try:
                await asyncio.wait_for(self._cmd_update_event.wait(), timeout=min(0.8, max_wait))
            except TimeoutError:
                return
        while self.is_running:
            now = loop.time()
            remaining = deadline - now
            if remaining <= 0:
                return
            since_last = now - self._last_cmd_update_ts
            if since_last >= quiet_window:
                return
            wait_for = min(remaining, quiet_window - since_last)
            self._cmd_update_event.clear()
            try:
                await asyncio.wait_for(self._cmd_update_event.wait(), timeout=wait_for)
            except TimeoutError:
                if loop.time() - self._last_cmd_update_ts >= quiet_window:
                    return

    async def send_json(self, payload: dict[str, Any]) -> None:
        """Write one NDJSON frame to child stdin and drain."""
        if self._proc is None or self._proc.stdin is None or self._proc.returncode is not None:
            raise RuntimeError(f"RPC process for {self.name!r} is not running")
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        self._proc.stdin.write(line)
        await self._proc.stdin.drain()

    async def _read_stdout(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        reader_error: str | None = None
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
                    elif frame.get("type") == "available_commands_update":
                        self._last_cmd_update_ts = asyncio.get_running_loop().time()
                        self._cmd_update_count += 1
                        self._cmd_update_event.set()
                    if self._on_frame is not None:
                        self._on_frame(frame)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            reader_error = str(exc)
            self.last_error = reader_error
            log.warning("%s stdout reader error: %s", self.name, exc, exc_info=True)
        finally:
            unexpected = not self._closing_expected
            # Never orphan a live subprocess if the stdout reader aborted unexpectedly
            if unexpected and proc.returncode is None:
                if reader_error is not None:
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=3.0)
                    except TimeoutError:
                        proc.kill()
                        await proc.wait()
                else:
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                    except TimeoutError:
                        proc.terminate()
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=3.0)
                        except TimeoutError:
                            proc.kill()
                            await proc.wait()
            rc = proc.returncode
            # Unblock wait_ready() immediately if child exited during startup
            self._ready_event.set()
            if unexpected and self._on_exit is not None:
                self._on_exit(rc, reader_error)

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
                    self.recent_stderr.append(text)
                    log.debug("[%s stderr] %s", self.name, text)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _cancel_tasks(self) -> None:
        current = asyncio.current_task()
        for task in (self._stdout_task, self._stderr_task):
            if task is not None and task is not current and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._stdout_task = None
        self._stderr_task = None

    async def shutdown_eof(
        self,
        *,
        eof_timeout: float = 15.0,
        term_timeout: float = 5.0,
    ) -> int | None:
        """Close stdin (EOF) so omp runs session_shutdown, with SIGTERM/SIGKILL fallback.

        Keeps stdout draining to EOF while waiting and bounds total wait strictly under
        `RPC_SHUTDOWN_DEADLINE_S` (<30s) to align with omp v19.4.4's shutdown deadline.
        """
        proc = self._proc
        if proc is None:
            await self._cancel_tasks()
            return None

        # Keep combined EOF + SIGTERM wait strictly below omp's 30 s hard shutdown deadline.
        total = max(0.2, float(eof_timeout)) + max(0.2, float(term_timeout))
        if total > RPC_SHUTDOWN_DEADLINE_S:
            scale = RPC_SHUTDOWN_DEADLINE_S / total
            eof_timeout = max(0.2, float(eof_timeout) * scale)
            term_timeout = max(0.2, float(term_timeout) * scale)

        self._closing_expected = True
        try:
            if proc.returncode is None:
                if proc.stdin is not None and not proc.stdin.is_closing():
                    proc.stdin.close()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=eof_timeout)
                except TimeoutError:
                    log.warning(
                        "%s did not exit on EOF within %.1fs; terminating",
                        self.name,
                        eof_timeout,
                    )
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=term_timeout)
                    except TimeoutError:
                        proc.kill()
                        await proc.wait()
            # Drain any final stdout frames already buffered before cancelling reader tasks.
            if self._stdout_task is not None and not self._stdout_task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(self._stdout_task), timeout=1.0)
                except (TimeoutError, asyncio.CancelledError, Exception):
                    pass
            return proc.returncode
        finally:
            await self._cancel_tasks()
            self._proc = None
            self._closing_expected = False

    async def terminate(self, *, term_timeout: float = 3.0) -> int | None:
        """Force-stop subprocess (SIGTERM -> SIGKILL) and cancel reader tasks cleanly."""
        proc = self._proc
        self._closing_expected = True
        try:
            await self._cancel_tasks()
            if proc is not None and proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=term_timeout)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
            return proc.returncode if proc is not None else None
        finally:
            self._proc = None
            self._closing_expected = False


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

        self.state: str = "idle"
        self.last_outcome: str = "idle"
        self.busy: bool = False
        self.restart_count: int = 0
        self.turn_count: int = 0

        self.session_id: str | None = None
        self.session_file: str | None = None
        self.session_title: str | None = None
        self.started_at: datetime | None = None
        self.last_activity_at: datetime | None = None
        self.recent_turns: deque[dict[str, Any]] = deque(maxlen=20)
        self._active_turn: dict[str, Any] | None = None

        self._transport = OmpRpcTransport(
            name=spec.name,
            on_frame=self._handle_frame,
            on_exit=self._handle_exit,
        )
        self._idle_task: asyncio.Task[None] | None = None

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def proc(self) -> asyncio.subprocess.Process | None:
        return self._transport.proc

    @property
    def is_active(self) -> bool:
        return self.state == "active" and self._transport.is_running

    def record_restart(self) -> None:
        self.restart_count += 1

    def touch_activity(self) -> None:
        self.last_activity_at = datetime.now(timezone.utc)

    def _uses_rpc_ui(self) -> bool:
        if self.spec.kind == "chat":
            return True
        tool_set = {t.strip().lower() for t in (self.spec.tools or "").split(",") if t.strip()}
        return "ask" in tool_set

    def resolve_cmd(self, session_id: str) -> list[str]:
        if self._cmd_override is not None:
            return list(self._cmd_override)
        raw_bin = self.spec.resolved_bin()
        resolved = shutil.which(raw_bin) or raw_bin
        cmd = [
            resolved,
            "--rpc-ui" if self._uses_rpc_ui() else "--rpc",
            "--cwd",
            str(self.spec.cwd),
            "--name",
            self.spec.name,
            "--session-id",
            session_id,
        ]
        if self.spec.quiet:
            cmd.append("--quiet")
        if self.spec.config_overlay is not None:
            cmd.extend(["--config-overlay", str(self.spec.config_overlay)])
        if self.spec.skip_default_lifeos_prompt:
            cmd.append("--no-lifeos-prompt")
        cmd.extend(["--peers-role", self.spec.peers_role])
        if (
            self.spec.preamble is None
            and self.spec.preamble_file is not None
            and self.spec.preamble_file.is_file()
        ):
            cmd.extend(["--append-prompt-file", str(self.spec.preamble_file)])
        else:
            preamble = self.spec.resolved_preamble(self._default_preamble)
            if preamble:
                cmd.extend(["--append-prompt-text", preamble])
        cmd.extend(["--no-title", "--no-judge", "--no-spotlight"])
        if self.spec.tools:
            cmd.append(f"--tools={self.spec.tools}")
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
        resolved_title = self.session_title
        if not resolved_title and self.session_id:
            resolved_title = read_omp_session_titles().get(self.session_id)
        return {
            "name": self.spec.name,
            "kind": self.spec.kind,
            "enabled": self.spec.enabled,
            "start": self.spec.start,
            "unload_on_idle": self.spec.unload_on_idle,
            "peers_role": self.spec.peers_role,
            "approver": self.spec.approver,
            "restart_on_crash": self.spec.should_restart_on_crash,
            "restart_count": self.restart_count,
            "state": self.state,
            "lifecycle": self.last_outcome,
            "active": self.is_active,
            "busy": self.busy,
            "cwd": str(self.spec.cwd),
            "session_id": self.session_id,
            "session_title": resolved_title,
            "pid": self._transport.pid,
            "turn_count": self.turn_count,
            "started_at": iso_utc(self.started_at),
            "last_activity_at": iso_utc(self.last_activity_at),
            "uptime_s": uptime_s,
            "idle_remaining_s": idle_remaining_s,
        }

    def begin_turn_telemetry(
        self,
        *,
        req_id: str | None = None,
        call_id: str | None = None,
    ) -> None:
        """Start collecting per-turn latency, token, and tool metrics for the next RPC prompt."""
        now = datetime.now(timezone.utc)
        cleaned_cid = call_id.strip() if isinstance(call_id, str) and call_id.strip() else None
        self._active_turn = {
            "session": self.spec.name,
            "session_id": self.session_id,
            "call_id": cleaned_cid,
            "turn_id": self.turn_count + 1,
            "started_at": iso_utc(now),
            "_start_ts": now.timestamp(),
            "_saw_activity": False,
            "_req_id": req_id,
            "ttft_ms": None,
            "duration_ms": None,
            "input_tokens": 0,
            "cached_tokens": 0,
            "uncached_tokens": 0,
            "output_tokens": 0,
            "tool_calls": 0,
            "native_mcp_calls": 0,
            "bash_calls": 0,
            "advisor_yielded": 0,
            "status": "running",
        }

    def _finish_turn_telemetry(self, status: str) -> None:
        turn = self._active_turn
        if turn is None:
            return
        now_ts = datetime.now(timezone.utc).timestamp()
        start_ts = float(turn.pop("_start_ts", now_ts))
        turn.pop("_saw_activity", None)
        turn.pop("_req_id", None)
        turn["duration_ms"] = int(round(max(0.0, (now_ts - start_ts) * 1000.0)))
        turn["status"] = status.lower()
        self.recent_turns.append(turn)
        self._active_turn = None

    def _record_frame_telemetry(self, frame: dict[str, Any]) -> None:
        turn = self._active_turn
        if turn is None:
            return
        ftype = frame.get("type")
        if ftype in (
            "agent_start",
            "message_start",
            "message_update",
            "tool_execution_start",
            "message_end",
        ):
            turn["_saw_activity"] = True
        if ftype in ("message_update", "tool_execution_start") and turn["ttft_ms"] is None:
            now_ts = datetime.now(timezone.utc).timestamp()
            turn["ttft_ms"] = int(round(max(0.0, (now_ts - float(turn["_start_ts"])) * 1000.0)))
        if ftype == "tool_execution_start":
            tool_name = str(frame.get("toolName") or "")
            turn["tool_calls"] += 1
            if tool_name == "bash":
                turn["bash_calls"] += 1
            elif tool_name.startswith("mcp_") or tool_name.startswith(
                ("principal_", "peers_", "dagu_", "local_")
            ):
                turn["native_mcp_calls"] += 1
        elif ftype == "advisor_yielded":
            turn["advisor_yielded"] += 1
        elif ftype == "message_end":
            msg = frame.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                usage = msg.get("usage")
                if isinstance(usage, dict):
                    inp = int(usage.get("input") or usage.get("inputTokens") or 0)
                    cache_read = int(usage.get("cacheRead") or usage.get("cachedInputTokens") or 0)
                    cache_write = int(usage.get("cacheWrite") or 0)
                    out = int(usage.get("output") or usage.get("outputTokens") or 0)
                    turn["input_tokens"] += inp + cache_read + cache_write
                    turn["cached_tokens"] += cache_read
                    turn["uncached_tokens"] += inp + cache_write
                    turn["output_tokens"] += out
        elif ftype == "prompt_result":
            expected_id = turn.get("_req_id")
            frame_id = frame.get("id")
            if expected_id and frame_id and frame_id != expected_id:
                return
            self._finish_turn_telemetry(str(frame.get("status") or "completed"))
        elif (
            ftype == "agent_end"
            and frame.get("isTerminal") is not False
            and turn.get("_saw_activity")
        ):
            self._finish_turn_telemetry("completed")

    def telemetry_snapshot(self, *, limit: int = 20) -> list[dict[str, Any]]:
        items = list(self.recent_turns)[-limit:]
        if self._active_turn is not None:
            active = {k: v for k, v in self._active_turn.items() if not k.startswith("_")}
            items.append(active)
        return items

    def _handle_frame(self, frame: dict[str, Any]) -> None:
        raw_sfile = frame.get("sessionFile")
        if not isinstance(raw_sfile, str) or not raw_sfile.strip():
            data = frame.get("data")
            if isinstance(data, dict):
                raw_sfile = data.get("sessionFile")
        if isinstance(raw_sfile, str) and raw_sfile.strip():
            self.session_file = raw_sfile.strip()
        if frame.get("type") == "extension_ui_request" and frame.get("method") == "setTitle":
            raw_title = str(frame.get("title") or "").strip()
            if raw_title:
                self.session_title = raw_title
        self._record_frame_telemetry(frame)
        if self._on_frame is not None:
            self._on_frame(frame)

    def _handle_exit(self, rc: int | None, _reader_error: str | None) -> None:
        prev_state = self.state
        if prev_state in ("active", "waking", "retaining"):
            log.warning(
                "%s exited unexpectedly during %s (rc=%s); resetting to idle",
                self.spec.name,
                prev_state,
                rc,
            )
            self.state = "idle"
            self.last_outcome = "crashed"
            self.busy = False
            self.cancel_idle_timer()
            if self._on_unexpected_exit is not None:
                self._on_unexpected_exit(rc, prev_state)

    async def _cleanup_failed_start(self) -> None:
        try:
            await self._transport.terminate(term_timeout=3.0)
        finally:
            self.session_id = None
            self.session_file = None
            self.session_title = None
            self.started_at = None
            self.last_activity_at = None
            self.busy = False
            self.turn_count = 0
            self.state = "idle"
            self.last_outcome = "crashed"

    async def ensure_awake(self) -> bool:
        """Spawn the RPC subprocess if currently idle. Returns True if newly started."""
        if self.is_active:
            return False

        self.state = "waking"
        self.last_outcome = "waking"

        sid = str(uuid.uuid4())
        cmd = self.resolve_cmd(sid)
        env = sanitize_child_gateway_env(os.environ, role=self.spec.peers_role)
        if self.spec.quiet:
            env["OMP_VOICE"] = "0"
        env["PEERS_ROLE"] = self.spec.peers_role
        env["MYPAI_PRINCIPAL_SOURCE"] = self.spec.name
        env["MYPAI_PRINCIPAL_MODE"] = "headless"
        if self._uses_rpc_ui():
            env["MYPAI_RPC_FORM_BRIDGE"] = "1"
        else:
            env.pop("MYPAI_RPC_FORM_BRIDGE", None)
        env["LIFEOS_CWD"] = str(self.spec.cwd)
        env["LIFEOS_NOTIFICATION_CHANNEL"] = "headless"
        env["MYPAI_CALLER_SOURCE"] = f"{os.getpid()}/omp"
        env["MYPAI_CALLER_TYPE"] = "headless-harness"
        env["MYPAI_CALLER_LLM"] = "local"
        env["MYPAI_SESSION_ID"] = sid
        env["MYPAI_SESSION_NAME"] = self.spec.name
        env["PI_RPC_EMIT_TITLE"] = "1"

        cwd = str(self.spec.cwd) if self.spec.cwd.is_dir() else None
        log.info("Waking %s session=%s via %s", self.spec.name, sid, cmd[0])
        try:
            proc = await self._transport.start(cmd, cwd=cwd, env=env, headless_notifications=True)
            self.session_id = sid
            self.session_file = None
            self.session_title = None
            self.started_at = datetime.now(timezone.utc)
            self.last_activity_at = self.started_at
            self.turn_count = 0

            # Wait briefly for omp's startup `ready` frame (mock processes may omit it)
            if await self._transport.wait_ready(timeout=2.0) and self._cmd_override is None:
                # Allow async MCP server connections to settle before dispatching Turn 1
                await self._transport.wait_mcp_settle(max_wait=2.5, quiet_window=0.45)

            if proc.returncode is not None or self._transport.proc is not proc:
                raise RuntimeError(
                    f"Named session {self.spec.name!r} exited during startup (rc={proc.returncode})"
                )

            self.state = "active"
            self.last_outcome = "active"
            return True
        except BaseException:
            await self._cleanup_failed_start()
            raise

    async def send_rpc(self, payload: dict[str, Any]) -> None:
        await self._transport.send_json(payload)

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
        proc = self._transport.proc
        sid = self.session_id
        if proc is None or proc.returncode is not None:
            await self._transport.shutdown_eof(eof_timeout=1.0, term_timeout=1.0)
            self.state = "idle"
            self.last_outcome = "idle" if reason == "idle" else "stopped"
            return None

        try:
            await self._transport.shutdown_eof(eof_timeout=15.0, term_timeout=5.0)
        finally:
            self.session_id = None
            self.session_file = None
            self.session_title = None
            self.started_at = None
            self.last_activity_at = None
            self.busy = False
            self.turn_count = 0
            self.state = "idle"
            self.last_outcome = "idle" if reason == "idle" else "stopped"

        return sid
