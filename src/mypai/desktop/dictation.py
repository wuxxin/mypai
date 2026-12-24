"""Host-only media-muting voice dictation pipeline for ``mypai-desktop-bridge``.

STRICT SECURITY INVARIANTS (Phase 18 §2):
- Dictation capture, clipboard write, and XDG ``RemoteDesktop`` paste MUST ONLY be
  initiated locally via host keyboard shortcut (``Ctrl+Alt+Space``) or native SNI
  tray menu — NEVER exposed over ``desktop-bridge.sock`` or callable by sandboxed
  agents.
- Temporary WAV files live strictly inside ``0700`` ``$XDG_RUNTIME_DIR/mypai/dictation/``
  and are unlinked in a ``finally:`` block immediately after ``POST /v1/audio/dictations``
  returns (success or error).
- PipeWire sink mute state and previously-playing MPRIS players are restored in
  ``finally:`` on stop, error, safety-cap timeout, or bridge shutdown.
- XDG ``org.freedesktop.portal.RemoteDesktop`` injects strictly a single
  ``Ctrl+V`` paste chord (evdev ``KEY_LEFTCTRL`` + ``KEY_V``) after ``wl-copy`` —
  NEVER arbitrary keystroke typing of model output — and persists only the opaque
  portal ``restore_token`` in ``0600`` ``$XDG_STATE_HOME/mypai/remote-desktop-token``.

Cleanly separates audio capture (``PipeWireAudioRecorder``), media mute/resume
(``MediaMuteController``), transcription (``DictationTranscriptionClient``), and
Wayland paste (``WaylandPasteController``) so Phase 19 voice-note ingestion can
reuse the transcription client directly.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
import shutil
import signal
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from mypai.defaults import (
    DEFAULT_ROUTER_BASE_URL,
    DEFAULT_STT_MODEL,
    default_xdg_state_home,
    expand_env_path,
)

log = logging.getLogger("mypai.desktop.dictation")

DEFAULT_MAX_DICTATION_SECONDS = 180.0
DEFAULT_DICTATION_TIMEOUT_SECONDS = 60.0
DICTATION_SAMPLE_RATE = 16000
DICTATION_CHANNELS = 1
DICTATION_FORMAT = "s16"

DBUS_BUS_NAME = "org.freedesktop.DBus"
DBUS_OBJECT_PATH = "/org/freedesktop/DBus"
DBUS_INTERFACE = "org.freedesktop.DBus"
PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"

MPRIS_BUS_PREFIX = "org.mpris.MediaPlayer2."
MPRIS_OBJECT_PATH = "/org/mpris/MediaPlayer2"
MPRIS_PLAYER_INTERFACE = "org.mpris.MediaPlayer2.Player"

PORTAL_BUS_NAME = "org.freedesktop.portal.Desktop"
PORTAL_OBJECT_PATH = "/org/freedesktop/portal/desktop"
PORTAL_REMOTE_DESKTOP_INTERFACE = "org.freedesktop.portal.RemoteDesktop"
PORTAL_REQUEST_INTERFACE = "org.freedesktop.portal.Request"
PORTAL_SESSION_INTERFACE = "org.freedesktop.portal.Session"
PORTAL_REQUEST_MATCH_RULE = (
    f"type='signal',sender='{PORTAL_BUS_NAME}',"
    f"interface='{PORTAL_REQUEST_INTERFACE}',member='Response'"
)

# RemoteDesktop device type bitmask: 1 = KEYBOARD ONLY (never pointer/touchscreen)
REMOTE_DESKTOP_DEVICE_KEYBOARD = 1
REMOTE_DESKTOP_PERSIST_UNTIL_REVOKED = 2

# Linux evdev keycodes (linux/input-event-codes.h) strictly for single Ctrl+V chord
EVDEV_KEY_LEFTCTRL = 29
EVDEV_KEY_V = 47
KEY_STATE_RELEASED = 0
KEY_STATE_PRESSED = 1

FALLBACK_COPY_NOTIFICATION_TITLE = "Dictation copied"
FALLBACK_COPY_NOTIFICATION_BODY = "Dictation copied — press Ctrl+V"

__all__ = [
    "DEFAULT_DICTATION_TIMEOUT_SECONDS",
    "DEFAULT_MAX_DICTATION_SECONDS",
    "DICTATION_CHANNELS",
    "DICTATION_FORMAT",
    "DICTATION_SAMPLE_RATE",
    "DictationController",
    "DictationError",
    "DictationResult",
    "DictationTranscript",
    "DictationTranscriptionClient",
    "EVDEV_KEY_LEFTCTRL",
    "EVDEV_KEY_V",
    "FALLBACK_COPY_NOTIFICATION_BODY",
    "FALLBACK_COPY_NOTIFICATION_TITLE",
    "MediaMuteController",
    "MediaMuteSnapshot",
    "PasteResult",
    "PipeWireAudioRecorder",
    "REMOTE_DESKTOP_DEVICE_KEYBOARD",
    "REMOTE_DESKTOP_PERSIST_UNTIL_REVOKED",
    "SandboxForbiddenError",
    "WaylandPasteController",
    "default_dictation_runtime_dir",
    "default_remote_desktop_token_path",
    "ensure_host_dictation_environment",
    "parse_wpctl_muted",
]


class DictationError(RuntimeError):
    """Raised on local dictation pipeline errors."""


class SandboxForbiddenError(DictationError):
    """Raised if host-only dictation is invoked inside a sandbox."""


def ensure_host_dictation_environment() -> None:
    """Enforce that voice dictation runs strictly on the host (never inside a sandbox)."""
    sandbox = (os.environ.get("SANDBOX") or os.environ.get("SANDBOX_NAME") or "").strip()
    if sandbox:
        raise SandboxForbiddenError(
            f"Voice dictation is host-only and cannot run inside sandbox '{sandbox}'"
        )


def default_dictation_runtime_dir() -> Path:
    """Return ``$XDG_RUNTIME_DIR/mypai/dictation`` (host runtime tmpfs)."""
    return expand_env_path("$XDG_RUNTIME_DIR/mypai/dictation")


def default_remote_desktop_token_path() -> Path:
    """Return ``$XDG_STATE_HOME/mypai/remote-desktop-token`` (0600 opaque portal restore token)."""
    return default_xdg_state_home() / "mypai" / "remote-desktop-token"


def parse_wpctl_muted(stdout: str) -> bool:
    """Parse ``wpctl get-volume @DEFAULT_AUDIO_SINK@`` output (e.g. ``Volume: 0.65 [MUTED]``)."""
    return "[MUTED]" in (stdout or "").upper()


def _unwrap_variant(value: Any) -> Any:
    while hasattr(value, "signature") and hasattr(value, "value"):
        value = value.value
    return value


@dataclass
class MediaMuteSnapshot:
    """Captured pre-dictation audio state for guaranteed restoration in ``finally:``."""

    sink_was_muted: bool = False
    sink_muted_by_us: bool = False
    paused_players: list[str] = field(default_factory=list)
    restored: bool = False


@dataclass(frozen=True)
class DictationTranscript:
    """Structured transcription result from ``POST /v1/audio/dictations``."""

    text: str
    raw_text: str
    cleanup_fallback: bool = False
    duration_s: float | None = None


@dataclass(frozen=True)
class PasteResult:
    """Result of copying cleaned text and attempting single Ctrl+V paste via RemoteDesktop."""

    copied: bool
    pasted: bool
    fallback_reason: str | None = None


@dataclass(frozen=True)
class DictationResult:
    """End-to-end result of one dictation toggle/stop cycle."""

    ok: bool
    text: str = ""
    raw_text: str = ""
    copied: bool = False
    pasted: bool = False
    fallback_notified: bool = False
    error: str | None = None


CommandRunner = Callable[[list[str], float], Awaitable[tuple[int, str, str]]]


async def _default_run_command(cmd: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        return 124, "", "command timed out"
    return (
        proc.returncode if proc.returncode is not None else 1,
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
    )


class MediaMuteController:
    """Snapshots and pauses active MPRIS players + mutes PipeWire default sink, then restores cleanly."""

    def __init__(
        self,
        *,
        bus_getter: Callable[[], Any] | None = None,
        command_runner: CommandRunner | None = None,
        which: Callable[[str], str | None] = shutil.which,
        timeout: float = 2.0,
    ) -> None:
        self._bus_getter = bus_getter
        self._run_cmd = command_runner or _default_run_command
        self._which = which
        self._timeout = max(0.2, float(timeout))
        self._snapshot: MediaMuteSnapshot | None = None

    @property
    def active_snapshot(self) -> MediaMuteSnapshot | None:
        return self._snapshot

    async def _list_playing_mpris_players(self, bus: Any) -> list[str]:
        from dbus_fast import Message, MessageFlag, MessageType

        list_msg = Message(
            destination=DBUS_BUS_NAME,
            path=DBUS_OBJECT_PATH,
            interface=DBUS_INTERFACE,
            member="ListNames",
            flags=MessageFlag.NO_AUTOSTART,
        )
        reply = await asyncio.wait_for(bus.call(list_msg), timeout=self._timeout)
        if getattr(reply, "message_type", None) != MessageType.METHOD_RETURN:
            return []
        body = getattr(reply, "body", None) or []
        names = body[0] if body and isinstance(body[0], (list, tuple)) else []
        mpris_names = [
            str(n) for n in names if isinstance(n, str) and n.startswith(MPRIS_BUS_PREFIX)
        ]

        playing: list[str] = []
        for player_bus in mpris_names:
            try:
                prop_msg = Message(
                    destination=player_bus,
                    path=MPRIS_OBJECT_PATH,
                    interface=PROPERTIES_INTERFACE,
                    member="Get",
                    signature="ss",
                    body=[MPRIS_PLAYER_INTERFACE, "PlaybackStatus"],
                    flags=MessageFlag.NO_AUTOSTART,
                )
                p_reply = await asyncio.wait_for(bus.call(prop_msg), timeout=self._timeout)
                if getattr(p_reply, "message_type", None) != MessageType.METHOD_RETURN:
                    continue
                p_body = getattr(p_reply, "body", None) or []
                status = str(_unwrap_variant(p_body[0]) if p_body else "").strip()
                if status == "Playing":
                    playing.append(player_bus)
            except Exception:
                continue
        return playing

    async def _mpris_call(self, bus: Any, player_bus: str, member: str) -> bool:
        from dbus_fast import Message, MessageFlag, MessageType

        try:
            msg = Message(
                destination=player_bus,
                path=MPRIS_OBJECT_PATH,
                interface=MPRIS_PLAYER_INTERFACE,
                member=member,
                flags=MessageFlag.NO_AUTOSTART,
            )
            reply = await asyncio.wait_for(bus.call(msg), timeout=self._timeout)
            return getattr(reply, "message_type", None) == MessageType.METHOD_RETURN
        except Exception:
            return False

    async def mute_and_pause(self) -> MediaMuteSnapshot:
        """Snapshot playing MPRIS players + PipeWire sink mute, pause players, and mute sink."""
        snap = MediaMuteSnapshot()
        self._snapshot = snap

        # 1. Pause only MPRIS players currently in PlaybackStatus == "Playing"
        bus = self._bus_getter() if self._bus_getter is not None else None
        if bus is not None and hasattr(bus, "call"):
            with contextlib.suppress(Exception):
                playing = await self._list_playing_mpris_players(bus)
                for player in playing:
                    if await self._mpris_call(bus, player, "Pause"):
                        snap.paused_players.append(player)

        # 2. Snapshot PipeWire @DEFAULT_AUDIO_SINK@ mute state and mute it
        wpctl = self._which("wpctl")
        if wpctl:
            with contextlib.suppress(Exception):
                rc, stdout, _stderr = await self._run_cmd(
                    [wpctl, "get-volume", "@DEFAULT_AUDIO_SINK@"], self._timeout
                )
                if rc == 0:
                    snap.sink_was_muted = parse_wpctl_muted(stdout)
                if not snap.sink_was_muted:
                    rc_mute, _o, _e = await self._run_cmd(
                        [wpctl, "set-mute", "@DEFAULT_AUDIO_SINK@", "1"], self._timeout
                    )
                    if rc_mute == 0:
                        snap.sink_muted_by_us = True
        return snap

    async def restore(self) -> MediaMuteSnapshot | None:
        """Idempotently restore PipeWire mute state and resume only previously-playing MPRIS players."""
        snap = self._snapshot
        if snap is None or snap.restored:
            return snap
        snap.restored = True
        self._snapshot = None

        # 1. Restore PipeWire sink mute state ONLY if we muted it
        if snap.sink_muted_by_us and not snap.sink_was_muted:
            wpctl = self._which("wpctl")
            if wpctl:
                with contextlib.suppress(Exception):
                    await self._run_cmd(
                        [wpctl, "set-mute", "@DEFAULT_AUDIO_SINK@", "0"], self._timeout
                    )

        # 2. Resume ONLY players we paused
        bus = self._bus_getter() if self._bus_getter is not None else None
        if bus is not None and hasattr(bus, "call"):
            for player in snap.paused_players:
                with contextlib.suppress(Exception):
                    await self._mpris_call(bus, player, "Play")
        return snap


class PipeWireAudioRecorder:
    """Records mono 16kHz s16 PCM WAV via ``pw-record`` strictly inside ``0700`` runtime dir."""

    def __init__(
        self,
        *,
        runtime_dir: Path | None = None,
        which: Callable[[str], str | None] = shutil.which,
        process_spawner: Callable[..., Awaitable[Any]] | None = None,
    ) -> None:
        self._runtime_dir = (runtime_dir or default_dictation_runtime_dir()).expanduser()
        self._which = which
        self._spawner = process_spawner or asyncio.create_subprocess_exec
        self._proc: Any = None
        self._wav_path: Path | None = None

    @property
    def recording(self) -> bool:
        return self._proc is not None and getattr(self._proc, "returncode", None) is None

    @property
    def wav_path(self) -> Path | None:
        return self._wav_path

    def _prepare_wav_path(self) -> Path:
        self._runtime_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self._runtime_dir, 0o700)
        fd, raw_path = tempfile.mkstemp(
            prefix="dictation-",
            suffix=".wav",
            dir=str(self._runtime_dir),
        )
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        return Path(raw_path)

    async def start(self) -> Path:
        """Start ``pw-record --rate 16000 --channels 1 --format s16 <wav_path>``."""
        ensure_host_dictation_environment()
        if self.recording:
            raise DictationError("Dictation recording already in progress")

        pw_record = self._which("pw-record")
        if not pw_record:
            raise DictationError("'pw-record' executable not found on PATH")

        wav_path = self._prepare_wav_path()
        cmd = [
            pw_record,
            "--rate",
            str(DICTATION_SAMPLE_RATE),
            "--channels",
            str(DICTATION_CHANNELS),
            "--format",
            DICTATION_FORMAT,
            str(wav_path),
        ]
        try:
            proc = await self._spawner(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        except Exception as exc:
            with contextlib.suppress(OSError):
                wav_path.unlink(missing_ok=True)
            raise DictationError(f"Failed to start pw-record: {exc}") from exc
        except BaseException:
            with contextlib.suppress(OSError):
                wav_path.unlink(missing_ok=True)
            raise

        self._proc = proc
        self._wav_path = wav_path
        return wav_path

    async def stop(self) -> Path | None:
        """Cleanly terminate ``pw-record`` (SIGINT -> SIGTERM -> SIGKILL) and return WAV path."""
        proc = self._proc
        wav_path = self._wav_path
        if proc is None:
            self._wav_path = None
            return wav_path

        try:
            if getattr(proc, "returncode", None) is None:
                with contextlib.suppress(ProcessLookupError, AttributeError):
                    proc.send_signal(signal.SIGINT)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError, AttributeError):
                        proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except TimeoutError:
                        with contextlib.suppress(ProcessLookupError, AttributeError):
                            proc.kill()
                        with contextlib.suppress(Exception):
                            await proc.wait()
        except BaseException:
            if getattr(proc, "returncode", None) is None:
                with contextlib.suppress(ProcessLookupError, AttributeError):
                    proc.kill()
            if wav_path is not None:
                with contextlib.suppress(OSError):
                    wav_path.unlink(missing_ok=True)
            self._proc = None
            self._wav_path = None
            raise

        self._proc = None
        self._wav_path = None
        return wav_path


class DictationTranscriptionClient:
    """Reusable HTTP client posting WAV audio to ``POST /v1/audio/dictations`` (Phase 18 + 19 seam)."""

    def __init__(
        self,
        *,
        router_base_url: str = DEFAULT_ROUTER_BASE_URL,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = DEFAULT_DICTATION_TIMEOUT_SECONDS,
        client_id: str = "mypai-desktop-bridge",
    ) -> None:
        base = router_base_url.rstrip("/")
        if not base.endswith("/v1"):
            base = f"{base}/v1"
        self._base_url = base
        self._http_client = http_client
        self._timeout = max(5.0, float(timeout))
        self._client_id = client_id

    async def transcribe_wav(
        self,
        wav_path: Path,
        *,
        language: str = "auto",
        style: str = "clean",
        model: str = DEFAULT_STT_MODEL,
    ) -> DictationTranscript:
        """Upload WAV audio to ``POST /v1/audio/dictations`` and return cleaned transcript."""
        audio_bytes = wav_path.read_bytes()
        if not audio_bytes:
            return DictationTranscript(text="", raw_text="")

        url = f"{self._base_url}/audio/dictations"
        files = {"file": (wav_path.name, audio_bytes, "audio/wav")}
        data = {"model": model, "language": language, "style": style}
        headers = {"X-Client-Id": self._client_id}

        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient(timeout=self._timeout)
        try:
            resp = await client.post(
                url,
                files=files,
                data=data,
                headers=headers,
                timeout=self._timeout,
            )
            if resp.status_code >= 400:
                detail = resp.text[:240].strip()
                raise DictationError(
                    f"POST /v1/audio/dictations returned HTTP {resp.status_code}: {detail}"
                )
            body = resp.json()
            if not isinstance(body, dict):
                raise DictationError("POST /v1/audio/dictations returned non-object JSON")
            text = str(body.get("text") or "").strip()
            raw_text = str(body.get("raw_text") or text).strip()
            cleanup_fallback = bool(body.get("cleanup_fallback", False))
            dur = body.get("duration_s")
            if dur is None:
                dur = body.get("duration")
            duration_s = float(dur) if isinstance(dur, (int, float)) else None
            return DictationTranscript(
                text=text,
                raw_text=raw_text,
                cleanup_fallback=cleanup_fallback,
                duration_s=duration_s,
            )
        except DictationError:
            raise
        except Exception as exc:
            raise DictationError(f"Dictation transcription failed: {exc}") from exc
        finally:
            if owns_client:
                await client.aclose()


class WaylandPasteController:
    """Copies cleaned text via ``wl-copy`` and triggers strictly a single ``Ctrl+V`` via XDG RemoteDesktop.

    Security invariant: NEVER types arbitrary characters from model output. Only
    hardcoded evdev ``KEY_LEFTCTRL`` (29) + ``KEY_V`` (47) press/release events are
    ever sent over ``org.freedesktop.portal.RemoteDesktop``, and only an opaque
    portal ``restore_token`` is persisted in ``0600`` ``remote-desktop-token``.
    """

    def __init__(
        self,
        *,
        bus_getter: Callable[[], Any] | None = None,
        match_adder: Callable[[str], Awaitable[bool]] | None = None,
        match_remover: Callable[[str], Awaitable[None]] | None = None,
        token_path: Path | None = None,
        which: Callable[[str], str | None] = shutil.which,
        wl_copy_runner: Callable[[str], Awaitable[bool]] | None = None,
        portal_timeout: float = 15.0,
    ) -> None:
        self._bus_getter = bus_getter
        self._match_adder = match_adder
        self._match_remover = match_remover
        self._token_path = (token_path or default_remote_desktop_token_path()).expanduser()
        self._which = which
        self._wl_copy_runner = wl_copy_runner
        self._portal_timeout = max(1.0, float(portal_timeout))

    @property
    def token_path(self) -> Path:
        return self._token_path

    def read_restore_token(self) -> str | None:
        try:
            if self._token_path.is_file():
                tok = self._token_path.read_text(encoding="utf-8").strip()
                return tok or None
        except OSError:
            return None
        return None

    def write_restore_token(self, token: str) -> None:
        cleaned = token.strip()
        if not cleaned:
            return
        self._token_path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(self._token_path.parent, 0o700)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".remote-desktop-token.",
            dir=str(self._token_path.parent),
        )
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(cleaned + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self._token_path)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)
            raise

    async def copy_to_wayland_clipboard(self, text: str) -> bool:
        """Copy *text* into the Wayland clipboard via ``wl-copy`` (passing bytes on stdin)."""
        if self._wl_copy_runner is not None:
            return await self._wl_copy_runner(text)
        wl_copy = self._which("wl-copy")
        if not wl_copy:
            return False
        try:
            proc = await asyncio.create_subprocess_exec(
                wl_copy,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.communicate(text.encode("utf-8")), timeout=5.0)
            return proc.returncode == 0
        except Exception as exc:
            log.warning("wl-copy failed: %s", exc)
            return False

    async def send_ctrl_v_via_portal(self) -> tuple[bool, str | None]:
        """Request XDG RemoteDesktop keyboard access and emit strictly a single ``Ctrl+V`` chord."""
        bus = self._bus_getter() if self._bus_getter is not None else None
        if bus is None or not hasattr(bus, "call"):
            return False, "session D-Bus unavailable"

        from dbus_fast import Message, MessageFlag, MessageType, Variant

        pending: dict[str, asyncio.Future[tuple[int, dict[str, Any]]]] = {}
        session_handle: str | None = None
        match_added = False
        handler_attached = False

        def _on_signal(msg: Any) -> bool | None:
            if getattr(msg, "message_type", None) != MessageType.SIGNAL:
                return None
            if (
                getattr(msg, "interface", None) == PORTAL_REQUEST_INTERFACE
                and getattr(msg, "member", None) == "Response"
            ):
                path = str(getattr(msg, "path", "") or "")
                fut = pending.get(path)
                body = getattr(msg, "body", None) or []
                if fut is not None and not fut.done() and len(body) >= 2:
                    code = int(_unwrap_variant(body[0]))
                    res = _unwrap_variant(body[1])
                    fut.set_result((code, res if isinstance(res, dict) else {}))
            return None

        def _predict_req(handle_token: str) -> str | None:
            unique = str(getattr(bus, "unique_name", "") or "").strip()
            if not unique:
                return None
            sender = unique.lstrip(":").replace(".", "_")
            return f"/org/freedesktop/portal/desktop/request/{sender}/{handle_token}"

        async def _portal_call(
            member: str,
            signature: str,
            body: list[Any],
            handle_token: str,
        ) -> tuple[int, dict[str, Any]]:
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[tuple[int, dict[str, Any]]] = loop.create_future()
            paths: list[str] = []
            pred = _predict_req(handle_token)
            if pred:
                pending[pred] = fut
                paths.append(pred)
            msg = Message(
                destination=PORTAL_BUS_NAME,
                path=PORTAL_OBJECT_PATH,
                interface=PORTAL_REMOTE_DESKTOP_INTERFACE,
                member=member,
                signature=signature,
                body=body,
                flags=MessageFlag.NO_AUTOSTART,
            )
            try:
                reply = await asyncio.wait_for(bus.call(msg), timeout=5.0)
                if getattr(reply, "message_type", None) != MessageType.METHOD_RETURN:
                    err = str(getattr(reply, "error_name", "") or "D-Bus error")
                    raise RuntimeError(f"RemoteDesktop.{member} failed ({err})")
                rep_body = getattr(reply, "body", None) or []
                req_path = str(rep_body[0]) if rep_body else ""
                if req_path and req_path not in pending and not fut.done():
                    pending[req_path] = fut
                    paths.append(req_path)
                return await asyncio.wait_for(fut, timeout=self._portal_timeout)
            finally:
                for p in paths:
                    pending.pop(p, None)

        async def _send_key(keycode: int, state: int) -> None:
            assert session_handle is not None
            msg = Message(
                destination=PORTAL_BUS_NAME,
                path=PORTAL_OBJECT_PATH,
                interface=PORTAL_REMOTE_DESKTOP_INTERFACE,
                member="NotifyKeyboardKeycode",
                signature="oa{sv}iu",
                body=[session_handle, {}, int(keycode), int(state)],
                flags=MessageFlag.NO_AUTOSTART,
            )
            reply = await asyncio.wait_for(bus.call(msg), timeout=2.0)
            if getattr(reply, "message_type", None) != MessageType.METHOD_RETURN:
                err = str(getattr(reply, "error_name", "") or "D-Bus error")
                raise RuntimeError(f"NotifyKeyboardKeycode failed ({err})")

        try:
            if self._match_adder is not None:
                match_added = await self._match_adder(PORTAL_REQUEST_MATCH_RULE)
            if hasattr(bus, "add_message_handler"):
                bus.add_message_handler(_on_signal)
                handler_attached = True

            # 1. CreateSession
            t1 = f"mypai_rd_create_{secrets.token_hex(6)}"
            s1 = f"mypai_rd_sess_{secrets.token_hex(6)}"
            c1, r1 = await _portal_call(
                "CreateSession",
                "a{sv}",
                [
                    {
                        "handle_token": Variant("s", t1),
                        "session_handle_token": Variant("s", s1),
                    }
                ],
                t1,
            )
            if c1 != 0:
                return False, f"RemoteDesktop CreateSession declined (code={c1})"
            raw_sh = _unwrap_variant(r1.get("session_handle"))
            if not raw_sh:
                return False, "RemoteDesktop returned empty session_handle"
            session_handle = str(raw_sh)

            # 2. SelectDevices (KEYBOARD ONLY + persist_mode=2 + optional restore_token)
            t2 = f"mypai_rd_sel_{secrets.token_hex(6)}"
            sel_opts: dict[str, Any] = {
                "handle_token": Variant("s", t2),
                "types": Variant("u", REMOTE_DESKTOP_DEVICE_KEYBOARD),
                "persist_mode": Variant("u", REMOTE_DESKTOP_PERSIST_UNTIL_REVOKED),
            }
            saved_token = self.read_restore_token()
            if saved_token:
                sel_opts["restore_token"] = Variant("s", saved_token)
            c2, _r2 = await _portal_call("SelectDevices", "oa{sv}", [session_handle, sel_opts], t2)
            if c2 != 0:
                return False, f"RemoteDesktop SelectDevices declined (code={c2})"

            # 3. Start
            t3 = f"mypai_rd_start_{secrets.token_hex(6)}"
            c3, r3 = await _portal_call(
                "Start",
                "osa{sv}",
                [session_handle, "", {"handle_token": Variant("s", t3)}],
                t3,
            )
            if c3 != 0:
                return False, f"RemoteDesktop Start declined (code={c3})"

            new_token = _unwrap_variant(r3.get("restore_token"))
            if isinstance(new_token, str) and new_token.strip():
                with contextlib.suppress(OSError):
                    self.write_restore_token(new_token.strip())

            devices_mask = int(_unwrap_variant(r3.get("devices")) or 0)
            if not (devices_mask & REMOTE_DESKTOP_DEVICE_KEYBOARD):
                return False, "RemoteDesktop keyboard permission not granted"

            # 4. Strictly emit single Ctrl+V paste chord (never arbitrary text typing)
            await _send_key(EVDEV_KEY_LEFTCTRL, KEY_STATE_PRESSED)
            await _send_key(EVDEV_KEY_V, KEY_STATE_PRESSED)
            await _send_key(EVDEV_KEY_V, KEY_STATE_RELEASED)
            await _send_key(EVDEV_KEY_LEFTCTRL, KEY_STATE_RELEASED)
            return True, None
        except Exception as exc:
            log.debug("RemoteDesktop Ctrl+V paste unavailable: %s", exc)
            return False, str(exc)
        finally:
            if session_handle is not None:
                with contextlib.suppress(Exception):
                    close_msg = Message(
                        destination=PORTAL_BUS_NAME,
                        path=session_handle,
                        interface=PORTAL_SESSION_INTERFACE,
                        member="Close",
                        flags=MessageFlag.NO_AUTOSTART,
                    )
                    await asyncio.wait_for(bus.call(close_msg), timeout=1.0)
            if handler_attached and hasattr(bus, "remove_message_handler"):
                with contextlib.suppress(Exception):
                    bus.remove_message_handler(_on_signal)
            if match_added and self._match_remover is not None:
                with contextlib.suppress(Exception):
                    await self._match_remover(PORTAL_REQUEST_MATCH_RULE)

    async def paste_text(self, text: str) -> PasteResult:
        """Copy *text* via ``wl-copy``, then attempt a single ``Ctrl+V`` via XDG RemoteDesktop."""
        copied = await self.copy_to_wayland_clipboard(text)
        if not copied:
            return PasteResult(copied=False, pasted=False, fallback_reason="wl-copy unavailable")
        pasted, reason = await self.send_ctrl_v_via_portal()
        return PasteResult(copied=True, pasted=pasted, fallback_reason=reason)


class DictationController:
    """Local toggle controller coordinating media mute, PipeWire capture, STT cleanup & paste."""

    def __init__(
        self,
        *,
        media_mute: MediaMuteController | None = None,
        recorder: PipeWireAudioRecorder | None = None,
        transcriber: DictationTranscriptionClient | None = None,
        paster: WaylandPasteController | None = None,
        max_duration_seconds: float = DEFAULT_MAX_DICTATION_SECONDS,
        on_state_changed: Callable[[bool], Any] | None = None,
        on_notify: Callable[[str, str], Awaitable[Any]] | None = None,
    ) -> None:
        self._media_mute = media_mute or MediaMuteController()
        self._recorder = recorder or PipeWireAudioRecorder()
        self._transcriber = transcriber or DictationTranscriptionClient()
        self._paster = paster or WaylandPasteController()
        self._max_duration_seconds = max(1.0, float(max_duration_seconds))
        self._on_state_changed = on_state_changed
        self._on_notify = on_notify

        self._lock = asyncio.Lock()
        self._recording = False
        self._cap_task: asyncio.Task[None] | None = None

    @property
    def recording(self) -> bool:
        return self._recording

    @property
    def max_duration_seconds(self) -> float:
        return self._max_duration_seconds

    def _emit_recording_state(self, active: bool) -> None:
        self._recording = active
        if self._on_state_changed is not None:
            with contextlib.suppress(Exception):
                self._on_state_changed(active)

    def _cancel_cap_timer(self) -> None:
        task = self._cap_task
        self._cap_task = None
        if task is not None and not task.done():
            current = asyncio.current_task()
            if task is not current:
                task.cancel()

    async def _cap_timer_runner(self) -> None:
        try:
            await asyncio.sleep(self._max_duration_seconds)
            if self._recording:
                log.info(
                    "Dictation reached safety cap (%.0fs); stopping automatically",
                    self._max_duration_seconds,
                )
                await self.stop()
        except asyncio.CancelledError:
            return

    async def toggle(self) -> DictationResult:
        """Toggle voice dictation: Press 1 starts recording, Press 2 stops, transcribes & pastes."""
        if not self._recording:
            return await self.start()
        return await self.stop()

    async def start(self) -> DictationResult:
        """Start media-muting dictation capture (Press 1)."""
        async with self._lock:
            if self._recording:
                return DictationResult(ok=True)
            ensure_host_dictation_environment()
            try:
                await self._media_mute.mute_and_pause()
                await self._recorder.start()
            except Exception as exc:
                await self._media_mute.restore()
                self._emit_recording_state(False)
                if self._on_notify is not None:
                    with contextlib.suppress(Exception):
                        await self._on_notify("Dictation unavailable", str(exc))
                return DictationResult(ok=False, error=str(exc))
            except BaseException:
                await self._media_mute.restore()
                self._emit_recording_state(False)
                raise

            self._emit_recording_state(True)
            self._cap_task = asyncio.create_task(
                self._cap_timer_runner(),
                name="mypai-dictation-safety-cap",
            )
            return DictationResult(ok=True)

    async def stop(self) -> DictationResult:
        """Stop capture, immediately restore media/mute, transcribe, unlink WAV, and paste."""
        wav_path: Path | None = None
        async with self._lock:
            if not self._recording and not self._recorder.recording:
                return DictationResult(ok=True)
            self._cancel_cap_timer()
            wav_hint = self._recorder.wav_path
            try:
                wav_path = await self._recorder.stop()
            except BaseException:
                if wav_hint is not None:
                    with contextlib.suppress(OSError):
                        wav_hint.unlink(missing_ok=True)
                raise
            finally:
                # Guaranteed immediate media & tray state restoration on stop or error
                await self._media_mute.restore()
                self._emit_recording_state(False)

        if wav_path is None or not wav_path.is_file():
            return DictationResult(ok=False, error="No recorded dictation audio found")

        try:
            transcript = await self._transcriber.transcribe_wav(wav_path)
        except Exception as exc:
            log.warning("Dictation transcription failed: %s", exc)
            if self._on_notify is not None:
                with contextlib.suppress(Exception):
                    await self._on_notify("Dictation failed", str(exc))
            return DictationResult(ok=False, error=str(exc))
        finally:
            # Strict invariant: unlink temp WAV immediately after /v1/audio/dictations returns
            with contextlib.suppress(OSError):
                wav_path.unlink(missing_ok=True)

        cleaned = transcript.text.strip()
        if not cleaned:
            return DictationResult(ok=True, text="", raw_text=transcript.raw_text)

        paste_res = await self._paster.paste_text(cleaned)
        fallback_notified = False
        if paste_res.copied and not paste_res.pasted and self._on_notify is not None:
            with contextlib.suppress(Exception):
                await self._on_notify(
                    FALLBACK_COPY_NOTIFICATION_TITLE,
                    FALLBACK_COPY_NOTIFICATION_BODY,
                )
                fallback_notified = True

        return DictationResult(
            ok=paste_res.copied,
            text=cleaned,
            raw_text=transcript.raw_text,
            copied=paste_res.copied,
            pasted=paste_res.pasted,
            fallback_notified=fallback_notified,
            error=None if paste_res.copied else (paste_res.fallback_reason or "clipboard failed"),
        )

    async def shutdown(self) -> None:
        """Abort any active recording during bridge shutdown, restoring media and unlinking WAV."""
        async with self._lock:
            self._cancel_cap_timer()
            wav_path: Path | None = self._recorder.wav_path
            try:
                if self._recording or self._recorder.recording:
                    stopped_path = await self._recorder.stop()
                    if stopped_path is not None:
                        wav_path = stopped_path
            finally:
                await self._media_mute.restore()
                self._emit_recording_state(False)
                if wav_path is not None:
                    with contextlib.suppress(OSError):
                        wav_path.unlink(missing_ok=True)
