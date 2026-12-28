"""Host-only PipeWire + MPRIS mute voice-note controller (Phase 21 extracted module).

Cleanly extracted from retired ``attention_gui.py`` so ``mypai-desktop-bridge``
handles ``Super+Shift+E`` (Voice Mode 2: Inbound Voice Note) with zero GTK4
dependency.

SECURITY INVARIANTS:
- Microphone capture MUST ONLY be initiated locally from host keyboard shortcut
  (``Super+Shift+E``), GNOME top-bar indicator, or SNI tray — NEVER exposed over
  ``desktop-bridge.sock`` or ``/v1/*``.
- Temporary WAV files live strictly inside ``0700`` ``$XDG_RUNTIME_DIR/mypai/dictation/``
  and are unlinked in ``finally:`` immediately after transcription returns.
- PipeWire sink mute state and previously-playing MPRIS players are restored in
  ``finally:`` on stop, error, safety-cap timeout, or shutdown.
- When a desktop voice note routes to ``chat`` (``surface="gnome-webview"``),
  automatically pops open the Quake dropdown console (``mypai-dropdown``) via
  D-Bus if currently closed (Target Architecture §8 zone 4).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mypai.desktop.dictation import (
    DEFAULT_MAX_DICTATION_SECONDS,
    DictationTranscriptionClient,
    MediaMuteController,
    PipeWireAudioRecorder,
    ensure_host_dictation_environment,
)

log = logging.getLogger("mypai.desktop.voice_note")

VOICE_NOTE_SURFACE = "gnome-webview"

__all__ = [
    "DesktopVoiceNoteController",
    "VOICE_NOTE_SURFACE",
    "VoiceNoteCaptureResult",
    "format_voice_note_receipt",
]


@dataclass(frozen=True)
class VoiceNoteCaptureResult:
    """Result of one host-local voice-note start/stop & Gateway routing cycle."""

    ok: bool
    recording: bool = False
    transcript: str = ""
    raw_text: str = ""
    route: str = ""
    target_entity_id: str | None = None
    auto_filed: bool = False
    detail: str = ""
    error: str | None = None
    dropdown_opened: bool = False


def format_voice_note_receipt(result: VoiceNoteCaptureResult) -> str:
    """Format a concise non-noisy confirmation string for a routed desktop voice note."""
    if not result.ok:
        return f"Voice note failed: {result.error or 'unknown error'}"
    if result.recording:
        return "Recording voice note… press Super+Shift+E again to stop"
    if not result.transcript:
        return "Voice note empty — nothing sent"
    route_labels = {
        "board": "Work Board",
        "wish": "UI Wish Queue",
        "note": "LifeOS Note",
        "chat": "Unified Chat",
    }
    label = route_labels.get(result.route, result.route or "Gateway")
    if result.target_entity_id:
        return f"Voice note -> {label} ({result.target_entity_id})"
    return f"Voice note -> {label}"


class DesktopVoiceNoteController:
    """Host-only voice-note recorder reusing PipeWire + MPRIS mute + ``/v1/audio/dictations``.

    When ``POST /v1/voice-notes`` routes to ``chat`` (``surface="gnome-webview"``),
    invokes ``on_open_dropdown("chat")`` to auto-pop the Quake dropdown console if closed.
    """

    def __init__(
        self,
        *,
        media_mute: MediaMuteController | None = None,
        recorder: PipeWireAudioRecorder | None = None,
        transcriber: DictationTranscriptionClient | None = None,
        on_submit: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]] | None = None,
        on_open_dropdown: Callable[[str], Awaitable[Any]] | None = None,
        max_duration_seconds: float = DEFAULT_MAX_DICTATION_SECONDS,
        on_state_changed: Callable[[bool], Any] | None = None,
        on_notify: Callable[[str, str], Awaitable[Any]] | None = None,
    ) -> None:
        self._media_mute = media_mute or MediaMuteController()
        self._recorder = recorder or PipeWireAudioRecorder()
        self._transcriber = transcriber or DictationTranscriptionClient()
        self._on_submit = on_submit
        self._on_open_dropdown = on_open_dropdown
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
                    "Voice note reached safety cap (%.0fs); stopping automatically",
                    self._max_duration_seconds,
                )
                await self.stop()
        except asyncio.CancelledError:
            return

    async def toggle(self) -> VoiceNoteCaptureResult:
        """Toggle voice-note recording: trigger 1 starts, trigger 2 stops, transcribes & routes."""
        if not self._recording:
            return await self.start()
        return await self.stop()

    async def start(self) -> VoiceNoteCaptureResult:
        """Start host-local media-muting PipeWire voice-note capture."""
        async with self._lock:
            if self._recording:
                return VoiceNoteCaptureResult(ok=True, recording=True)
            ensure_host_dictation_environment()
            try:
                await self._media_mute.mute_and_pause()
                await self._recorder.start()
            except Exception as exc:
                await self._media_mute.restore()
                self._emit_recording_state(False)
                if self._on_notify is not None:
                    with contextlib.suppress(Exception):
                        await self._on_notify("Voice note unavailable", str(exc))
                return VoiceNoteCaptureResult(ok=False, error=str(exc))
            except BaseException:
                await self._media_mute.restore()
                self._emit_recording_state(False)
                raise

            self._emit_recording_state(True)
            self._cap_task = asyncio.create_task(
                self._cap_timer_runner(),
                name="mypai-voice-note-safety-cap",
            )
            return VoiceNoteCaptureResult(ok=True, recording=True)

    async def stop(self) -> VoiceNoteCaptureResult:
        """Stop capture, restore media, transcribe, unlink temp WAV, and post to ``/v1/voice-notes``."""
        wav_path: Path | None = None
        async with self._lock:
            if not self._recording and not self._recorder.recording:
                return VoiceNoteCaptureResult(ok=True, recording=False)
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
            return VoiceNoteCaptureResult(ok=False, error="No recorded voice-note audio found")

        try:
            transcript = await self._transcriber.transcribe_wav(wav_path)
        except Exception as exc:
            log.warning("Voice-note transcription failed: %s", exc)
            if self._on_notify is not None:
                with contextlib.suppress(Exception):
                    await self._on_notify("Voice note failed", str(exc))
            return VoiceNoteCaptureResult(ok=False, error=str(exc))
        finally:
            # Security invariant: unlink temp WAV immediately after transcription returns
            with contextlib.suppress(OSError):
                wav_path.unlink(missing_ok=True)

        cleaned = transcript.text.strip()
        if not cleaned:
            return VoiceNoteCaptureResult(ok=True, transcript="", raw_text=transcript.raw_text)

        payload: dict[str, Any] = {
            "transcript": cleaned,
            "source": "desktop",
            "surface": VOICE_NOTE_SURFACE,
            "metadata": {
                "raw_text": transcript.raw_text,
                "cleanup_fallback": transcript.cleanup_fallback,
                "duration_s": transcript.duration_s,
                "surface": VOICE_NOTE_SURFACE,
            },
        }
        if self._on_submit is None:
            return VoiceNoteCaptureResult(
                ok=False,
                transcript=cleaned,
                raw_text=transcript.raw_text,
                error="Voice note submission handler is not configured",
            )

        try:
            resp = await self._on_submit(payload)
        except Exception as exc:
            log.warning("Voice-note Gateway submission failed: %s", exc)
            if self._on_notify is not None:
                with contextlib.suppress(Exception):
                    await self._on_notify("Voice note failed", str(exc))
            return VoiceNoteCaptureResult(
                ok=False,
                transcript=cleaned,
                raw_text=transcript.raw_text,
                error=str(exc),
            )

        if not isinstance(resp, dict):
            msg = "Gateway POST /v1/voice-notes failed"
            if self._on_notify is not None:
                with contextlib.suppress(Exception):
                    await self._on_notify("Voice note failed", msg)
            return VoiceNoteCaptureResult(
                ok=False,
                transcript=cleaned,
                raw_text=transcript.raw_text,
                error=msg,
            )

        route = str(resp.get("route") or "").strip().lower()
        ok = bool(resp.get("ok", True))

        # Target Architecture §8 zone 4: auto-pop Quake dropdown when routed to chat
        dropdown_opened = False
        if ok and route == "chat" and self._on_open_dropdown is not None:
            try:
                open_res = await self._on_open_dropdown("chat")
                dropdown_opened = bool(
                    open_res.get("ok", True)
                    if isinstance(open_res, dict)
                    else open_res is not False
                )
            except Exception as exc:
                log.debug("Auto-popping Quake dropdown after chat voice note failed: %s", exc)

        result = VoiceNoteCaptureResult(
            ok=ok,
            recording=False,
            transcript=cleaned,
            raw_text=transcript.raw_text,
            route=route,
            target_entity_id=(
                str(resp["target_entity_id"]) if resp.get("target_entity_id") else None
            ),
            auto_filed=bool(resp.get("auto_filed", False)),
            detail=str(resp.get("detail") or ""),
            error=str(resp["error"]) if resp.get("error") else None,
            dropdown_opened=dropdown_opened,
        )
        if self._on_notify is not None:
            with contextlib.suppress(Exception):
                await self._on_notify("Voice note", format_voice_note_receipt(result))
        return result

    async def shutdown(self) -> None:
        """Abort any active voice-note recording, restoring media and unlinking WAV."""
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
