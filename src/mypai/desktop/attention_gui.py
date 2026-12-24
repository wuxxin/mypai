"""Native GTK4/Libadwaita Quick-Attention GUI for Principal Gateway.

Structured into a headless, GTK-free controller layer (``AttentionController``)
and a lazy-imported GTK4/Libadwaita UI runner (``run_attention_gui``) so all
queue fetching, urgency grouping, and inline resolution actions can be verified
offline without X11/Wayland.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx

from mypai.defaults import (
    DEFAULT_GATEWAY_URL,
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    DEFAULT_ROUTER_BASE_URL,
    default_desktop_bridge_socket,
    default_lifeos_cwd,
    default_lifeos_dir,
    default_xdg_state_home,
    normalize_router_base_url,
    resolve_gateway_token,
)
from mypai.desktop.dictation import (
    DEFAULT_MAX_DICTATION_SECONDS,
    DictationTranscriptionClient,
    MediaMuteController,
    PipeWireAudioRecorder,
    ensure_host_dictation_environment,
)
from mypai.feedback_queue import (
    FeedbackItem,
    FeedbackQueue,
    FeedbackSource,
    FeedbackSurface,
    FeedbackTheme,
    contains_private_path_cue,
)
from mypai.gateway.schemas import (
    ApprovalPlanResponse,
    AttentionItemResponse,
    AttentionQueueResponse,
    AttentionUrgency,
    RoutingMode,
)
from mypai.gateway.ui_surface import (
    ActionBarComponent,
    BadgeComponent,
    CardComponent,
    ChoiceGroupComponent,
    DividerComponent,
    KvTableComponent,
    ListComponent,
    SectionComponent,
    TextComponent,
    TextInputComponent,
    ToggleComponent,
    UiSurface,
    parse_ui_surface,
    validate_surface_submission,
)
from mypai.ids import short_handle

log = logging.getLogger("mypai.desktop.attention_gui")

URGENCY_ORDER: tuple[AttentionUrgency, ...] = ("urgent", "normal", "low")
VALID_ROUTING_MODES: tuple[RoutingMode, ...] = ("auto", "desktop", "mobile", "dnd")
VALID_WISH_SURFACES: tuple[FeedbackSurface, ...] = (
    "webui",
    "router-ui",
    "gtk4",
    "tray",
    "desktop",
    "other",
)
VALID_WISH_THEMES: tuple[FeedbackTheme, ...] = ("unknown", "dark", "light")
_URGENCY_RANK: dict[str, int] = {"urgent": 3, "normal": 2, "low": 1}

_ATTENTION_CSS = """
.mypai-urgent-card {
    border: 1px solid alpha(@error_color, 0.55);
    border-radius: 12px;
}
.mypai-badge-pill {
    padding: 2px 8px;
    border-radius: 6px;
    font-weight: 700;
    font-size: 0.85em;
}
.mypai-badge-urgent {
    background-color: alpha(@error_color, 0.16);
    color: @error_color;
}
.mypai-badge-ask {
    background-color: alpha(@accent_color, 0.16);
    color: @accent_color;
}
.mypai-badge-neutral {
    background-color: alpha(@window_fg_color, 0.10);
}
.mypai-routing-pill {
    border-radius: 999px;
    padding: 2px 10px;
}
"""

__all__ = [
    "AttentionController",
    "AttentionError",
    "DesktopVoiceNoteController",
    "URGENCY_ORDER",
    "VALID_ROUTING_MODES",
    "VALID_WISH_SURFACES",
    "VALID_WISH_THEMES",
    "VoiceNoteCaptureResult",
    "copy_to_clipboard",
    "derive_wish_title",
    "extract_item_ui_surface",
    "format_routing_pill_label",
    "format_voice_note_receipt",
    "group_items_by_urgency",
    "item_symbolic_icon",
    "main",
    "resolve_attention_token",
    "run_attention_gui",
    "sort_attention_items",
]


class AttentionError(RuntimeError):
    """Raised when a Principal Gateway attention API call fails."""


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


def derive_wish_title(title: str, note: str, *, has_image: bool = False) -> str:
    """Derive a clean wish title from explicit title or first line of note."""
    cleaned_title = " ".join((title or "").split())
    if cleaned_title:
        return cleaned_title[:240]
    first_line = next((ln.strip() for ln in (note or "").splitlines() if ln.strip()), "")
    if first_line:
        cleaned_line = " ".join(first_line.split())
        if len(cleaned_line) > 96:
            return cleaned_line[:93].rstrip() + "..."
        return cleaned_line
    return "UI screenshot wish" if has_image else "UI wish"


def format_voice_note_receipt(result: VoiceNoteCaptureResult) -> str:
    """Format a concise non-noisy confirmation string for a routed desktop voice note."""
    if not result.ok:
        return f"Voice note failed: {result.error or 'unknown error'}"
    if result.recording:
        return "Recording voice note… click again to stop"
    if not result.transcript:
        return "Voice note empty — nothing sent"
    route_labels = {
        "board": "Work Board",
        "wish": "UI Wish Queue",
        "note": "LifeOS Note",
        "chat": "Principal Chat",
    }
    label = route_labels.get(result.route, result.route or "Gateway")
    if result.target_entity_id:
        return f"Voice note -> {label} ({result.target_entity_id})"
    return f"Voice note -> {label}"


class DesktopVoiceNoteController:
    """Host-only voice-note recorder reusing PipeWire + MPRIS mute + ``/v1/audio/dictations``.

    SECURITY INVARIANT:
    - Microphone capture MUST ONLY be initiated locally from host SNI tray or GTK4
      ``mypai-attention`` — NEVER exposed over ``desktop-bridge.sock`` or ``/v1/*``.
    - Temporary WAVs live strictly in ``0700`` ``$XDG_RUNTIME_DIR/mypai/dictation/``
      and are unlinked in ``finally:`` immediately after transcription returns.
    """

    def __init__(
        self,
        *,
        media_mute: MediaMuteController | None = None,
        recorder: PipeWireAudioRecorder | None = None,
        transcriber: DictationTranscriptionClient | None = None,
        on_submit: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]] | None = None,
        max_duration_seconds: float = DEFAULT_MAX_DICTATION_SECONDS,
        on_state_changed: Callable[[bool], Any] | None = None,
        on_notify: Callable[[str, str], Awaitable[Any]] | None = None,
    ) -> None:
        self._media_mute = media_mute or MediaMuteController()
        self._recorder = recorder or PipeWireAudioRecorder()
        self._transcriber = transcriber or DictationTranscriptionClient()
        self._on_submit = on_submit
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
        """Toggle voice-note recording: click 1 starts, click 2 stops, transcribes & routes."""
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
            "metadata": {
                "raw_text": transcript.raw_text,
                "cleanup_fallback": transcript.cleanup_fallback,
                "duration_s": transcript.duration_s,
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

        result = VoiceNoteCaptureResult(
            ok=bool(resp.get("ok", True)),
            recording=False,
            transcript=cleaned,
            raw_text=transcript.raw_text,
            route=str(resp.get("route") or ""),
            target_entity_id=(
                str(resp["target_entity_id"]) if resp.get("target_entity_id") else None
            ),
            auto_filed=bool(resp.get("auto_filed", False)),
            detail=str(resp.get("detail") or ""),
            error=str(resp["error"]) if resp.get("error") else None,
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


_REAL_THREAD = threading.Thread


class _BackgroundAsyncLoop:
    """Single-thread asyncio runner keeping host PipeWire voice-note subprocesses on one loop."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def _ensure_started(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is not None and self._thread is not None and self._thread.is_alive():
                return self._loop
            ready = threading.Event()
            holder: dict[str, asyncio.AbstractEventLoop] = {}

            def _run() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                holder["loop"] = loop
                ready.set()
                loop.run_forever()
                loop.close()

            t = _REAL_THREAD(target=_run, name="mypai-attention-async", daemon=True)
            t.start()
            ready.wait(timeout=5.0)
            self._loop = holder["loop"]
            self._thread = t
            return self._loop

    def run(self, coro: Coroutine[Any, Any, Any], *, timeout: float = 90.0) -> Any:
        loop = self._ensure_started()
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        return fut.result(timeout=timeout)

    def close(self) -> None:
        with self._lock:
            loop = self._loop
            thread = self._thread
            self._loop = None
            self._thread = None
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(loop.stop)
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)


def _candidate_callback_token_paths() -> list[Path]:
    paths: list[Path] = []
    env_path = os.environ.get("MYPAI_BRIDGE_CALLBACK_TOKEN_PATH", "").strip()
    if env_path:
        paths.append(Path(env_path).expanduser())
    paths.append(default_desktop_bridge_socket().parent / "callback.token")
    paths.append(default_xdg_state_home() / "mypai" / "desktop-bridge" / "callback.token")
    return paths


def resolve_attention_token(
    explicit_token: str = "",
    *,
    callback_token_paths: list[Path] | None = None,
    allow_kpxc_fallback: bool = True,
) -> str:
    """Resolve Gateway auth token: explicit arg > host callback.token > env var > host kpxc.

    Prefers the host-only ``0600`` desktop-bridge ``callback.token`` over
    ``PRINCIPAL_GATEWAY_TOKEN`` because bridge-only routes (``/v1/approvals/{id}/resolve``,
    ``/v1/asks/{id}/answer``, ``/v1/ui/tickets``) reject the general agent token
    with HTTP 403.
    """
    cleaned = explicit_token.strip()
    if cleaned:
        return cleaned

    candidates = (
        callback_token_paths
        if callback_token_paths is not None
        else _candidate_callback_token_paths()
    )
    for path in candidates:
        try:
            if path.is_file():
                tok = path.read_text(encoding="utf-8").strip()
                if tok:
                    return tok
        except OSError:
            continue

    env_tok = os.environ.get("PRINCIPAL_GATEWAY_TOKEN", "").strip()
    if env_tok:
        return env_tok

    if allow_kpxc_fallback:
        return resolve_gateway_token()
    return ""


def sort_attention_items(items: list[AttentionItemResponse]) -> list[AttentionItemResponse]:
    """Sort items by urgency descending (urgent > normal > low), then created_at ascending."""
    return sorted(
        items,
        key=lambda item: (
            -_URGENCY_RANK.get(item.urgency, 0),
            item.created_at or "",
            item.id,
        ),
    )


def group_items_by_urgency(
    items: list[AttentionItemResponse],
) -> dict[AttentionUrgency, list[AttentionItemResponse]]:
    """Group and sort attention items into ``{'urgent': [...], 'normal': [...], 'low': [...]}``."""
    grouped: dict[AttentionUrgency, list[AttentionItemResponse]] = {
        "urgent": [],
        "normal": [],
        "low": [],
    }
    for item in sort_attention_items(items):
        grouped[item.urgency].append(item)
    return grouped


def copy_to_clipboard(
    text: str,
    *,
    gdk_setter: Callable[[str], bool] | None = None,
    which: Callable[[str], str | None] = shutil.which,
    runner: Callable[..., Any] | None = None,
) -> tuple[bool, str]:
    """Copy text to the Wayland clipboard via ``wl-copy`` with optional GDK fallback."""
    cleaned = text.strip()
    if not cleaned:
        return False, "empty"

    wl_copy = which("wl-copy")
    if wl_copy:
        run_fn = runner or subprocess.run
        try:
            proc = run_fn(
                [wl_copy, "--", cleaned],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
                check=False,
            )
            if getattr(proc, "returncode", 1) == 0:
                return True, "wl-copy"
        except Exception as exc:
            log.debug("wl-copy failed (%s); falling back to GDK clipboard", exc)

    if gdk_setter is not None:
        try:
            if gdk_setter(cleaned):
                return True, "gdk"
        except Exception as exc:
            log.debug("GDK clipboard copy failed: %s", exc)

    return False, "unavailable"


class AttentionController:
    """Headless HTTP controller backing the GTK4 Quick-Attention GUI."""

    def __init__(
        self,
        *,
        gateway_url: str = DEFAULT_GATEWAY_URL,
        token: str = "",
        http_client: httpx.Client | None = None,
        url_opener: Callable[[str], Any] | None = None,
        capture_runner: Callable[..., Any] | None = None,
        clipboard_copier: Callable[[str], tuple[bool, str]] | None = None,
        feedback_queue: FeedbackQueue | None = None,
        router_base_url: str | None = None,
        voice_note_controller: DesktopVoiceNoteController | None = None,
        biofeedback_runner: Callable[..., Any] | None = None,
        timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    ) -> None:
        self._gateway_url = gateway_url.rstrip("/")
        self._router_base_url = normalize_router_base_url(
            router_base_url or DEFAULT_ROUTER_BASE_URL
        )
        self._token = token.strip()
        self._timeout = max(1.0, float(timeout))
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            base_url=self._gateway_url,
            timeout=self._timeout,
        )
        self._url_opener = url_opener
        self._capture_runner = capture_runner
        self._clipboard_copier = clipboard_copier
        self._feedback_queue = feedback_queue
        self._voice_note_controller = voice_note_controller
        self._biofeedback_runner = biofeedback_runner
        self._async_runner: _BackgroundAsyncLoop | None = None

    @property
    def gateway_url(self) -> str:
        return self._gateway_url

    @property
    def voice_note_recording(self) -> bool:
        return bool(self._voice_note_controller and self._voice_note_controller.recording)

    def _get_feedback_queue(self) -> FeedbackQueue:
        if self._feedback_queue is None:
            self._feedback_queue = FeedbackQueue()
        return self._feedback_queue

    def _get_voice_note_controller(self) -> DesktopVoiceNoteController:
        if self._voice_note_controller is None:

            async def _submit(payload: dict[str, Any]) -> dict[str, Any] | None:
                return await asyncio.to_thread(
                    self.submit_voice_note,
                    str(payload.get("transcript") or ""),
                    source=str(payload.get("source") or "desktop"),
                    metadata=(
                        dict(payload["metadata"])
                        if isinstance(payload.get("metadata"), dict)
                        else None
                    ),
                )

            self._voice_note_controller = DesktopVoiceNoteController(
                media_mute=MediaMuteController(),
                recorder=PipeWireAudioRecorder(),
                transcriber=DictationTranscriptionClient(
                    router_base_url=self._router_base_url,
                    client_id="mypai-attention",
                ),
                on_submit=_submit,
            )
        return self._voice_note_controller

    def close(self) -> None:
        if self._voice_note_controller is not None and self._async_runner is not None:
            with contextlib.suppress(Exception):
                self._async_runner.run(self._voice_note_controller.shutdown(), timeout=5.0)
        if self._async_runner is not None:
            self._async_runner.close()
            self._async_runner = None
        if self._owns_client:
            self._client.close()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"} if self._token else {}

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            resp = self._client.request(
                method,
                path,
                params=params,
                json=json_body,
                headers=self._headers(),
            )
        except Exception as exc:
            raise AttentionError(f"Gateway {method} {path} failed: {exc}") from exc

        if resp.status_code >= 400:
            detail = resp.text[:240].strip()
            with contextlib.suppress(Exception):
                body = resp.json()
                if isinstance(body, dict) and body.get("error"):
                    detail = str(body["error"])
            raise AttentionError(
                f"Gateway {method} {path} returned HTTP {resp.status_code}: {detail}"
            )

        if not resp.content:
            return {"ok": True}
        data = resp.json()
        if not isinstance(data, dict):
            raise AttentionError(f"Unexpected non-object JSON from {method} {path}")
        return data

    def fetch_queue(self, *, include_informs: bool = False) -> AttentionQueueResponse:
        """Fetch and validate ``GET /v1/attention``."""
        params: dict[str, Any] | None = {"include_informs": "true"} if include_informs else None
        data = self._request_json("GET", "/v1/attention", params=params)
        queue = AttentionQueueResponse.model_validate(data)
        sorted_items = sort_attention_items(list(queue.items))
        return AttentionQueueResponse(
            count=queue.count,
            urgent_count=queue.urgent_count,
            normal_count=queue.normal_count,
            low_count=queue.low_count,
            items=sorted_items,
        )

    def fetch_presence(self) -> dict[str, Any]:
        """Fetch current routing/presence state via ``GET /v1/presence``."""
        return self._request_json("GET", "/v1/presence")

    def set_routing_mode(
        self,
        mode: RoutingMode,
        *,
        duration_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Update explicit 4-mode routing override via ``POST /v1/presence/routing``."""
        clean_mode = str(mode).strip().lower()
        if clean_mode not in VALID_ROUTING_MODES:
            raise AttentionError(f"Unsupported routing mode: {mode!r}")
        payload: dict[str, Any] = {"mode": clean_mode}
        if duration_seconds is not None:
            payload["duration_seconds"] = float(duration_seconds)
        return self._request_json("POST", "/v1/presence/routing", json_body=payload)

    def resolve_approval(
        self,
        approval_id: str,
        decision: Literal["approved", "denied"],
        *,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Resolve an open approval via ``POST /v1/approvals/{id}/resolve``."""
        payload: dict[str, Any] = {
            "decision": decision,
            "resolved_by": "desktop",
        }
        if note and note.strip():
            payload["note"] = note.strip()
        return self._request_json("POST", f"/v1/approvals/{approval_id}/resolve", json_body=payload)

    def fetch_approval_plan(self, approval_id: str) -> ApprovalPlanResponse:
        """Fetch read-only plan preview via ``GET /v1/approvals/{id}/plan``."""
        data = self._request_json("GET", f"/v1/approvals/{approval_id}/plan")
        return ApprovalPlanResponse.model_validate(data)

    def answer_ask(
        self,
        ask_id: str,
        *,
        selected_options: list[str] | None = None,
        answer: str | None = None,
        form_answers: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Submit an answer (or inline A2UI surface submission) via ``POST /v1/asks/{id}/answer``."""
        opts = [str(o).strip() for o in (selected_options or []) if str(o).strip()]
        clean_answer = answer.strip() if isinstance(answer, str) and answer.strip() else None
        if clean_answer is None and opts:
            clean_answer = ", ".join(opts)
        payload: dict[str, Any] = {
            "selected_options": opts,
            "answer": clean_answer,
            "resolved_by": "desktop",
        }
        if form_answers is not None:
            payload["form_answers"] = dict(form_answers)
        return self._request_json("POST", f"/v1/asks/{ask_id}/answer", json_body=payload)

    def approve_board_plan(self, card_id: str) -> dict[str, Any]:
        """Approve a Work-Board card's plan gate via ``POST /v1/board/cards/{id}/approve-plan``."""
        return self._request_json("POST", f"/v1/board/cards/{card_id}/approve-plan", json_body={})

    def ship_board_card(self, card_id: str) -> dict[str, Any]:
        """Approve & ship a Work-Board review gate via ``POST /v1/board/cards/{id}/ship``."""
        return self._request_json("POST", f"/v1/board/cards/{card_id}/ship", json_body={})

    def mark_inform_read(self, inform_id: str) -> dict[str, Any]:
        """Mark an inform read via ``POST /v1/informs/{id}/read``."""
        return self._request_json(
            "POST",
            f"/v1/informs/{inform_id}/read",
            json_body={"read_channel": "desktop"},
        )

    def open_webui(self, next_path: str = "/ui") -> dict[str, Any]:
        """Mint a 30s UI launch ticket (falling back to direct URL) and open in the browser."""
        clean_next = (
            next_path.strip() if isinstance(next_path, str) and next_path.strip() else "/ui"
        )
        url = f"{self._gateway_url}{clean_next}"
        try:
            res = self._request_json("POST", "/v1/ui/tickets", json_body={"next": clean_next})
            if isinstance(res.get("url"), str) and res["url"].strip():
                url = res["url"].strip()
        except AttentionError:
            log.debug("UI ticket mint failed; falling back to %s", url)

        try:
            if self._url_opener is not None:
                self._url_opener(url)
            else:
                subprocess.Popen(
                    ["xdg-open", url],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            return {"ok": True, "url": url}
        except Exception as exc:
            return {"ok": False, "url": url, "error": str(exc)}

    def _resolve_capture_command(self, *, upload: bool = True) -> list[str]:
        bin_path = shutil.which("mypai-capture")
        if not bin_path:
            candidate = Path.home() / ".local" / "bin" / "mypai-capture"
            if candidate.is_file() and os.access(candidate, os.X_OK):
                bin_path = str(candidate)
        base = [bin_path] if bin_path else [sys.executable, "-m", "mypai.desktop.capture"]
        if upload:
            return [*base, "--upload", "--gateway-url", self._gateway_url]
        return base

    def _capture_env(self) -> dict[str, str]:
        env = dict(os.environ)
        if self._token:
            env["PRINCIPAL_GATEWAY_TOKEN"] = self._token
        src_dir = str(Path(__file__).resolve().parent.parent.parent)
        existing_py = env.get("PYTHONPATH", "")
        if src_dir not in existing_py.split(os.pathsep):
            env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing_py}" if existing_py else src_dir
        return env

    def capture_screen(
        self,
        *,
        timeout: float = 120.0,
        copy_clipboard: bool = True,
        gdk_clipboard_setter: Callable[[str], bool] | None = None,
    ) -> dict[str, Any]:
        """Invoke ``mypai-capture --upload`` and copy the returned ``AT-*`` ID to clipboard."""
        cmd = self._resolve_capture_command(upload=True)
        env = self._capture_env()

        run_fn = self._capture_runner or subprocess.run
        try:
            proc = run_fn(
                cmd,
                capture_output=True,
                text=True,
                timeout=max(5.0, float(timeout)),
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AttentionError("Screen capture timed out") from exc
        except Exception as exc:
            raise AttentionError(f"Failed to invoke mypai-capture: {exc}") from exc

        if proc.returncode == 2:
            return {"ok": False, "cancelled": True, "error": "Screen capture cancelled"}

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            for prefix in ("error:", "forbidden:"):
                if detail.lower().startswith(prefix):
                    detail = detail[len(prefix) :].strip()
                    break
            raise AttentionError(detail or f"mypai-capture exited with code {proc.returncode}")

        try:
            payload = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise AttentionError(f"Invalid JSON from mypai-capture: {exc}") from exc

        if not isinstance(payload, dict):
            raise AttentionError("Unexpected non-object JSON from mypai-capture")

        attachment_id = str(payload.get("attachment_id") or "").strip()
        if not attachment_id:
            raise AttentionError("mypai-capture --upload returned no attachment_id")

        copied = False
        clipboard_backend = "skipped"
        if copy_clipboard:
            if self._clipboard_copier is not None:
                copied, clipboard_backend = self._clipboard_copier(attachment_id)
            else:
                copied, clipboard_backend = copy_to_clipboard(
                    attachment_id, gdk_setter=gdk_clipboard_setter
                )

        return {
            "ok": True,
            "cancelled": False,
            "attachment_id": attachment_id,
            "path": str(payload.get("path") or ""),
            "copied": copied,
            "clipboard_backend": clipboard_backend,
        }

    def capture_wish_screenshot(self, *, timeout: float = 120.0) -> dict[str, Any]:
        """Invoke host ``mypai-capture`` (interactive portal, no upload) for a UI Wish."""
        cmd = [
            *self._resolve_capture_command(upload=False),
            "--timeout",
            str(max(5.0, float(timeout))),
        ]
        env = self._capture_env()
        run_fn = self._capture_runner or subprocess.run
        try:
            proc = run_fn(
                cmd,
                capture_output=True,
                text=True,
                timeout=max(5.0, float(timeout)) + 5.0,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AttentionError("Wish screenshot capture timed out") from exc
        except Exception as exc:
            raise AttentionError(f"Failed to invoke mypai-capture: {exc}") from exc

        if proc.returncode == 2:
            return {"ok": False, "cancelled": True, "error": "Wish capture cancelled"}

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            for prefix in ("error:", "forbidden:"):
                if detail.lower().startswith(prefix):
                    detail = detail[len(prefix) :].strip()
                    break
            raise AttentionError(detail or f"mypai-capture exited with code {proc.returncode}")

        try:
            payload = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise AttentionError(f"Invalid JSON from mypai-capture: {exc}") from exc

        if not isinstance(payload, dict):
            raise AttentionError("Unexpected non-object JSON from mypai-capture")

        path_str = str(payload.get("path") or "").strip()
        if not path_str:
            raise AttentionError("mypai-capture returned no screenshot path")
        return {
            "ok": True,
            "cancelled": False,
            "path": path_str,
            "uri": str(payload.get("uri") or ""),
        }

    def save_wish(
        self,
        *,
        title: str = "",
        note: str = "",
        source: FeedbackSource = "gtk4",
        surface: FeedbackSurface = "webui",
        route: str | None = None,
        theme: FeedbackTheme = "unknown",
        image_file: Path | None = None,
        image_bytes: bytes | None = None,
    ) -> FeedbackItem:
        """Atomically persist a UI Wish (``FB-<uuidv7>`` + optional PNG) to the shared queue."""
        clean_note = (note or "").strip()
        clean_route = (route or "").strip() or None
        eff_title = derive_wish_title(
            title,
            clean_note,
            has_image=image_file is not None or image_bytes is not None,
        )
        if (
            contains_private_path_cue(eff_title)
            or contains_private_path_cue(clean_note)
            or contains_private_path_cue(clean_route)
        ):
            raise AttentionError(
                "Refusing to save private LifeOS path cues into the shared UI wish queue"
            )
        if surface not in VALID_WISH_SURFACES:
            raise AttentionError(f"Unsupported wish surface: {surface!r}")
        if theme not in VALID_WISH_THEMES:
            raise AttentionError(f"Unsupported wish theme: {theme!r}")
        queue = self._get_feedback_queue()
        try:
            return queue.add_item(
                title=eff_title,
                note=clean_note,
                source=source,
                surface=surface,
                route=clean_route,
                theme=theme,
                image_file=image_file,
                image_bytes=image_bytes,
            )
        except (ValueError, FileNotFoundError, OSError) as exc:
            raise AttentionError(f"Failed to save UI wish: {exc}") from exc

    def submit_voice_note(
        self,
        transcript: str,
        *,
        source: str = "desktop",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Submit a cleaned host-recorded voice-note transcript to ``POST /v1/voice-notes``."""
        cleaned = transcript.strip()
        if not cleaned:
            raise AttentionError("Voice-note transcript must not be empty")
        payload: dict[str, Any] = {
            "transcript": cleaned,
            "source": source,
            "metadata": dict(metadata or {}),
        }
        return self._request_json("POST", "/v1/voice-notes", json_body=payload)

    def toggle_voice_note(self) -> VoiceNoteCaptureResult:
        """Toggle host-local PipeWire voice-note recording on the controller's background loop."""
        if self._async_runner is None:
            self._async_runner = _BackgroundAsyncLoop()
        ctrl = self._get_voice_note_controller()
        return self._async_runner.run(ctrl.toggle())

    def trigger_biofeedback_checkin(self) -> dict[str, Any]:
        """Spawn host ``BioFeedback.ts checkin`` to post an instant A2UI check-in into Attention."""
        if self._biofeedback_runner is not None:
            res = self._biofeedback_runner()
            return res if isinstance(res, dict) else {"ok": True}

        lifeos_dir = default_lifeos_dir()
        bio_script = lifeos_dir / "TOOLS" / "BioFeedback.ts"
        if not bio_script.is_file():
            raise AttentionError(f"BioFeedback tool not found at {bio_script}")
        bun_bin = shutil.which("bun")
        if not bun_bin:
            raise AttentionError("'bun' executable not found on PATH for BioFeedback check-in")

        env = dict(os.environ)
        env["PRINCIPAL_GATEWAY_URL"] = self._gateway_url
        env.setdefault("LIFEOS_DIR", str(lifeos_dir))
        env.setdefault("LIFEOS_CWD", str(default_lifeos_cwd()))
        if not env.get("PRINCIPAL_GATEWAY_TOKEN"):
            tok = resolve_gateway_token()
            if tok:
                env["PRINCIPAL_GATEWAY_TOKEN"] = tok

        try:
            subprocess.Popen(
                [bun_bin, str(bio_script), "checkin", "--source", "desktop"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                start_new_session=True,
            )
            return {"ok": True, "script": str(bio_script)}
        except Exception as exc:
            raise AttentionError(f"Failed to start Bio-Feedback check-in: {exc}") from exc


def _kind_label(kind: str) -> str:
    return {
        "approval": "APPROVAL",
        "ask": "ASK",
        "board_plan": "PLAN GATE",
        "board_review": "REVIEW GATE",
        "inform": "INFORM",
    }.get(kind, kind.upper())


def item_symbolic_icon(item: AttentionItemResponse) -> str:
    """Return a clean Freedesktop ``-symbolic`` icon name for an attention card."""
    if item.risk == "high" or item.urgency == "urgent":
        return "dialog-warning-symbolic"
    return {
        "approval": "dialog-warning-symbolic",
        "ask": "dialog-question-symbolic",
        "board_plan": "document-properties-symbolic",
        "board_review": "emblem-ok-symbolic",
        "inform": "dialog-information-symbolic",
    }.get(item.kind, "dialog-information-symbolic")


def format_routing_pill_label(
    mode: RoutingMode,
    preferred_channel: str = "desktop",
) -> str:
    """Format the compact HeaderBar 4-mode routing pill label matching wireframe 06."""
    eff_chan = (
        "Mobile"
        if str(preferred_channel).strip().lower() in ("messenger", "mobile", "signal")
        else "Desktop"
    )
    if mode == "auto":
        return f"Auto · {eff_chan}"
    if mode == "desktop":
        return "Desktop"
    if mode == "mobile":
        return "Mobile"
    return "DND"


def extract_item_ui_surface(item: AttentionItemResponse) -> UiSurface | None:
    """Parse an optional A2UI v0.8 ``ui_surface`` attached inside ``item.metadata``."""
    raw = item.metadata.get("ui_surface") if isinstance(item.metadata, dict) else None
    if not isinstance(raw, dict) or not raw:
        return None
    try:
        return parse_ui_surface(raw)
    except Exception:
        log.debug("Ignoring invalid inline ui_surface on %s", item.id, exc_info=True)
        return None


def _urgency_section_title(urgency: AttentionUrgency, count: int) -> str:
    label = {"urgent": "Urgent", "normal": "Normal", "low": "Low"}[urgency]
    return f"{label} ({count})"


def _clear_box(box: Any) -> None:
    if box is None:
        return
    child = box.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        box.remove(child)
        child = nxt


def _build_scrolled_page(Adw: Any, Gtk: Any, *, max_width: int = 740) -> tuple[Any, Any]:
    scroller = Gtk.ScrolledWindow()
    scroller.set_vexpand(True)
    scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

    clamp = Adw.Clamp()
    clamp.set_maximum_size(max_width)
    clamp.set_margin_top(16)
    clamp.set_margin_bottom(24)
    clamp.set_margin_start(16)
    clamp.set_margin_end(16)

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
    clamp.set_child(box)
    scroller.set_child(clamp)
    return scroller, box


def run_attention_gui(
    controller: AttentionController,
    *,
    include_informs: bool = False,
    open_biofeedback: bool = False,
    wish_dialog_only: bool = False,
    wish_image: Path | None = None,
    wish_source: FeedbackSource = "gtk4",
) -> int:
    """Launch the native GTK4/Libadwaita Quick-Attention window (or standalone Wish dialog)."""
    gi: Any = importlib.import_module("gi")
    gi.require_version("Gdk", "4.0")
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    Adw: Any = importlib.import_module("gi.repository.Adw")
    Gdk: Any = importlib.import_module("gi.repository.Gdk")
    Gio: Any = importlib.import_module("gi.repository.Gio")
    GLib: Any = importlib.import_module("gi.repository.GLib")
    Gtk: Any = importlib.import_module("gi.repository.Gtk")

    def _copy_via_gdk_clipboard(text: str) -> bool:
        try:
            display = Gdk.Display.get_default()
            if display is None:
                return False
            clipboard = display.get_clipboard()
            if clipboard is None:
                return False
            clipboard.set(text)
            return True
        except Exception:
            return False

    app_id = "dev.mypai.WishDialog" if wish_dialog_only else "dev.mypai.Attention"
    app_flags = (
        getattr(Gio.ApplicationFlags, "NON_UNIQUE", Gio.ApplicationFlags.FLAGS_NONE)
        if wish_dialog_only
        else Gio.ApplicationFlags.FLAGS_NONE
    )

    class _AttentionApp(Adw.Application):
        def __init__(self) -> None:
            super().__init__(
                application_id=app_id,
                flags=app_flags,
            )
            self._win: Any = None
            self._title_widget: Any = None
            self._toast_overlay: Any = None
            self._content_box: Any = None
            self._spinner: Any = None
            self._capture_btn: Any = None
            self._wish_btn: Any = None
            self._voice_btn: Any = None
            self._routing_btn: Any = None
            self._routing_popover: Any = None
            self._routing_mode: RoutingMode = "auto"
            self._preferred_channel: str = "desktop"
            self._pending_loads: int = 0
            self._biofeedback_triggered: bool = False

            self._last_queue: AttentionQueueResponse | None = None
            self._queue_error: str | None = None

        def _install_css(self) -> None:
            with contextlib.suppress(Exception):
                display = Gdk.Display.get_default()
                if display is None or not hasattr(Gtk, "CssProvider"):
                    return
                provider = Gtk.CssProvider()
                provider.load_from_string(_ATTENTION_CSS)
                Gtk.StyleContext.add_provider_for_display(
                    display,
                    provider,
                    Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
                )

        def _build_routing_pill(self) -> Any:
            if not (hasattr(Gtk, "MenuButton") and hasattr(Gtk, "Popover")):
                btn = Gtk.Button(
                    label=format_routing_pill_label(self._routing_mode, self._preferred_channel)
                )
                btn.add_css_class("mypai-routing-pill")
                btn.set_tooltip_text(
                    "Switch notification routing mode (Auto / Desktop / Mobile / DND)"
                )
                btn.connect("clicked", lambda _b: self._cycle_routing_mode())
                self._routing_btn = btn
                return btn

            menu_btn = Gtk.MenuButton()
            menu_btn.set_label(
                format_routing_pill_label(self._routing_mode, self._preferred_channel)
            )
            menu_btn.add_css_class("mypai-routing-pill")
            menu_btn.set_tooltip_text(
                "Switch notification routing mode (Auto / Desktop / Mobile / DND)"
            )

            popover = Gtk.Popover()
            pop_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            pop_box.set_margin_top(6)
            pop_box.set_margin_bottom(6)
            pop_box.set_margin_start(6)
            pop_box.set_margin_end(6)

            mode_labels: tuple[tuple[RoutingMode, str], ...] = (
                ("auto", "Auto (Presence)"),
                ("desktop", "Desktop Only"),
                ("mobile", "Mobile (Signal)"),
                ("dnd", "Do Not Disturb"),
            )
            for mode_key, mode_label in mode_labels:
                opt_btn = Gtk.Button(label=mode_label)
                opt_btn.add_css_class("flat")
                opt_btn.connect("clicked", lambda _b, m=mode_key: self._select_routing_mode(m))
                pop_box.append(opt_btn)

            popover.set_child(pop_box)
            menu_btn.set_popover(popover)
            self._routing_btn = menu_btn
            self._routing_popover = popover
            return menu_btn

        def _update_routing_pill_ui(self) -> None:
            if self._routing_btn is None:
                return
            self._routing_btn.set_label(
                format_routing_pill_label(self._routing_mode, self._preferred_channel)
            )

        def _cycle_routing_mode(self) -> None:
            idx = VALID_ROUTING_MODES.index(self._routing_mode)
            nxt = VALID_ROUTING_MODES[(idx + 1) % len(VALID_ROUTING_MODES)]
            self._select_routing_mode(nxt)

        def _select_routing_mode(self, mode: RoutingMode) -> None:
            if self._routing_popover is not None and hasattr(self._routing_popover, "popdown"):
                with contextlib.suppress(Exception):
                    self._routing_popover.popdown()
            if self._routing_btn is not None:
                self._routing_btn.set_sensitive(False)

            def _ok(res: dict[str, Any]) -> None:
                if self._routing_btn is not None:
                    self._routing_btn.set_sensitive(True)
                raw_mode = str(res.get("routing_mode") or mode).strip().lower()
                if raw_mode in VALID_ROUTING_MODES:
                    self._routing_mode = raw_mode  # type: ignore[assignment]
                else:
                    self._routing_mode = mode
                if (
                    isinstance(res.get("preferred_channel"), str)
                    and res["preferred_channel"].strip()
                ):
                    self._preferred_channel = res["preferred_channel"].strip()
                self._update_routing_pill_ui()
                self._toast(
                    f"Routing: {format_routing_pill_label(self._routing_mode, self._preferred_channel)}"
                )

            def _err(exc: Exception) -> None:
                if self._routing_btn is not None:
                    self._routing_btn.set_sensitive(True)
                self._toast(f"Routing update failed: {exc}")

            self._run_bg(lambda: controller.set_routing_mode(mode), _ok, _err)

        def _refresh_presence_async(self) -> None:
            def _ok(pres: dict[str, Any]) -> None:
                raw_mode = str(pres.get("routing_mode") or "").strip().lower()
                if raw_mode in VALID_ROUTING_MODES:
                    self._routing_mode = raw_mode  # type: ignore[assignment]
                elif pres.get("manual_dnd") is True:
                    self._routing_mode = "dnd"
                if (
                    isinstance(pres.get("preferred_channel"), str)
                    and pres["preferred_channel"].strip()
                ):
                    self._preferred_channel = pres["preferred_channel"].strip()
                self._update_routing_pill_ui()

            self._run_bg(controller.fetch_presence, _ok, lambda _exc: None)

        def do_activate(self) -> None:
            if wish_dialog_only:
                self._install_css()
                self._open_wish_dialog(wish_image, source=wish_source, standalone=True)
                return

            if self._win is not None:
                self._win.present()
                self._refresh_async()
                return

            self._install_css()
            win = Adw.ApplicationWindow(application=self)
            self._win = win
            win.set_title("MyPAI Attention")
            win.set_default_size(780, 720)
            win.set_resizable(True)

            root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

            queue_scroller, content_box = _build_scrolled_page(Adw, Gtk, max_width=740)
            self._content_box = content_box

            header = Adw.HeaderBar()
            title_widget = Adw.WindowTitle(title="MyPAI Attention", subtitle="Loading…")
            self._title_widget = title_widget
            header.set_title_widget(title_widget)

            refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic")
            refresh_btn.set_tooltip_text("Refresh Attention Queue")
            refresh_btn.connect("clicked", lambda _b: self._refresh_async())
            header.pack_start(refresh_btn)

            header.pack_start(self._build_routing_pill())

            spinner = Gtk.Spinner()
            self._spinner = spinner
            header.pack_start(spinner)

            webui_btn = Gtk.Button(label="Open WebUI")
            webui_btn.set_tooltip_text("Open Principal Gateway Control Plane in browser")
            webui_btn.connect("clicked", lambda _b: self._open_webui_async("/ui"))
            header.pack_end(webui_btn)

            capture_btn = Gtk.Button(label="Capture Screen")
            capture_btn.set_tooltip_text(
                "Capture interactive screenshot (mypai-capture --upload) and copy AT-ID"
            )
            capture_btn.connect("clicked", lambda _b: self._capture_screen_async())
            self._capture_btn = capture_btn
            header.pack_end(capture_btn)

            wish_btn = Gtk.Button(label="Wish")
            wish_btn.set_tooltip_text(
                "Capture UI Wish screenshot into shared ~/agent-shared/ui-feedback/ queue"
            )
            wish_btn.connect("clicked", lambda _b: self._capture_wish_async())
            self._wish_btn = wish_btn
            header.pack_end(wish_btn)

            voice_btn = Gtk.Button(icon_name="audio-input-microphone-symbolic")
            voice_btn.set_tooltip_text(
                "Record Voice Note (host-only mic -> /v1/voice-notes router)"
            )
            voice_btn.connect("clicked", lambda _b: self._toggle_voice_note_async())
            self._voice_btn = voice_btn
            header.pack_end(voice_btn)

            root.append(header)

            toast_overlay = Adw.ToastOverlay()
            self._toast_overlay = toast_overlay
            toast_overlay.set_vexpand(True)
            toast_overlay.set_child(queue_scroller)
            root.append(toast_overlay)

            win.set_content(root)
            win.present()
            self._refresh_async()
            if open_biofeedback and not self._biofeedback_triggered:
                self._biofeedback_triggered = True
                self._trigger_biofeedback_async()

        def _toast(self, message: str) -> None:
            if self._toast_overlay is not None:
                self._toast_overlay.add_toast(Adw.Toast.new(message))

        def _clear_content(self) -> None:
            _clear_box(self._content_box)

        def _begin_load(self) -> None:
            self._pending_loads += 1
            if self._spinner is not None:
                self._spinner.start()

        def _end_load(self) -> None:
            self._pending_loads = max(0, self._pending_loads - 1)
            if self._pending_loads == 0 and self._spinner is not None:
                self._spinner.stop()

        def _update_subtitle(self) -> None:
            if self._title_widget is None:
                return
            if self._queue_error:
                self._title_widget.set_subtitle("Gateway unreachable")
                return
            if self._last_queue is None:
                self._title_widget.set_subtitle("Loading…")
                return
            if self._last_queue.count == 0:
                self._title_widget.set_subtitle("All clear")
                return
            parts = [f"{self._last_queue.count} open"]
            if self._last_queue.urgent_count:
                parts.append(f"{self._last_queue.urgent_count} urgent")
            self._title_widget.set_subtitle(" · ".join(parts))

        def _run_bg(
            self,
            work: Callable[[], Any],
            on_ok: Callable[[Any], Any],
            on_err: Callable[[Exception], Any] | None = None,
        ) -> None:
            def _dispatch_ok(res: Any) -> bool:
                on_ok(res)
                return False

            def _dispatch_err(exc: Exception) -> bool:
                if on_err is not None:
                    on_err(exc)
                else:
                    self._toast(str(exc))
                return False

            def _worker() -> None:
                try:
                    result = work()
                except Exception as exc:
                    GLib.idle_add(_dispatch_err, exc)
                    return
                GLib.idle_add(_dispatch_ok, result)

            threading.Thread(target=_worker, daemon=True).start()

        def _open_webui_async(self, next_path: str) -> None:
            self._run_bg(
                lambda: controller.open_webui(next_path),
                lambda res: (
                    self._toast(f"Could not open WebUI: {res.get('error')}")
                    if not res.get("ok")
                    else None
                ),
            )

        def _capture_screen_async(self) -> None:
            if self._capture_btn is not None:
                self._capture_btn.set_sensitive(False)
            if self._spinner is not None:
                self._spinner.start()

            def _finish_ui() -> None:
                if self._capture_btn is not None:
                    self._capture_btn.set_sensitive(True)
                if self._spinner is not None and self._pending_loads == 0:
                    self._spinner.stop()

            def _ok(res: dict[str, Any]) -> None:
                _finish_ui()
                if res.get("cancelled"):
                    self._toast("Screen capture cancelled")
                    return
                att_id = str(res.get("attachment_id") or "").strip()
                copied = bool(res.get("copied"))
                if att_id and not copied:
                    copied = _copy_via_gdk_clipboard(att_id)
                if copied:
                    self._toast(f"Captured {att_id} (copied to clipboard)")
                else:
                    self._toast(f"Captured {att_id}")

            def _err(exc: Exception) -> None:
                _finish_ui()
                self._toast(f"Capture failed: {exc}")

            self._run_bg(
                lambda: controller.capture_screen(copy_clipboard=True),
                _ok,
                _err,
            )

        def _capture_wish_async(self) -> None:
            if self._wish_btn is not None:
                self._wish_btn.set_sensitive(False)
            if self._spinner is not None:
                self._spinner.start()

            def _finish_ui() -> None:
                if self._wish_btn is not None:
                    self._wish_btn.set_sensitive(True)
                if self._spinner is not None and self._pending_loads == 0:
                    self._spinner.stop()

            def _ok(res: dict[str, Any]) -> None:
                _finish_ui()
                if res.get("cancelled"):
                    self._toast("UI Wish capture cancelled")
                    return
                raw_path = str(res.get("path") or "").strip()
                img_path = Path(raw_path) if raw_path else None
                self._open_wish_dialog(img_path, source="gtk4", standalone=False)

            def _err(exc: Exception) -> None:
                _finish_ui()
                self._toast(f"UI Wish capture failed: {exc}")

            self._run_bg(controller.capture_wish_screenshot, _ok, _err)

        def _open_wish_dialog(
            self,
            image_path: Path | None,
            *,
            source: FeedbackSource = "gtk4",
            standalone: bool = False,
        ) -> None:
            if standalone:
                dlg = Adw.ApplicationWindow(application=self)
                self._win = dlg
            else:
                dlg = Adw.Window()
                if self._win is not None:
                    dlg.set_transient_for(self._win)
                    dlg.set_modal(True)
            dlg.set_title("Capture UI Wish")
            dlg.set_default_size(520, 440)

            root_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            hdr = Adw.HeaderBar()
            root_box.append(hdr)

            body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            body.set_margin_top(14)
            body.set_margin_bottom(16)
            body.set_margin_start(16)
            body.set_margin_end(16)

            if image_path is not None and image_path.is_file():
                if hasattr(Gtk, "Picture") and hasattr(Gtk.Picture, "new_for_filename"):
                    pic = Gtk.Picture.new_for_filename(str(image_path))
                    if hasattr(pic, "set_size_request"):
                        pic.set_size_request(-1, 170)
                    body.append(pic)
                img_lbl = Gtk.Label(label=f"Screenshot: {image_path.name}")
                img_lbl.set_xalign(0.0)
                img_lbl.add_css_class("caption")
                img_lbl.add_css_class("dim-label")
                body.append(img_lbl)

            surface_state: dict[str, FeedbackSurface] = {"value": "webui"}
            theme_state: dict[str, FeedbackTheme] = {"value": "unknown"}

            surf_lbl = Gtk.Label(label="Surface")
            surf_lbl.set_xalign(0.0)
            surf_lbl.add_css_class("caption")
            body.append(surf_lbl)

            surf_row = Gtk.FlowBox()
            surf_row.set_selection_mode(Gtk.SelectionMode.NONE)
            surf_row.set_row_spacing(6)
            surf_row.set_column_spacing(6)
            surf_toggles: list[tuple[FeedbackSurface, Any]] = []
            for surf_name in VALID_WISH_SURFACES:
                tb = Gtk.ToggleButton(label=surf_name)
                if surf_name == surface_state["value"]:
                    tb.set_active(True)
                surf_toggles.append((surf_name, tb))
                surf_row.append(tb)

            def _on_surf_toggle(btn: Any, val: FeedbackSurface) -> None:
                if btn.get_active():
                    surface_state["value"] = val
                    for other_v, other_b in surf_toggles:
                        if other_v != val and other_b.get_active():
                            other_b.set_active(False)

            for s_val, s_btn in surf_toggles:
                s_btn.connect("toggled", lambda b, v=s_val: _on_surf_toggle(b, v))
            body.append(surf_row)

            meta_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            route_entry = Gtk.Entry()
            route_entry.set_hexpand(True)
            route_entry.set_placeholder_text("Optional route (e.g. #/sessions, #/bio)")
            meta_row.append(route_entry)

            theme_toggles: list[tuple[FeedbackTheme, Any]] = []
            for th_name in ("dark", "light"):
                th_btn = Gtk.ToggleButton(label=th_name.title())
                theme_toggles.append((th_name, th_btn))
                meta_row.append(th_btn)

            def _on_theme_toggle(btn: Any, val: FeedbackTheme) -> None:
                if btn.get_active():
                    theme_state["value"] = val
                    for other_v, other_b in theme_toggles:
                        if other_v != val and other_b.get_active():
                            other_b.set_active(False)
                elif theme_state["value"] == val:
                    theme_state["value"] = "unknown"

            for t_val, t_btn in theme_toggles:
                t_btn.connect("toggled", lambda b, v=t_val: _on_theme_toggle(b, v))
            body.append(meta_row)

            note_lbl = Gtk.Label(label="Wish Note (type or dictate with Ctrl+Alt+Space)")
            note_lbl.set_xalign(0.0)
            note_lbl.add_css_class("caption")
            body.append(note_lbl)

            note_entry = Gtk.Entry()
            note_entry.set_hexpand(True)
            note_entry.set_placeholder_text("Describe the UI polish or fix...")
            body.append(note_entry)

            actions_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            dict_hint = Gtk.Label(label="Dictate: Ctrl+Alt+Space")
            dict_hint.set_xalign(0.0)
            dict_hint.set_hexpand(True)
            dict_hint.add_css_class("caption")
            dict_hint.add_css_class("dim-label")
            actions_row.append(dict_hint)

            cancel_btn = Gtk.Button(label="Cancel")
            cancel_btn.connect("clicked", lambda _b: dlg.close())
            actions_row.append(cancel_btn)

            save_btn = Gtk.Button(label="Save to Wish Queue")
            save_btn.add_css_class("suggested-action")

            def _save(_w: Any) -> None:
                note_text = note_entry.get_text().strip()
                route_text = route_entry.get_text().strip() or None
                if not note_text and image_path is None:
                    self._toast("Enter a wish note before saving")
                    return
                save_btn.set_sensitive(False)

                def _on_saved(item: FeedbackItem) -> None:
                    msg = f"Saved UI Wish {short_handle(item.id)}"
                    self._toast(msg)
                    dlg.close()

                def _on_err(exc: Exception) -> None:
                    save_btn.set_sensitive(True)
                    self._toast(str(exc))

                self._run_bg(
                    lambda: controller.save_wish(
                        note=note_text,
                        source=source,
                        surface=surface_state["value"],
                        route=route_text,
                        theme=theme_state["value"],
                        image_file=image_path,
                    ),
                    _on_saved,
                    _on_err,
                )

            note_entry.connect("activate", _save)
            save_btn.connect("clicked", _save)
            actions_row.append(save_btn)
            body.append(actions_row)

            if standalone:
                toast_overlay = Adw.ToastOverlay()
                self._toast_overlay = toast_overlay
                toast_overlay.set_vexpand(True)
                toast_overlay.set_child(body)
                root_box.append(toast_overlay)
            else:
                root_box.append(body)

            dlg.set_content(root_box)
            dlg.present()

        def _update_voice_button_ui(self, recording: bool) -> None:
            if self._voice_btn is None:
                return
            if hasattr(self._voice_btn, "set_icon_name"):
                self._voice_btn.set_icon_name(
                    "media-record-symbolic" if recording else "audio-input-microphone-symbolic"
                )
            if recording:
                self._voice_btn.add_css_class("destructive-action")
                self._voice_btn.set_tooltip_text("Stop Voice Note recording and send to router")
            else:
                if hasattr(self._voice_btn, "remove_css_class"):
                    self._voice_btn.remove_css_class("destructive-action")
                self._voice_btn.set_tooltip_text(
                    "Record Voice Note (host-only mic -> /v1/voice-notes router)"
                )

        def _toggle_voice_note_async(self) -> None:
            if self._voice_btn is not None:
                self._voice_btn.set_sensitive(False)

            def _ok(res: VoiceNoteCaptureResult) -> None:
                if self._voice_btn is not None:
                    self._voice_btn.set_sensitive(True)
                self._update_voice_button_ui(res.recording)
                self._toast(format_voice_note_receipt(res))

            def _err(exc: Exception) -> None:
                if self._voice_btn is not None:
                    self._voice_btn.set_sensitive(True)
                self._update_voice_button_ui(False)
                self._toast(f"Voice note failed: {exc}")

            self._run_bg(controller.toggle_voice_note, _ok, _err)

        def _trigger_biofeedback_async(self) -> None:
            def _ok(_res: dict[str, Any]) -> None:
                self._toast("(Bio)-Feedback check-in triggered")
                with contextlib.suppress(Exception):
                    GLib.timeout_add(800, lambda: (self._refresh_queue_async(), False)[1])

            def _err(exc: Exception) -> None:
                self._toast(f"(Bio)-Feedback check-in failed: {exc}")

            self._run_bg(controller.trigger_biofeedback_checkin, _ok, _err)

        def _refresh_async(self) -> None:
            self._refresh_queue_async()
            self._refresh_presence_async()

        def _refresh_queue_async(self) -> None:
            self._begin_load()

            def _ok(queue: AttentionQueueResponse) -> None:
                self._end_load()
                self._queue_error = None
                self._last_queue = queue
                self._render_queue(queue)
                self._update_subtitle()

            def _err(exc: Exception) -> None:
                self._end_load()
                self._queue_error = str(exc)
                self._last_queue = None
                self._render_error(str(exc))
                self._update_subtitle()

            self._run_bg(
                lambda: controller.fetch_queue(include_informs=include_informs),
                _ok,
                _err,
            )

        def _render_error(self, message: str) -> None:
            self._clear_content()
            page = Adw.StatusPage()
            page.set_icon_name("network-error-symbolic")
            page.set_title("Unable to load Attention Queue")
            page.set_description(message)
            retry_btn = Gtk.Button(label="Retry")
            retry_btn.add_css_class("suggested-action")
            retry_btn.set_halign(Gtk.Align.CENTER)
            retry_btn.connect("clicked", lambda _b: self._refresh_queue_async())
            page.set_child(retry_btn)
            self._content_box.append(page)

        def _render_queue(self, queue: AttentionQueueResponse) -> None:
            self._clear_content()

            if not queue.items:
                page = Adw.StatusPage()
                page.set_icon_name("object-select-symbolic")
                page.set_title("All Clear")
                page.set_description("No pending approvals, asks, or board gates.")
                self._content_box.append(page)
                return

            grouped = group_items_by_urgency(queue.items)
            for urgency in URGENCY_ORDER:
                items = grouped[urgency]
                if not items:
                    continue
                if hasattr(Adw, "PreferencesGroup"):
                    group = Adw.PreferencesGroup()
                    group.set_title(_urgency_section_title(urgency, len(items)))
                    if urgency == "urgent":
                        group.add_css_class("error")
                    stack_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
                    for item in items:
                        stack_box.append(self._build_item_card(item))
                    group.add(stack_box)
                    self._content_box.append(group)
                else:
                    sec_lbl = Gtk.Label(label=_urgency_section_title(urgency, len(items)))
                    sec_lbl.set_xalign(0.0)
                    sec_lbl.add_css_class("title-3")
                    if urgency == "urgent":
                        sec_lbl.add_css_class("error")
                    self._content_box.append(sec_lbl)
                    for item in items:
                        self._content_box.append(self._build_item_card(item))

        def _open_plan_preview_dialog(self, approval_id: str, title: str) -> None:
            def _show(plan: ApprovalPlanResponse) -> None:
                dlg = Adw.Window()
                dlg.set_transient_for(self._win)
                dlg.set_modal(True)
                dlg.set_title(f"Plan Preview — {title}")
                dlg.set_default_size(680, 560)

                box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
                hdr = Adw.HeaderBar()
                box.append(hdr)

                path_lbl = Gtk.Label(
                    label=f"{plan.plan_file_path}{' (truncated)' if plan.truncated else ''}"
                )
                path_lbl.set_xalign(0.0)
                path_lbl.set_margin_top(10)
                path_lbl.set_margin_bottom(6)
                path_lbl.set_margin_start(14)
                path_lbl.set_margin_end(14)
                path_lbl.add_css_class("dim-label")
                path_lbl.set_selectable(True)
                box.append(path_lbl)

                sc = Gtk.ScrolledWindow()
                sc.set_vexpand(True)
                sc.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
                tv = Gtk.TextView()
                tv.set_editable(False)
                tv.set_monospace(True)
                tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
                tv.set_top_margin(12)
                tv.set_bottom_margin(16)
                tv.set_left_margin(14)
                tv.set_right_margin(14)
                tv.get_buffer().set_text(plan.content)
                sc.set_child(tv)
                box.append(sc)

                dlg.set_content(box)
                dlg.present()

            self._run_bg(
                lambda: controller.fetch_approval_plan(approval_id),
                _show,
                lambda exc: self._toast(f"Plan preview failed: {exc}"),
            )

        def _build_inline_surface_widget(
            self,
            item: AttentionItemResponse,
            surface: UiSurface,
        ) -> Any:
            """Render declarative A2UI v0.8 components inline inside an attention card (Phase 19 ready)."""
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            readers: dict[str, Callable[[], Any]] = {}

            def _render_components(comps: list[Any], parent: Any) -> None:
                for comp in comps:
                    if isinstance(comp, TextComponent):
                        lbl = Gtk.Label(label=comp.text)
                        lbl.set_xalign(0.0)
                        lbl.set_wrap(True)
                        if comp.tone == "muted":
                            lbl.add_css_class("dim-label")
                        if comp.monospace:
                            lbl.add_css_class("monospace")
                        parent.append(lbl)
                    elif isinstance(comp, BadgeComponent):
                        b_lbl = Gtk.Label(label=comp.label)
                        b_lbl.set_xalign(0.0)
                        b_lbl.add_css_class("caption")
                        b_lbl.add_css_class("mypai-badge-pill")
                        parent.append(b_lbl)
                    elif isinstance(comp, DividerComponent):
                        parent.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
                    elif isinstance(comp, KvTableComponent):
                        for row in comp.rows:
                            kv_lbl = Gtk.Label(label=f"{row.key}: {row.value}")
                            kv_lbl.set_xalign(0.0)
                            kv_lbl.set_wrap(True)
                            kv_lbl.add_css_class("caption")
                            parent.append(kv_lbl)
                    elif isinstance(comp, ListComponent):
                        for idx, entry_text in enumerate(comp.items, start=1):
                            prefix = f"{idx}. " if comp.ordered else "• "
                            li_lbl = Gtk.Label(label=f"{prefix}{entry_text}")
                            li_lbl.set_xalign(0.0)
                            li_lbl.set_wrap(True)
                            parent.append(li_lbl)
                    elif isinstance(comp, (CardComponent, SectionComponent)):
                        if comp.title:
                            h_lbl = Gtk.Label(label=comp.title)
                            h_lbl.set_xalign(0.0)
                            h_lbl.add_css_class("heading")
                            parent.append(h_lbl)
                        _render_components(list(comp.children), parent)
                    elif isinstance(comp, ToggleComponent):
                        cb = Gtk.CheckButton(label=comp.label)
                        cb.set_active(bool(comp.default))
                        parent.append(cb)
                        readers[comp.id] = lambda c=cb: bool(c.get_active())
                    elif isinstance(comp, TextInputComponent):
                        if comp.label:
                            ti_lbl = Gtk.Label(label=comp.label)
                            ti_lbl.set_xalign(0.0)
                            ti_lbl.add_css_class("caption")
                            parent.append(ti_lbl)
                        ent = Gtk.Entry()
                        ent.set_hexpand(True)
                        if comp.placeholder:
                            ent.set_placeholder_text(comp.placeholder)
                        if comp.default:
                            ent.set_text(comp.default)
                        parent.append(ent)
                        readers[comp.id] = lambda e=ent: e.get_text()
                    elif isinstance(comp, ChoiceGroupComponent):
                        if comp.label:
                            cg_lbl = Gtk.Label(label=comp.label)
                            cg_lbl.set_xalign(0.0)
                            cg_lbl.add_css_class("caption")
                            parent.append(cg_lbl)
                        if comp.multiple:
                            defaults = (
                                set(comp.default) if isinstance(comp.default, list) else set()
                            )
                            checks: list[tuple[str, Any]] = []
                            for opt in comp.options:
                                cb = Gtk.CheckButton(label=opt.label)
                                if opt.value in defaults:
                                    cb.set_active(True)
                                parent.append(cb)
                                checks.append((opt.value, cb))
                            readers[comp.id] = lambda ch=checks: [
                                v for v, c in ch if c.get_active()
                            ]
                        else:
                            selected: dict[str, str] = {
                                "value": str(comp.default)
                                if isinstance(comp.default, str) and comp.default
                                else (comp.options[0].value if comp.options else "")
                            }
                            row_box = Gtk.FlowBox()
                            row_box.set_selection_mode(Gtk.SelectionMode.NONE)
                            row_box.set_row_spacing(6)
                            row_box.set_column_spacing(6)
                            toggles: list[tuple[str, Any]] = []
                            for opt in comp.options:
                                tb = Gtk.ToggleButton(label=opt.label)
                                if opt.value == selected["value"]:
                                    tb.set_active(True)
                                toggles.append((opt.value, tb))
                                row_box.append(tb)

                            def _on_toggle(
                                btn: Any, val: str, all_toggles: list[tuple[str, Any]] = toggles
                            ) -> None:
                                if btn.get_active():
                                    selected["value"] = val
                                    for ov, ob in all_toggles:
                                        if ov != val and ob.get_active():
                                            ob.set_active(False)

                            for ov, ob in toggles:
                                ob.connect("toggled", lambda b, v=ov: _on_toggle(b, v))
                            parent.append(row_box)
                            readers[comp.id] = lambda sel=selected: sel["value"]
                    elif isinstance(comp, ActionBarComponent):
                        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                        for act in comp.actions:
                            bar.append(
                                self._build_surface_action_button(item, surface, act, readers)
                            )
                        parent.append(bar)

            _render_components(list(surface.components), box)

            if surface.actions:
                act_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                for act in surface.actions:
                    act_row.append(self._build_surface_action_button(item, surface, act, readers))
                box.append(act_row)
            return box

        def _build_surface_action_button(
            self,
            item: AttentionItemResponse,
            surface: UiSurface,
            act: Any,
            readers: dict[str, Callable[[], Any]],
        ) -> Any:
            btn = Gtk.Button(label=act.label)
            if act.style in ("primary", "ok"):
                btn.add_css_class("suggested-action")
            elif act.style == "danger":
                btn.add_css_class("destructive-action")

            def _submit(_b: Any) -> None:
                raw_vals = {cid: fn() for cid, fn in readers.items()}
                try:
                    validated = validate_surface_submission(
                        surface,
                        action_id=act.id,
                        values=raw_vals,
                    )
                except ValueError as exc:
                    self._toast(str(exc))
                    return
                btn.set_sensitive(False)
                if item.kind == "approval":
                    decision: Literal["approved", "denied"] = (
                        "denied" if act.id in ("deny", "cancel", "reject") else "approved"
                    )
                    note_val = str(validated.get("note") or "").strip() or None
                    self._run_bg(
                        lambda: controller.resolve_approval(item.id, decision, note=note_val),
                        lambda _r: (
                            self._toast(f"{item.short_id}: {decision}"),
                            self._refresh_async(),
                        ),
                        lambda exc: (btn.set_sensitive(True), self._toast(str(exc))),
                    )
                else:
                    summary_ans = json.dumps(validated, ensure_ascii=False)
                    self._run_bg(
                        lambda: controller.answer_ask(
                            item.id,
                            answer=summary_ans,
                            form_answers=validated,
                        ),
                        lambda _r: (
                            self._toast(f"{item.short_id}: submitted"),
                            self._refresh_async(),
                        ),
                        lambda exc: (btn.set_sensitive(True), self._toast(str(exc))),
                    )

            btn.connect("clicked", _submit)
            return btn

        def _build_item_card(self, item: AttentionItemResponse) -> Any:
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            card.add_css_class("card")
            if item.risk == "high" or item.urgency == "urgent":
                card.add_css_class("mypai-urgent-card")
            card.set_margin_bottom(4)
            inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            inner.set_margin_top(14)
            inner.set_margin_bottom(14)
            inner.set_margin_start(16)
            inner.set_margin_end(16)
            card.append(inner)

            meta_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            if hasattr(Gtk, "Image") and hasattr(Gtk.Image, "new_from_icon_name"):
                ico = Gtk.Image.new_from_icon_name(item_symbolic_icon(item))
                if item.risk == "high" or item.urgency == "urgent":
                    ico.add_css_class("error")
                meta_row.append(ico)

            badge_text = "HIGH RISK" if item.risk == "high" else _kind_label(item.kind)
            badge_lbl = Gtk.Label(label=badge_text)
            badge_lbl.add_css_class("caption")
            badge_lbl.add_css_class("mypai-badge-pill")
            if item.risk == "high" or item.urgency == "urgent":
                badge_lbl.add_css_class("mypai-badge-urgent")
                badge_lbl.add_css_class("error")
            elif item.kind == "ask":
                badge_lbl.add_css_class("mypai-badge-ask")
            else:
                badge_lbl.add_css_class("mypai-badge-neutral")
            meta_row.append(badge_lbl)

            meta_parts: list[str] = []
            if item.risk == "high":
                meta_parts.append(_kind_label(item.kind))
            meta_parts.append(item.short_id)
            if item.source:
                meta_parts.append(item.source)
            meta_lbl = Gtk.Label(label=" · ".join(meta_parts))
            meta_lbl.set_xalign(0.0)
            meta_lbl.add_css_class("caption")
            meta_lbl.add_css_class("dim-label")
            meta_row.append(meta_lbl)
            inner.append(meta_row)

            title_lbl = Gtk.Label(label=item.title)
            title_lbl.set_xalign(0.0)
            title_lbl.set_wrap(True)
            title_lbl.set_selectable(True)
            title_lbl.add_css_class("title-4")
            inner.append(title_lbl)

            if item.summary:
                sum_lbl = Gtk.Label(label=item.summary)
                sum_lbl.set_xalign(0.0)
                sum_lbl.set_wrap(True)
                sum_lbl.set_selectable(True)
                sum_lbl.add_css_class("dim-label")
                inner.append(sum_lbl)

            inline_surface = extract_item_ui_surface(item)
            if inline_surface is not None and item.kind in ("ask", "approval"):
                inner.append(self._build_inline_surface_widget(item, inline_surface))
                return card

            action_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            action_box.set_margin_top(4)

            if item.kind == "approval":
                approve_btn = Gtk.Button(label="Approve")
                approve_btn.add_css_class("suggested-action")
                deny_btn = Gtk.Button(label="Deny")
                deny_btn.add_css_class("destructive-action")

                def _resolve(decision: Literal["approved", "denied"]) -> None:
                    approve_btn.set_sensitive(False)
                    deny_btn.set_sensitive(False)
                    self._run_bg(
                        lambda: controller.resolve_approval(item.id, decision),
                        lambda _r: (
                            self._toast(f"{item.short_id}: {decision}"),
                            self._refresh_async(),
                        ),
                        lambda exc: (
                            approve_btn.set_sensitive(True),
                            deny_btn.set_sensitive(True),
                            self._toast(str(exc)),
                        ),
                    )

                approve_btn.connect("clicked", lambda _b: _resolve("approved"))
                deny_btn.connect("clicked", lambda _b: _resolve("denied"))
                action_box.append(approve_btn)
                action_box.append(deny_btn)

                if item.plan_file_path:
                    plan_btn = Gtk.Button(label="Preview Plan")
                    plan_btn.connect(
                        "clicked",
                        lambda _b, aid=item.id, t=item.title: self._open_plan_preview_dialog(
                            aid, t
                        ),
                    )
                    action_box.append(plan_btn)
                inner.append(action_box)

            elif item.kind == "ask":
                if item.options and not item.allow_multiple:
                    opt_row = Gtk.FlowBox()
                    opt_row.set_selection_mode(Gtk.SelectionMode.NONE)
                    opt_row.set_row_spacing(6)
                    opt_row.set_column_spacing(6)
                    for idx, opt in enumerate(item.options):
                        btn = Gtk.Button(label=opt)
                        if idx == 0:
                            btn.add_css_class("suggested-action")
                        btn.connect(
                            "clicked",
                            lambda _b, o=opt, aid=item.id, sid=item.short_id: self._run_bg(
                                lambda: controller.answer_ask(aid, selected_options=[o], answer=o),
                                lambda _r: (self._toast(f"{sid}: answered"), self._refresh_async()),
                            ),
                        )
                        opt_row.append(btn)
                    inner.append(opt_row)
                elif item.options and item.allow_multiple:
                    checks: list[tuple[str, Any]] = []
                    for opt in item.options:
                        cb = Gtk.CheckButton(label=opt)
                        inner.append(cb)
                        checks.append((opt, cb))
                    sub_btn = Gtk.Button(label="Submit Selection")
                    sub_btn.add_css_class("suggested-action")
                    sub_btn.connect(
                        "clicked",
                        lambda _b, ch=checks, aid=item.id, sid=item.short_id: self._run_bg(
                            lambda: controller.answer_ask(
                                aid, selected_options=[o for o, c in ch if c.get_active()]
                            ),
                            lambda _r: (self._toast(f"{sid}: answered"), self._refresh_async()),
                        ),
                    )
                    action_box.append(sub_btn)
                    inner.append(action_box)

                if item.free_text or not item.options:
                    entry_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                    entry = Gtk.Entry()
                    entry.set_hexpand(True)
                    entry.set_placeholder_text("Type your answer…")
                    send_btn = Gtk.Button(label="Send")
                    send_btn.add_css_class("suggested-action")

                    def _send_text(
                        _w: Any, ent: Any = entry, aid: str = item.id, sid: str = item.short_id
                    ) -> None:
                        text = ent.get_text().strip()
                        if not text:
                            return
                        ent.set_sensitive(False)
                        send_btn.set_sensitive(False)
                        self._run_bg(
                            lambda: controller.answer_ask(aid, answer=text),
                            lambda _r: (self._toast(f"{sid}: answered"), self._refresh_async()),
                            lambda exc: (
                                ent.set_sensitive(True),
                                send_btn.set_sensitive(True),
                                self._toast(str(exc)),
                            ),
                        )

                    entry.connect("activate", _send_text)
                    send_btn.connect("clicked", _send_text)
                    entry_row.append(entry)
                    entry_row.append(send_btn)
                    inner.append(entry_row)

            elif item.kind == "board_plan":
                approve_btn = Gtk.Button(label="Approve Plan")
                approve_btn.add_css_class("suggested-action")
                approve_btn.connect(
                    "clicked",
                    lambda _b, cid=item.id, sid=item.short_id: self._run_bg(
                        lambda: controller.approve_board_plan(cid),
                        lambda _r: (self._toast(f"{sid}: plan approved"), self._refresh_async()),
                    ),
                )
                action_box.append(approve_btn)
                open_btn = Gtk.Button(label="Open in WebUI")
                open_btn.connect("clicked", lambda _b: self._open_webui_async("/ui#/board"))
                action_box.append(open_btn)
                inner.append(action_box)

            elif item.kind == "board_review":
                ship_btn = Gtk.Button(label="Ship")
                ship_btn.add_css_class("suggested-action")
                ship_btn.connect(
                    "clicked",
                    lambda _b, cid=item.id, sid=item.short_id: self._run_bg(
                        lambda: controller.ship_board_card(cid),
                        lambda _r: (self._toast(f"{sid}: shipping"), self._refresh_async()),
                    ),
                )
                action_box.append(ship_btn)
                open_btn = Gtk.Button(label="Open in WebUI")
                open_btn.connect("clicked", lambda _b: self._open_webui_async("/ui#/board"))
                action_box.append(open_btn)
                inner.append(action_box)

            else:
                read_btn = Gtk.Button(label="Mark Read")
                read_btn.connect(
                    "clicked",
                    lambda _b, iid=item.id, sid=item.short_id: self._run_bg(
                        lambda: controller.mark_inform_read(iid),
                        lambda _r: (self._toast(f"{sid}: marked read"), self._refresh_async()),
                    ),
                )
                action_box.append(read_btn)
                open_btn = Gtk.Button(label="Open in WebUI")
                open_btn.connect("clicked", lambda _b: self._open_webui_async("/ui"))
                action_box.append(open_btn)
                inner.append(action_box)

            return card

    app = _AttentionApp()

    def _on_signal() -> bool:
        app.quit()
        return False

    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, _on_signal)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, _on_signal)
    return int(app.run([]))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MyPAI Quick-Attention GUI (GTK4/Libadwaita)")
    parser.add_argument(
        "--gateway-url",
        default=os.environ.get("PRINCIPAL_GATEWAY_URL", DEFAULT_GATEWAY_URL),
        help="Principal Gateway base URL",
    )
    parser.add_argument(
        "--token",
        default="",
        help="Optional explicit Bearer token (defaults to env / desktop-bridge callback token)",
    )
    parser.add_argument(
        "--include-informs",
        action="store_true",
        help="Include unread normal/urgent informs in the Attention Queue",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Headless mode: fetch GET /v1/attention and print JSON",
    )
    parser.add_argument(
        "--biofeedback",
        action="store_true",
        help="Trigger an instant on-demand (Bio)-Feedback A2UI check-in and focus Attention",
    )
    parser.add_argument(
        "--wish-dialog",
        action="store_true",
        help="Open the lightweight standalone GTK4 UI Wish capture dialog",
    )
    parser.add_argument(
        "--wish-image",
        default="",
        help="Optional pre-captured screenshot PNG path for --wish-dialog",
    )
    parser.add_argument(
        "--wish-source",
        choices=("gtk4", "tray"),
        default="gtk4",
        help="Source tag recorded when saving from --wish-dialog (default: gtk4)",
    )
    args = parser.parse_args(argv)

    token = resolve_attention_token(args.token)
    controller = AttentionController(gateway_url=args.gateway_url, token=token)
    try:
        if args.as_json:
            queue = controller.fetch_queue(include_informs=bool(args.include_informs))
            print(json.dumps(queue.model_dump(), indent=2))
            return 0
        wish_img = Path(args.wish_image).expanduser() if args.wish_image.strip() else None
        return run_attention_gui(
            controller,
            include_informs=bool(args.include_informs),
            open_biofeedback=bool(args.biofeedback),
            wish_dialog_only=bool(args.wish_dialog),
            wish_image=wish_img,
            wish_source=args.wish_source,
        )
    except AttentionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        controller.close()


if __name__ == "__main__":
    raise SystemExit(main())
