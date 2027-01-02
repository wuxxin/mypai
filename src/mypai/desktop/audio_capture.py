"""Shared host-only PipeWire/MPRIS audio capture & transcription controller.

Deduplicates the microphone recording (``pw-record`` / ``parec``), MPRIS + PipeWire
sink auto-mute/restore, max-duration safety cap timer, and WAV finalization state
machine shared by:
- Channel 1: Desktop Dictate (``src/mypai/desktop/dictation.py``)
- Channel 2: Desktop Voice Note (``src/mypai/desktop/voice_note.py``)

STRICT SECURITY INVARIANTS:
- Audio capture MUST ONLY run on the host (never inside a sandbox container).
- Temporary WAV files live strictly inside ``0700`` ``$XDG_RUNTIME_DIR/mypai/dictation/``
  with ``0600`` permissions and are unlinked in ``finally:`` immediately after
  ``POST /v1/audio/dictations`` returns (success, error, cancellation, or shutdown).
- PipeWire sink mute state and previously-playing MPRIS players are restored
  idempotently in ``finally:`` on stop, error, safety-cap timeout, cancellation,
  or bridge shutdown.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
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
    expand_env_path,
)

log = logging.getLogger("mypai.desktop.audio_capture")

DEFAULT_MAX_CAPTURE_SECONDS = 180.0
DEFAULT_TRANSCRIPTION_TIMEOUT_SECONDS = 60.0
CAPTURE_SAMPLE_RATE = 16000
CAPTURE_CHANNELS = 1
CAPTURE_FORMAT = "s16"

DBUS_BUS_NAME = "org.freedesktop.DBus"
DBUS_OBJECT_PATH = "/org/freedesktop/DBus"
DBUS_INTERFACE = "org.freedesktop.DBus"
PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"

MPRIS_BUS_PREFIX = "org.mpris.MediaPlayer2."
MPRIS_OBJECT_PATH = "/org/mpris/MediaPlayer2"
MPRIS_PLAYER_INTERFACE = "org.mpris.MediaPlayer2.Player"

CommandRunner = Callable[[list[str], float], Awaitable[tuple[int, str, str]]]

__all__ = [
    "AudioCaptureError",
    "CAPTURE_CHANNELS",
    "CAPTURE_FORMAT",
    "CAPTURE_SAMPLE_RATE",
    "CommandRunner",
    "DBUS_BUS_NAME",
    "DBUS_INTERFACE",
    "DBUS_OBJECT_PATH",
    "DEFAULT_MAX_CAPTURE_SECONDS",
    "DEFAULT_TRANSCRIPTION_TIMEOUT_SECONDS",
    "DesktopAudioCaptureController",
    "DictationTranscript",
    "DictationTranscriptionClient",
    "MPRIS_BUS_PREFIX",
    "MPRIS_OBJECT_PATH",
    "MPRIS_PLAYER_INTERFACE",
    "MediaMuteController",
    "MediaMuteSnapshot",
    "PROPERTIES_INTERFACE",
    "PipeWireAudioRecorder",
    "SandboxForbiddenError",
    "default_audio_capture_runtime_dir",
    "ensure_host_audio_environment",
    "parse_wpctl_muted",
    "unwrap_dbus_variant",
]


class AudioCaptureError(RuntimeError):
    """Raised on local host audio capture or transcription pipeline errors."""


class SandboxForbiddenError(AudioCaptureError):
    """Raised if host-only audio capture is invoked inside a sandbox."""


def ensure_host_audio_environment() -> None:
    """Enforce that audio capture runs strictly on the host (never inside a sandbox)."""
    sandbox = (os.environ.get("SANDBOX") or os.environ.get("SANDBOX_NAME") or "").strip()
    if sandbox:
        raise SandboxForbiddenError(f"Host audio capture cannot run inside sandbox '{sandbox}'")


def default_audio_capture_runtime_dir() -> Path:
    """Return ``$XDG_RUNTIME_DIR/mypai/dictation`` (host runtime tmpfs)."""
    return expand_env_path("$XDG_RUNTIME_DIR/mypai/dictation")


def parse_wpctl_muted(stdout: str) -> bool:
    """Parse ``wpctl get-volume @DEFAULT_AUDIO_SINK@`` output (e.g. ``Volume: 0.65 [MUTED]``)."""
    return "[MUTED]" in (stdout or "").upper()


def unwrap_dbus_variant(value: Any) -> Any:
    """Unwrap nested ``dbus_fast.Variant`` wrappers into plain Python values."""
    while hasattr(value, "signature") and hasattr(value, "value"):
        value = value.value
    return value


@dataclass
class MediaMuteSnapshot:
    """Captured pre-capture audio state for guaranteed restoration in ``finally:``."""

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
                status = str(unwrap_dbus_variant(p_body[0]) if p_body else "").strip()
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
    """Records mono 16kHz s16 PCM WAV via ``pw-record`` (or ``parec``) inside ``0700`` runtime dir."""

    def __init__(
        self,
        *,
        runtime_dir: Path | None = None,
        which: Callable[[str], str | None] = shutil.which,
        process_spawner: Callable[..., Awaitable[Any]] | None = None,
    ) -> None:
        self._runtime_dir = (runtime_dir or default_audio_capture_runtime_dir()).expanduser()
        self._which = which
        self._spawner = process_spawner or asyncio.create_subprocess_exec
        self._proc: Any = None
        self._wav_path: Path | None = None
        self._backend: str | None = None

    @property
    def recording(self) -> bool:
        return self._proc is not None and getattr(self._proc, "returncode", None) is None

    @property
    def wav_path(self) -> Path | None:
        return self._wav_path

    @property
    def backend(self) -> str | None:
        return self._backend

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

    def _resolve_record_command(self, wav_path: Path) -> tuple[str, list[str]]:
        pw_record = self._which("pw-record")
        if pw_record:
            return (
                "pw-record",
                [
                    pw_record,
                    "--rate",
                    str(CAPTURE_SAMPLE_RATE),
                    "--channels",
                    str(CAPTURE_CHANNELS),
                    "--format",
                    CAPTURE_FORMAT,
                    str(wav_path),
                ],
            )
        parec = self._which("parec")
        if parec:
            return (
                "parec",
                [
                    parec,
                    f"--rate={CAPTURE_SAMPLE_RATE}",
                    f"--channels={CAPTURE_CHANNELS}",
                    "--format=s16le",
                    "--file-format=wav",
                    str(wav_path),
                ],
            )
        raise AudioCaptureError("Neither 'pw-record' nor 'parec' executable found on PATH")

    async def start(self) -> Path:
        """Start ``pw-record`` (or ``parec``) writing mono 16kHz s16 PCM WAV."""
        ensure_host_audio_environment()
        if self.recording:
            raise AudioCaptureError("Audio recording already in progress")

        wav_path = self._prepare_wav_path()
        try:
            backend, cmd = self._resolve_record_command(wav_path)
            proc = await self._spawner(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        except AudioCaptureError:
            with contextlib.suppress(OSError):
                wav_path.unlink(missing_ok=True)
            raise
        except Exception as exc:
            with contextlib.suppress(OSError):
                wav_path.unlink(missing_ok=True)
            raise AudioCaptureError(f"Failed to start audio recorder: {exc}") from exc
        except BaseException:
            with contextlib.suppress(OSError):
                wav_path.unlink(missing_ok=True)
            raise

        self._proc = proc
        self._wav_path = wav_path
        self._backend = backend
        return wav_path

    async def stop(self) -> Path | None:
        """Cleanly finalize WAV (SIGINT -> SIGTERM -> SIGKILL) and return WAV path."""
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
    """Reusable HTTP client posting WAV audio to ``POST /v1/audio/dictations``."""

    def __init__(
        self,
        *,
        router_base_url: str = DEFAULT_ROUTER_BASE_URL,
        http_client: httpx.AsyncClient | None = None,
        timeout: float = DEFAULT_TRANSCRIPTION_TIMEOUT_SECONDS,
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
                raise AudioCaptureError(
                    f"POST /v1/audio/dictations returned HTTP {resp.status_code}: {detail}"
                )
            body = resp.json()
            if not isinstance(body, dict):
                raise AudioCaptureError("POST /v1/audio/dictations returned non-object JSON")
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
        except AudioCaptureError:
            raise
        except Exception as exc:
            raise AudioCaptureError(f"Dictation transcription failed: {exc}") from exc
        finally:
            if owns_client:
                await client.aclose()


class DesktopAudioCaptureController:
    """Unified host audio capture state machine (mute -> record -> cap timer -> finalize -> transcribe -> unlink).

    Shared by Channel 1 (``DictationController``) and Channel 2 (``DesktopVoiceNoteController``)
    so PipeWire capture, MPRIS/sink muting, max-duration cap enforcement, cancellation rollback,
    and temp WAV deletion live in one single source of truth.
    """

    def __init__(
        self,
        *,
        label: str = "Audio capture",
        task_name: str = "mypai-audio-capture-safety-cap",
        media_mute: MediaMuteController | None = None,
        recorder: PipeWireAudioRecorder | None = None,
        transcriber: DictationTranscriptionClient | None = None,
        max_duration_seconds: float = DEFAULT_MAX_CAPTURE_SECONDS,
        on_state_changed: Callable[[bool], Any] | None = None,
        on_cap_reached: Callable[[], Awaitable[Any]] | None = None,
    ) -> None:
        self._label = label
        self._task_name = task_name
        self._media_mute = media_mute or MediaMuteController()
        self._recorder = recorder or PipeWireAudioRecorder()
        self._transcriber = transcriber or DictationTranscriptionClient()
        self._max_duration_seconds = max(1.0, float(max_duration_seconds))
        self._on_state_changed = on_state_changed
        self._on_cap_reached = on_cap_reached

        self._lock = asyncio.Lock()
        self._recording = False
        self._cap_task: asyncio.Task[None] | None = None

    @property
    def recording(self) -> bool:
        return self._recording

    @property
    def max_duration_seconds(self) -> float:
        return self._max_duration_seconds

    @property
    def recorder(self) -> PipeWireAudioRecorder:
        return self._recorder

    @property
    def media_mute(self) -> MediaMuteController:
        return self._media_mute

    @property
    def transcriber(self) -> DictationTranscriptionClient:
        return self._transcriber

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
                    "%s reached safety cap (%.0fs); stopping automatically",
                    self._label,
                    self._max_duration_seconds,
                )
                if self._on_cap_reached is not None:
                    await self._on_cap_reached()
                else:
                    await self.stop_and_transcribe()
        except asyncio.CancelledError:
            return

    async def start(self) -> tuple[bool, str | None]:
        """Start host-only media-muting capture. Returns ``(ok, error)``."""
        async with self._lock:
            if self._recording:
                return True, None
            ensure_host_audio_environment()
            try:
                await self._media_mute.mute_and_pause()
                await self._recorder.start()
            except Exception as exc:
                await self._media_mute.restore()
                self._emit_recording_state(False)
                return False, str(exc)
            except BaseException:
                await self._media_mute.restore()
                self._emit_recording_state(False)
                raise

            self._emit_recording_state(True)
            self._cap_task = asyncio.create_task(
                self._cap_timer_runner(),
                name=self._task_name,
            )
            return True, None

    async def stop_and_transcribe(
        self,
        *,
        language: str = "auto",
        style: str = "clean",
    ) -> tuple[bool, DictationTranscript | None, str | None]:
        """Stop capture, immediately restore media, transcribe WAV, and unlink WAV in ``finally:``.

        Returns ``(was_active, transcript_or_none, error_or_none)``.
        """
        wav_path: Path | None = None
        async with self._lock:
            if not self._recording and not self._recorder.recording:
                return False, None, None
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
                await self._media_mute.restore()
                self._emit_recording_state(False)

        if wav_path is None or not wav_path.is_file():
            return True, None, f"No recorded {self._label.lower()} audio found"

        try:
            transcript = await self._transcriber.transcribe_wav(
                wav_path,
                language=language,
                style=style,
            )
            return True, transcript, None
        except Exception as exc:
            log.warning("%s transcription failed: %s", self._label, exc)
            return True, None, str(exc)
        finally:
            # Strict security invariant: unlink temp WAV immediately after transcription returns
            with contextlib.suppress(OSError):
                wav_path.unlink(missing_ok=True)

    async def shutdown(self) -> None:
        """Abort any active recording, restoring media and unlinking temp WAV."""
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
