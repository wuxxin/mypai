"""Channel 2 — Host-only Desktop Voice Note controller (``Super+Shift+E``).

Delegates PipeWire capture, MPRIS/sink auto-mute, safety-cap timer, and temp WAV
finalization to the single shared ``DesktopAudioCaptureController`` in
``mypai.desktop.audio_capture``, then submits cleaned transcripts to Gateway
``POST /v1/voice-notes`` with ``channel_hint="desktop_voice_note"``.

SECURITY INVARIANTS:
- Microphone capture MUST ONLY be initiated locally from host keyboard shortcut
  (``Super+Shift+E``) or GNOME top-bar indicator — NEVER exposed over
  ``desktop-bridge.sock`` or ``/v1/*``.
- Temporary WAV files live strictly inside ``0700`` ``$XDG_RUNTIME_DIR/mypai/dictation/``
  and are unlinked in ``finally:`` immediately after transcription returns.
- PipeWire sink mute state and previously-playing MPRIS players are restored in
  ``finally:`` on stop, error, safety-cap timeout, or shutdown.
- When a desktop voice note routes to ``chat`` (single- or multi-intent),
  automatically pops open the Console (``mypai-console``) via D-Bus.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from mypai.desktop.audio_capture import (
    DEFAULT_MAX_CAPTURE_SECONDS,
    DesktopAudioCaptureController,
    DictationTranscriptionClient,
    MediaMuteController,
    PipeWireAudioRecorder,
)

log = logging.getLogger("mypai.desktop.voice_note")

VOICE_NOTE_SURFACE = "console"
VOICE_NOTE_CHANNEL_HINT = "desktop_voice_note"

__all__ = [
    "DesktopVoiceNoteController",
    "VOICE_NOTE_CHANNEL_HINT",
    "VOICE_NOTE_SURFACE",
    "VoiceNoteCaptureResult",
    "format_voice_note_receipt",
]


@dataclass(frozen=True)
class VoiceNoteCaptureResult:
    """Result of one host-local Channel 2 voice-note start/stop & Gateway routing cycle."""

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
    banner_emitted: bool = False


def format_voice_note_receipt(result: VoiceNoteCaptureResult) -> str:
    """Format a concise non-noisy confirmation string for a routed desktop voice note."""
    if not result.ok:
        return f"Voice note failed: {result.error or 'unknown error'}"
    if result.recording:
        return "Recording voice note… press Super+Shift+E again to stop"
    if not result.transcript:
        return "Voice note empty — nothing sent"
    route_labels = {
        "biofeedback": "BioFeedback",
        "board": "Work Board",
        "wish": "UI Wish Queue",
        "note": "LifeOS Note",
        "chat": "Unified Chat",
    }
    label = route_labels.get(result.route, result.route or "Gateway")
    if result.target_entity_id:
        return f"Voice note -> {label} ({result.target_entity_id})"
    return f"Voice note -> {label}"


def _response_requests_console_pop(resp: dict[str, Any], primary_route: str) -> bool:
    if resp.get("pop_console") is True:
        return True
    if primary_route == "chat":
        return True
    raw_intents = resp.get("intents")
    if isinstance(raw_intents, list):
        for item in raw_intents:
            if isinstance(item, dict) and str(item.get("route") or "").strip().lower() == "chat":
                return True
    return False


class DesktopVoiceNoteController:
    """Channel 2 host-only voice-note controller backed by ``DesktopAudioCaptureController``.

    Posts cleaned transcripts to Gateway ``POST /v1/voice-notes`` with
    ``channel_hint="desktop_voice_note"``. When Gateway routes (or includes) a
    ``chat`` intent, invokes ``on_open_dropdown("chat")`` to pop the Console.
    """

    def __init__(
        self,
        *,
        media_mute: MediaMuteController | None = None,
        recorder: PipeWireAudioRecorder | None = None,
        transcriber: DictationTranscriptionClient | None = None,
        on_submit: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]] | None = None,
        on_open_dropdown: Callable[[str], Awaitable[Any]] | None = None,
        max_duration_seconds: float = DEFAULT_MAX_CAPTURE_SECONDS,
        on_state_changed: Callable[[bool], Any] | None = None,
        on_notify: Callable[[str, str], Awaitable[Any]] | None = None,
    ) -> None:
        self._capture = DesktopAudioCaptureController(
            label="Voice note",
            task_name="mypai-voice-note-safety-cap",
            media_mute=media_mute,
            recorder=recorder,
            transcriber=transcriber,
            max_duration_seconds=max_duration_seconds,
            on_state_changed=on_state_changed,
            on_cap_reached=self.stop,
        )
        self._on_submit = on_submit
        self._on_open_dropdown = on_open_dropdown
        self._on_notify = on_notify

    @property
    def recording(self) -> bool:
        return self._capture.recording

    @property
    def max_duration_seconds(self) -> float:
        return self._capture.max_duration_seconds

    @property
    def capture(self) -> DesktopAudioCaptureController:
        return self._capture

    async def toggle(self) -> VoiceNoteCaptureResult:
        """Toggle voice-note recording: trigger 1 starts, trigger 2 stops, transcribes & routes."""
        if not self.recording:
            return await self.start()
        return await self.stop()

    async def start(self) -> VoiceNoteCaptureResult:
        """Start host-local media-muting PipeWire voice-note capture."""
        ok, err = await self._capture.start()
        if not ok:
            if self._on_notify is not None and err:
                with contextlib.suppress(Exception):
                    await self._on_notify("Voice note unavailable", err)
            return VoiceNoteCaptureResult(ok=False, error=err)
        return VoiceNoteCaptureResult(ok=True, recording=True)

    async def stop(self) -> VoiceNoteCaptureResult:
        """Stop capture, restore media, transcribe, unlink temp WAV, and post to ``/v1/voice-notes``."""
        was_active, transcript, err = await self._capture.stop_and_transcribe()
        if not was_active:
            return VoiceNoteCaptureResult(ok=True, recording=False)
        if err is not None or transcript is None:
            if self._on_notify is not None and err:
                with contextlib.suppress(Exception):
                    await self._on_notify("Voice note failed", err)
            return VoiceNoteCaptureResult(ok=False, error=err or "Voice-note transcription failed")

        cleaned = transcript.text.strip()
        if not cleaned:
            return VoiceNoteCaptureResult(ok=True, transcript="", raw_text=transcript.raw_text)

        payload: dict[str, Any] = {
            "transcript": cleaned,
            "source": "desktop",
            "surface": VOICE_NOTE_SURFACE,
            "channel_hint": VOICE_NOTE_CHANNEL_HINT,
            "metadata": {
                "raw_text": transcript.raw_text,
                "cleanup_fallback": transcript.cleanup_fallback,
                "duration_s": transcript.duration_s,
                "surface": VOICE_NOTE_SURFACE,
                "channel_hint": VOICE_NOTE_CHANNEL_HINT,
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

        dropdown_opened = False
        if (
            ok
            and _response_requests_console_pop(resp, route)
            and self._on_open_dropdown is not None
        ):
            try:
                open_res = await self._on_open_dropdown("chat")
                dropdown_opened = bool(
                    open_res.get("ok", True)
                    if isinstance(open_res, dict)
                    else open_res is not False
                )
            except Exception as exc:
                log.debug("Auto-popping Console after chat voice note failed: %s", exc)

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
            banner_emitted=bool(resp.get("banner_emitted", False)),
        )
        if self._on_notify is not None and not result.banner_emitted:
            with contextlib.suppress(Exception):
                await self._on_notify("Voice note", format_voice_note_receipt(result))
        return result

    async def shutdown(self) -> None:
        """Abort any active voice-note recording, restoring media and unlinking WAV."""
        await self._capture.shutdown()
