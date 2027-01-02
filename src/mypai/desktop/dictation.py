"""Channel 1 — Host-only Desktop Dictate (``Ctrl+Alt+Space``) paste pipeline.

Delegates PipeWire capture, MPRIS/sink auto-mute, safety-cap timer, and temp WAV
finalization to the single shared ``DesktopAudioCaptureController`` in
``mypai.desktop.audio_capture``.

STRICT SECURITY INVARIANTS:
- Channel 1 (``desktop_dictate``) is strictly deterministic text paste only:
  bypasses Gateway directly to ``local-router`` ``POST /v1/audio/dictations``
  with zero Gateway routing and zero side-effects.
- Dictation capture, clipboard write, and XDG ``RemoteDesktop`` paste MUST ONLY be
  initiated locally via host keyboard shortcut (``Ctrl+Alt+Space``) — NEVER exposed
  over ``desktop-bridge.sock`` or callable by sandboxed agents.
- XDG ``org.freedesktop.portal.RemoteDesktop`` injects strictly a single
  ``Ctrl+V`` paste chord (evdev ``KEY_LEFTCTRL`` + ``KEY_V``) after ``wl-copy`` —
  NEVER arbitrary keystroke typing of model output — and persists only the opaque
  portal ``restore_token`` in ``0600`` ``$XDG_STATE_HOME/mypai/remote-desktop-token``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mypai.defaults import default_xdg_state_home
from mypai.desktop.audio_capture import (
    CAPTURE_CHANNELS as DICTATION_CHANNELS,
)
from mypai.desktop.audio_capture import (
    CAPTURE_FORMAT as DICTATION_FORMAT,
)
from mypai.desktop.audio_capture import (
    CAPTURE_SAMPLE_RATE as DICTATION_SAMPLE_RATE,
)
from mypai.desktop.audio_capture import (
    DBUS_BUS_NAME,
    DBUS_INTERFACE,
    DBUS_OBJECT_PATH,
    MPRIS_BUS_PREFIX,
    MPRIS_OBJECT_PATH,
    MPRIS_PLAYER_INTERFACE,
    PROPERTIES_INTERFACE,
    AudioCaptureError,
    CommandRunner,
    DesktopAudioCaptureController,
    DictationTranscript,
    DictationTranscriptionClient,
    MediaMuteController,
    MediaMuteSnapshot,
    PipeWireAudioRecorder,
    SandboxForbiddenError,
    parse_wpctl_muted,
    unwrap_dbus_variant,
)
from mypai.desktop.audio_capture import (
    DEFAULT_MAX_CAPTURE_SECONDS as DEFAULT_MAX_DICTATION_SECONDS,
)
from mypai.desktop.audio_capture import (
    DEFAULT_TRANSCRIPTION_TIMEOUT_SECONDS as DEFAULT_DICTATION_TIMEOUT_SECONDS,
)
from mypai.desktop.audio_capture import (
    default_audio_capture_runtime_dir as default_dictation_runtime_dir,
)
from mypai.desktop.audio_capture import (
    ensure_host_audio_environment as ensure_host_dictation_environment,
)

log = logging.getLogger("mypai.desktop.dictation")

DICTATION_CHANNEL_HINT = "desktop_dictate"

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

DictationError = AudioCaptureError

__all__ = [
    "CommandRunner",
    "DBUS_BUS_NAME",
    "DBUS_INTERFACE",
    "DBUS_OBJECT_PATH",
    "DEFAULT_DICTATION_TIMEOUT_SECONDS",
    "DEFAULT_MAX_DICTATION_SECONDS",
    "DICTATION_CHANNEL_HINT",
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
    "KEY_STATE_PRESSED",
    "KEY_STATE_RELEASED",
    "MPRIS_BUS_PREFIX",
    "MPRIS_OBJECT_PATH",
    "MPRIS_PLAYER_INTERFACE",
    "MediaMuteController",
    "MediaMuteSnapshot",
    "PORTAL_BUS_NAME",
    "PORTAL_OBJECT_PATH",
    "PORTAL_REMOTE_DESKTOP_INTERFACE",
    "PORTAL_REQUEST_INTERFACE",
    "PORTAL_REQUEST_MATCH_RULE",
    "PORTAL_SESSION_INTERFACE",
    "PROPERTIES_INTERFACE",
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


def default_remote_desktop_token_path() -> Path:
    """Return ``$XDG_STATE_HOME/mypai/remote-desktop-token`` (0600 opaque portal restore token)."""
    return default_xdg_state_home() / "mypai" / "remote-desktop-token"


@dataclass(frozen=True)
class PasteResult:
    """Result of copying cleaned text and attempting single Ctrl+V paste via RemoteDesktop."""

    copied: bool
    pasted: bool
    fallback_reason: str | None = None


@dataclass(frozen=True)
class DictationResult:
    """End-to-end result of one Channel 1 dictation toggle/stop cycle."""

    ok: bool
    text: str = ""
    raw_text: str = ""
    copied: bool = False
    pasted: bool = False
    fallback_notified: bool = False
    error: str | None = None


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
                    code = int(unwrap_dbus_variant(body[0]))
                    res = unwrap_dbus_variant(body[1])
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
            raw_sh = unwrap_dbus_variant(r1.get("session_handle"))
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

            new_token = unwrap_dbus_variant(r3.get("restore_token"))
            if isinstance(new_token, str) and new_token.strip():
                with contextlib.suppress(OSError):
                    self.write_restore_token(new_token.strip())

            devices_mask = int(unwrap_dbus_variant(r3.get("devices")) or 0)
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
    """Channel 1 local paste-only toggle controller backed by ``DesktopAudioCaptureController``.

    Bypasses Gateway directly to ``local-router`` ``/v1/audio/dictations`` and pastes
    deterministic cleaned text with zero Gateway side-effects.
    """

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
        self._capture = DesktopAudioCaptureController(
            label="Dictation",
            task_name="mypai-dictation-safety-cap",
            media_mute=media_mute,
            recorder=recorder,
            transcriber=transcriber,
            max_duration_seconds=max_duration_seconds,
            on_state_changed=on_state_changed,
            on_cap_reached=self.stop,
        )
        self._paster = paster or WaylandPasteController()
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

    async def toggle(self) -> DictationResult:
        """Toggle voice dictation: Press 1 starts recording, Press 2 stops, transcribes & pastes."""
        if not self.recording:
            return await self.start()
        return await self.stop()

    async def start(self) -> DictationResult:
        """Start media-muting dictation capture (Press 1)."""
        ok, err = await self._capture.start()
        if not ok:
            if self._on_notify is not None and err:
                with contextlib.suppress(Exception):
                    await self._on_notify("Dictation unavailable", err)
            return DictationResult(ok=False, error=err)
        return DictationResult(ok=True)

    async def stop(self) -> DictationResult:
        """Stop capture, immediately restore media/mute, transcribe, unlink WAV, and paste."""
        was_active, transcript, err = await self._capture.stop_and_transcribe()
        if not was_active:
            return DictationResult(ok=True)
        if err is not None or transcript is None:
            if self._on_notify is not None and err:
                with contextlib.suppress(Exception):
                    await self._on_notify("Dictation failed", err)
            return DictationResult(ok=False, error=err or "Dictation transcription failed")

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
        await self._capture.shutdown()
