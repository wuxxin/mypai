"""mypai-desktop-bridge: host GNOME event-driven presence sensor, D-Bus notifier & opt-in GTK4 dialogs.

Runs on the host (zero GNOME Keyring / org.freedesktop.secrets access), exposing a
0600 Unix domain socket at `$XDG_RUNTIME_DIR/mypai/desktop-bridge/desktop-bridge.sock` mounted into
`mypai-gateway`. Delegates persistent D-Bus presence signals & notifications to
``DesktopDbusBackend`` (zero polling loops, zero ``gsettings`` subprocesses).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mypai.defaults import (
    DEFAULT_ATTACHMENT_UPLOAD_TTL_SECONDS,
    DEFAULT_DESKTOP_IDLE_AFK_SECONDS,
    DEFAULT_GATEWAY_URL,
    DEFAULT_ROUTER_BASE_URL,
    default_desktop_bridge_socket,
    default_lifeos_cwd,
    default_lifeos_dir,
    normalize_router_base_url,
    resolve_gateway_token,
)
from mypai.desktop.attention_gui import DesktopVoiceNoteController, VoiceNoteCaptureResult
from mypai.desktop.dbus_backend import DesktopDbusBackend, DesktopPresenceSnapshot
from mypai.desktop.dictation import (
    DictationController,
    DictationResult,
    DictationTranscriptionClient,
    MediaMuteController,
    PipeWireAudioRecorder,
    WaylandPasteController,
)
from mypai.desktop.gsconnect import (
    GSConnectActionError,
    GSConnectMonitor,
    MobilePresenceSnapshot,
    activate_gsconnect_action,
    collect_gsconnect_devices,
    default_allowed_share_roots,
)
from mypai.desktop.inspector import (
    collect_inference_host,
    collect_local_inference_procs,
    collect_local_inference_units,
    collect_mypai_procs,
    collect_mypai_units,
)
from mypai.desktop.shortcuts import (
    SHORTCUT_ID_ATTENTION,
    SHORTCUT_ID_BIOFEEDBACK,
    SHORTCUT_ID_BOARD,
    SHORTCUT_ID_CAPTURE,
    SHORTCUT_ID_CHAT,
    SHORTCUT_ID_DICTATION,
    SHORTCUT_ID_SESSIONS,
    GlobalShortcutsManager,
)
from mypai.desktop.system_ops import SystemOpsManager
from mypai.desktop.tray import RoutingMode, StatusNotifierTray, TrayCallbacks

log = logging.getLogger("mypai.desktop.bridge")

VALID_NOTIFICATION_KINDS: frozenset[str] = frozenset({"inform", "ask", "approval"})
DEFAULT_MAX_DESKTOP_ATTACHMENT_BYTES = 50 * 1024 * 1024
_SAFE_ATTACHMENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,80}$")
_SAFE_ATTACHMENT_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_CD_FILENAME_STAR_RE = re.compile(r"filename\*\s*=\s*(?:[A-Za-z0-9_-]+''|utf-8'')([^;]+)", re.I)
_CD_FILENAME_RE = re.compile(r'filename\s*=\s*(?:"([^"]+)"|([^;\s]+))', re.I)

__all__ = [
    "DesktopBridgeService",
    "DesktopDbusBackend",
    "DesktopPresenceSnapshot",
    "TrackedNotification",
    "VALID_NOTIFICATION_KINDS",
    "create_bridge_app",
    "main",
    "sanitize_desktop_attachment_name",
    "write_callback_token",
]


@dataclass
class TrackedNotification:
    """Active GNOME desktop notification correlated with a gateway request."""

    notification_id: int
    request_id: str | None
    kind: str = "inform"
    title: str = ""
    body: str = ""
    options: list[str] = field(default_factory=list)
    dialog: dict[str, Any] | None = None
    attachment_ids: list[str] = field(default_factory=list)
    preview_attachment_id: str | None = None
    local_attachments: dict[str, Path] = field(default_factory=dict)
    opened_attachment_paths: set[Path] = field(default_factory=set)
    acted: bool = False


def sanitize_desktop_attachment_name(
    raw_name: str | None,
    content_type: str = "application/octet-stream",
) -> str:
    """Produce a safe single-segment filename with a fallback extension."""
    if raw_name:
        base = Path(raw_name).name
        clean = _SAFE_ATTACHMENT_NAME_RE.sub("_", base).strip("._")
        if clean:
            return clean[:100]
    ext = mimetypes.guess_extension(content_type.split(";")[0].strip()) or ".bin"
    return f"attachment{ext}"


def _extract_filename_from_headers(headers: httpx.Headers) -> str | None:
    disposition = headers.get("content-disposition", "")
    if not disposition:
        return None
    m_star = _CD_FILENAME_STAR_RE.search(disposition)
    if m_star:
        return unquote(m_star.group(1).strip().strip('"'))
    m_plain = _CD_FILENAME_RE.search(disposition)
    if m_plain:
        return (m_plain.group(1) or m_plain.group(2) or "").strip() or None
    return None


def default_desktop_attachments_dir(socket_path: Path | None = None) -> Path:
    base = socket_path.parent if socket_path is not None else default_desktop_bridge_socket().parent
    return base / "attachments"


def write_callback_token(socket_path: Path) -> tuple[Path, str]:
    """Generate and atomically write a 0600 bridge callback token next to desktop-bridge.sock."""
    token = secrets.token_urlsafe(32)
    token_path = socket_path.parent / "callback.token"
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".callback.token.", dir=str(socket_path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, token_path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    return token_path, token


class DesktopBridgeService:
    """Core bridge state machine: event-driven presence, notifications, attachments, dialogs."""

    def __init__(
        self,
        *,
        gateway_url: str = DEFAULT_GATEWAY_URL,
        gateway_token: str = "",
        callback_token: str = "",
        afk_threshold_ms: int = DEFAULT_DESKTOP_IDLE_AFK_SECONDS * 1000,
        dbus_backend: DesktopDbusBackend | None = None,
        gsconnect_monitor: GSConnectMonitor | None = None,
        dialog_launcher: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]] | None = None,
        attention_launcher: Callable[[], Any] | None = None,
        capture_runner: Callable[[], Awaitable[tuple[int, dict[str, Any]]]] | None = None,
        wish_capture_runner: Callable[[], Awaitable[tuple[int, dict[str, Any]]]] | None = None,
        wish_dialog_launcher: Callable[[Path | None, str], Any] | None = None,
        biofeedback_launcher: Callable[[], Any] | None = None,
        device_action_runner: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        http_client: httpx.AsyncClient | None = None,
        system_ops: SystemOpsManager | None = None,
        attachments_dir: Path | None = None,
        callback_token_path: Path | None = None,
        max_attachment_bytes: int = DEFAULT_MAX_DESKTOP_ATTACHMENT_BYTES,
        attachment_ttl_seconds: float = float(DEFAULT_ATTACHMENT_UPLOAD_TTL_SECONDS),
        router_base_url: str | None = None,
        tray: StatusNotifierTray | None = None,
        shortcuts: GlobalShortcutsManager | None = None,
        dictation: DictationController | None = None,
        voice_note: DesktopVoiceNoteController | None = None,
        enable_tray: bool = True,
        enable_shortcuts: bool = True,
    ) -> None:
        self._gateway_url = gateway_url.rstrip("/")
        self._router_base_url = normalize_router_base_url(
            router_base_url or DEFAULT_ROUTER_BASE_URL
        )
        self._gateway_token = gateway_token
        self._callback_token = callback_token or gateway_token
        self._callback_token_path = callback_token_path
        self._afk_threshold_ms = max(1_000, int(afk_threshold_ms))
        self._dbus = dbus_backend or DesktopDbusBackend(
            afk_threshold_ms=self._afk_threshold_ms,
            on_action=self.handle_action_invoked,
            on_closed=self.handle_notification_closed,
            on_presence_changed=self._on_presence_changed,
        )
        self._dbus.set_callbacks(
            on_action=self.handle_action_invoked,
            on_closed=self.handle_notification_closed,
            on_presence_changed=self._on_presence_changed,
        )
        self._gsconnect = gsconnect_monitor or GSConnectMonitor(
            on_changed=self._on_mobile_presence_changed,
        )
        self._gsconnect.set_callback(self._on_mobile_presence_changed)
        self._enable_tray = bool(enable_tray)
        self._enable_shortcuts = bool(enable_shortcuts)
        self._tray = tray or StatusNotifierTray()
        self._tray.set_callbacks(
            TrayCallbacks(
                on_open_attention=self.open_attention_gui,
                on_open_webui=self.open_control_plane_ui,
                on_capture_screen=self.capture_screen,
                on_capture_wish=self.capture_ui_wish,
                on_set_routing_mode=self.set_routing_mode,
                on_toggle_dictation=self.toggle_dictation,
                on_toggle_voice_note=self.toggle_voice_note,
                on_refresh_state=self.refresh_tray_from_gateway,
            )
        )
        self._shortcuts = shortcuts or GlobalShortcutsManager()
        self._shortcuts.set_callback(self.handle_shortcut_activated)
        if dictation is not None:
            self._dictation = dictation
        else:
            self._dictation = DictationController(
                media_mute=MediaMuteController(
                    bus_getter=lambda: getattr(self._dbus, "bus", None),
                ),
                recorder=PipeWireAudioRecorder(),
                transcriber=DictationTranscriptionClient(
                    router_base_url=self._router_base_url,
                ),
                paster=WaylandPasteController(
                    bus_getter=lambda: getattr(self._dbus, "bus", None),
                    match_adder=self._dbus_add_match,
                    match_remover=self._dbus_remove_match,
                ),
                on_state_changed=self._on_dictation_recording_changed,
                on_notify=self._send_local_dictation_notice,
            )
        if voice_note is not None:
            self._voice_note = voice_note
        else:
            self._voice_note = DesktopVoiceNoteController(
                media_mute=MediaMuteController(
                    bus_getter=lambda: getattr(self._dbus, "bus", None),
                ),
                recorder=PipeWireAudioRecorder(),
                transcriber=DictationTranscriptionClient(
                    router_base_url=self._router_base_url,
                ),
                on_submit=lambda payload: self._gateway_post("/v1/voice-notes", payload),
                on_state_changed=self._on_voice_note_recording_changed,
                on_notify=self._send_local_dictation_notice,
            )
        self._dialog_launcher = dialog_launcher
        self._attention_launcher = attention_launcher
        self._capture_runner = capture_runner
        self._wish_capture_runner = wish_capture_runner
        self._wish_dialog_launcher = wish_dialog_launcher
        self._biofeedback_launcher = biofeedback_launcher
        self._device_action_runner = device_action_runner
        self._url_opener: Callable[[str], Any] | None = None
        self._file_opener: Callable[[Path], Any] | None = None
        self._http_client = http_client
        self._owns_http = http_client is None
        self.system_ops = system_ops or SystemOpsManager(
            enabled=False, gateway_url=self._gateway_url
        )
        self._attachments_dir = (attachments_dir or default_desktop_attachments_dir()).expanduser()
        self._max_attachment_bytes = max(1024, int(max_attachment_bytes))
        self._attachment_ttl_seconds = max(1.0, float(attachment_ttl_seconds))

        self._presence = DesktopPresenceSnapshot(connected=False)
        self._mobile_presence = MobilePresenceSnapshot(available=False)
        self._last_pushed: dict[str, Any] | None = None
        self._last_pushed_mobile: dict[str, Any] | None = None
        self._notifications: dict[int, TrackedNotification] = {}
        self._req_to_nid: dict[str, int] = {}
        self._open_dialog_procs: dict[str, asyncio.subprocess.Process] = {}
        self._open_dialog_tasks: dict[str, asyncio.Task[None]] = {}
        self._startup_sync_task: asyncio.Task[None] | None = None

    @property
    def presence(self) -> DesktopPresenceSnapshot:
        return self._presence

    @property
    def mobile_presence(self) -> MobilePresenceSnapshot:
        return self._mobile_presence

    @property
    def gsconnect_monitor(self) -> GSConnectMonitor:
        return self._gsconnect

    @property
    def tray(self) -> StatusNotifierTray:
        return self._tray

    @property
    def shortcuts(self) -> GlobalShortcutsManager:
        return self._shortcuts

    @property
    def dictation(self) -> DictationController:
        return self._dictation

    @property
    def voice_note(self) -> DesktopVoiceNoteController:
        return self._voice_note

    @property
    def active_notifications(self) -> dict[int, TrackedNotification]:
        return self._notifications

    @property
    def attachments_dir(self) -> Path:
        return self._attachments_dir

    async def _dbus_add_match(self, rule: str) -> bool:
        add_match = getattr(self._dbus, "add_match", None)
        if callable(add_match):
            return bool(await add_match(rule))
        return False

    async def _dbus_remove_match(self, rule: str) -> None:
        remove_match = getattr(self._dbus, "remove_match", None)
        if callable(remove_match):
            await remove_match(rule)

    def _on_dictation_recording_changed(self, recording: bool) -> None:
        self._tray.update_state(recording=recording)

    def _on_voice_note_recording_changed(self, recording: bool) -> None:
        self._tray.update_state(voice_note_recording=recording)

    async def _send_local_dictation_notice(self, title: str, body: str) -> None:
        """Send a subtle host-local desktop notice for dictation/voice-note status or errors."""
        with contextlib.suppress(Exception):
            await self._dbus.notify(
                title=title,
                body=body,
                urgency="low",
                app_icon="edit-copy-symbolic",
                expire_timeout=3500,
            )

    async def toggle_dictation(self) -> DictationResult:
        """Strictly host-local dictation toggle (Ctrl+Alt+Space or SNI tray only)."""
        if getattr(self._voice_note, "recording", False):
            return DictationResult(ok=False, error="Voice note recording already in progress")
        return await self._dictation.toggle()

    async def toggle_voice_note(self) -> VoiceNoteCaptureResult:
        """Strictly host-local voice-note capture toggle (SNI tray only; never over bridge sock)."""
        if getattr(self._dictation, "recording", False):
            return VoiceNoteCaptureResult(ok=False, error="Dictation recording already in progress")
        return await self._voice_note.toggle()

    async def set_routing_mode(self, mode: RoutingMode) -> dict[str, Any] | None:
        """Update Gateway routing mode via host-only callback.token ``POST /v1/presence/routing``."""
        res = await self._gateway_post("/v1/presence/routing", {"mode": mode})
        if isinstance(res, dict):
            eff_mode = str(res.get("routing_mode") or mode).strip().lower()
            norm_mode: RoutingMode = (
                eff_mode if eff_mode in ("auto", "desktop", "mobile", "dnd") else mode
            )  # type: ignore[assignment]
            pref_chan = str(res.get("preferred_channel") or self._tray.state.preferred_channel)
            self._tray.update_state(routing_mode=norm_mode, preferred_channel=pref_chan)
        return res

    async def refresh_tray_from_gateway(self) -> None:
        """Fetch non-PII attention counts and routing mode from Gateway to refresh SNI tray."""
        att = await self._gateway_get("/v1/attention")
        pres = await self._gateway_get("/v1/presence")
        att_count: int | None = None
        urg_count: int | None = None
        if isinstance(att, dict):
            if isinstance(att.get("count"), int):
                att_count = int(att["count"])
            if isinstance(att.get("urgent_count"), int):
                urg_count = int(att["urgent_count"])
        r_mode: RoutingMode | None = None
        pref_chan: str | None = None
        if isinstance(pres, dict):
            raw_mode = str(pres.get("routing_mode") or "").strip().lower()
            if raw_mode in ("auto", "desktop", "mobile", "dnd"):
                r_mode = raw_mode  # type: ignore[assignment]
            elif pres.get("manual_dnd") is True:
                r_mode = "dnd"
            if isinstance(pres.get("preferred_channel"), str) and pres["preferred_channel"].strip():
                pref_chan = pres["preferred_channel"].strip()
        self._tray.update_state(
            attention_count=att_count,
            urgent_count=urg_count,
            routing_mode=r_mode,
            preferred_channel=pref_chan,
            desktop_dnd=self._presence.dnd,
        )

    async def handle_shortcut_activated(self, shortcut_id: str) -> None:
        """Dispatch a Wayland XDG GlobalShortcuts activation to its locked desktop surface."""
        if shortcut_id == SHORTCUT_ID_ATTENTION:
            await self.open_attention_gui()
            return
        if shortcut_id == SHORTCUT_ID_CAPTURE:
            await self.capture_screen()
            return
        if shortcut_id == SHORTCUT_ID_BOARD:
            await self.open_control_plane_ui("/ui#/board")
            return
        if shortcut_id == SHORTCUT_ID_CHAT:
            await self.open_control_plane_ui("/ui#/chat")
            return
        if shortcut_id == SHORTCUT_ID_SESSIONS:
            await self.open_control_plane_ui("/ui#/sessions")
            return
        if shortcut_id == SHORTCUT_ID_BIOFEEDBACK:
            await self.trigger_biofeedback_checkin()
            return
        if shortcut_id == SHORTCUT_ID_DICTATION:
            await self.toggle_dictation()
            return
        log.debug("Ignoring unknown GlobalShortcuts action_id: %r", shortcut_id)

    async def start(self) -> None:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(base_url=self._gateway_url, timeout=10.0)
        self.prune_stale_attachments()
        connected = await self._dbus.connect()
        self._presence.connected = connected
        await self.sync_presence(force_push=True)
        dbus_bus = getattr(self._dbus, "bus", None)
        dbus_iface = getattr(self._dbus, "dbus_iface", None)
        add_match = getattr(self._dbus, "add_match", None)
        remove_match = getattr(self._dbus, "remove_match", None)
        match_adder = add_match if callable(add_match) else None
        match_remover = remove_match if callable(remove_match) else None
        if dbus_bus is not None or self._gsconnect._bus_factory is not None:
            await self._gsconnect.start(
                bus=dbus_bus,
                dbus_iface=dbus_iface,
                match_adder=match_adder,
                match_remover=match_remover,
            )
            self._mobile_presence = self._gsconnect.snapshot
            await self._push_mobile_presence(force=True)
        if dbus_bus is not None and self._enable_tray:
            with contextlib.suppress(Exception):
                await self._tray.start(
                    bus=dbus_bus,
                    match_adder=match_adder,
                    match_remover=match_remover,
                )
            self._tray.update_state(desktop_dnd=self._presence.dnd)
            with contextlib.suppress(Exception):
                await self.refresh_tray_from_gateway()
        if dbus_bus is not None and self._enable_shortcuts:
            with contextlib.suppress(Exception):
                await self._shortcuts.start(
                    bus=dbus_bus,
                    match_adder=match_adder,
                    match_remover=match_remover,
                )
        if self._last_pushed is None:
            self._startup_sync_task = asyncio.create_task(
                self._retry_initial_presence_push(),
                name="desktop-bridge-initial-presence-sync",
            )

    async def _retry_initial_presence_push(
        self, delays: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0)
    ) -> None:
        """One-shot bounded backoff if gateway boots after bridge (zero ongoing polling)."""
        for delay in delays:
            await asyncio.sleep(delay)
            if self._last_pushed is not None:
                return
            await self._push_presence(force=True)
            if self._last_pushed is not None:
                if self._mobile_presence.available and self._last_pushed_mobile is None:
                    await self._push_mobile_presence(force=True)
                return

    async def stop(self) -> None:
        with contextlib.suppress(Exception):
            await self._dictation.shutdown()
        with contextlib.suppress(Exception):
            await self._voice_note.shutdown()
        if self._startup_sync_task is not None:
            self._startup_sync_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._startup_sync_task
            self._startup_sync_task = None
        for req_id in list(self._open_dialog_procs):
            await self.close_dialog(req_id)

        for nid in list(self._notifications):
            tracked = self._notifications.pop(nid, None)
            if tracked is not None:
                self._prune_tracked_attachments(tracked)
        self._req_to_nid.clear()

        with contextlib.suppress(Exception):
            await self._shortcuts.stop()
        with contextlib.suppress(Exception):
            await self._tray.stop()
        with contextlib.suppress(Exception):
            await self._gsconnect.stop()

        self._presence.connected = False
        self._presence.active = False
        with contextlib.suppress(Exception):
            await self._push_presence(force=True)

        await self._dbus.disconnect()
        if self._owns_http and self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

    def _auth_headers(self) -> dict[str, str]:
        token = self._callback_token or self._gateway_token
        return {"Authorization": f"Bearer {token}"} if token else {}

    async def _gateway_get(self, path: str) -> dict[str, Any] | None:
        if self._http_client is None:
            return None
        try:
            resp = await self._http_client.get(path, headers=self._auth_headers())
            if resp.status_code >= 400:
                log.warning("Gateway GET %s returned %s", path, resp.status_code)
                return None
            return resp.json() if resp.content else None
        except Exception as exc:
            log.warning("Gateway GET %s failed: %s", path, exc)
            return None

    async def _gateway_post(self, path: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        if self._http_client is None:
            return None
        try:
            resp = await self._http_client.post(path, json=payload, headers=self._auth_headers())
            if resp.status_code >= 400:
                log.warning("Gateway POST %s returned %s", path, resp.status_code)
                return None
            return resp.json() if resp.content else {"ok": True}
        except Exception as exc:
            log.warning("Gateway POST %s failed: %s", path, exc)
            return None

    async def _on_presence_changed(self, snapshot: DesktopPresenceSnapshot) -> None:
        self._presence = snapshot
        self._tray.update_state(desktop_dnd=snapshot.dnd)
        await self._push_presence()

    async def _on_mobile_presence_changed(self, snapshot: MobilePresenceSnapshot) -> None:
        self._mobile_presence = snapshot
        await self._push_mobile_presence()

    async def sync_mobile_presence(self, *, force_push: bool = False) -> MobilePresenceSnapshot:
        """Refresh GSConnect mobile presence and push delta to gateway ``POST /v1/presence/mobile``."""
        self._mobile_presence = await self._gsconnect.refresh(force_emit=False)
        await self._push_mobile_presence(force=force_push)
        return self._mobile_presence

    async def _push_mobile_presence(self, *, force: bool = False) -> None:
        snap = self._mobile_presence.to_dict()
        changed = self._last_pushed_mobile is None or snap != self._last_pushed_mobile
        if force or changed:
            res = await self._gateway_post("/v1/presence/mobile", snap)
            if res is not None:
                self._last_pushed_mobile = snap

    async def sync_presence(self, *, force_push: bool = False) -> DesktopPresenceSnapshot:
        """Read initial presence snapshot from the event-driven backend and push to gateway."""
        if not self._dbus.connected:
            await self._dbus.connect()
        if self._dbus.connected:
            self._presence = await self._dbus.refresh_presence()
        else:
            self._presence = DesktopPresenceSnapshot(connected=False)
        await self._push_presence(force=force_push)
        return self._presence

    async def _push_presence(self, *, force: bool = False) -> None:
        snap = self._presence.to_dict()
        changed = self._last_pushed is None or (
            snap["active"] != self._last_pushed.get("active")
            or snap["locked"] != self._last_pushed.get("locked")
            or snap["dnd"] != self._last_pushed.get("dnd")
            or snap["connected"] != self._last_pushed.get("connected")
        )
        if force or changed:
            res = await self._gateway_post("/v1/presence/desktop", snap)
            if res is not None:
                self._last_pushed = snap

    def _active_attachment_paths(self, *, exclude_nid: int | None = None) -> set[Path]:
        active: set[Path] = set()
        for nid, tracked in self._notifications.items():
            if exclude_nid is not None and nid == exclude_nid:
                continue
            active.update(tracked.local_attachments.values())
        return active

    def _prune_tracked_attachments(
        self,
        tracked: TrackedNotification,
        *,
        keep_paths: set[Path] | None = None,
        force_opened: bool = False,
    ) -> int:
        still_used = self._active_attachment_paths(exclude_nid=tracked.notification_id)
        if keep_paths:
            still_used |= keep_paths
        removed = 0
        for path in set(tracked.local_attachments.values()):
            if path in still_used:
                continue
            if not force_opened and path in tracked.opened_attachment_paths:
                continue
            try:
                if path.is_file():
                    path.unlink()
                    removed += 1
            except OSError:
                log.debug("Could not unlink cached desktop attachment %s", path, exc_info=True)
        return removed

    def prune_stale_attachments(self, *, max_age_seconds: float | None = None) -> int:
        """Remove cached desktop attachment files older than TTL (sparing active notifications)."""
        if not self._attachments_dir.is_dir():
            return 0
        ttl = self._attachment_ttl_seconds if max_age_seconds is None else max(0.0, max_age_seconds)
        cutoff = time.time() - ttl
        active_paths = {p.resolve() for p in self._active_attachment_paths() if p.exists()}
        removed = 0
        for entry in self._attachments_dir.iterdir():
            if not entry.is_file() or entry.name.startswith("."):
                continue
            try:
                resolved = entry.resolve()
                if resolved in active_paths:
                    continue
                if entry.stat().st_mtime <= cutoff:
                    entry.unlink()
                    removed += 1
            except OSError:
                continue
        return removed

    async def _download_attachment(self, attachment_id: str) -> Path | None:
        """Download a single attachment from gateway ``GET /v1/attachments/{id}`` into runtime cache."""
        clean_id = attachment_id.strip()
        if not _SAFE_ATTACHMENT_ID_RE.fullmatch(clean_id):
            log.warning("Skipping unsafe attachment_id: %r", attachment_id)
            return None
        if self._http_client is None:
            return None

        self._attachments_dir.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(self._attachments_dir, 0o700)

        tmp_name: str | None = None
        try:
            async with self._http_client.stream(
                "GET",
                f"/v1/attachments/{clean_id}",
                headers=self._auth_headers(),
            ) as resp:
                if resp.status_code >= 400:
                    log.warning(
                        "Gateway GET /v1/attachments/%s returned %s", clean_id, resp.status_code
                    )
                    return None
                raw_len = resp.headers.get("content-length", "").strip()
                if raw_len.isdigit() and int(raw_len) > self._max_attachment_bytes:
                    log.warning(
                        "Attachment %s exceeds max_attachment_bytes (%s > %s)",
                        clean_id,
                        raw_len,
                        self._max_attachment_bytes,
                    )
                    return None

                content_type = resp.headers.get("content-type", "application/octet-stream")
                raw_filename = _extract_filename_from_headers(resp.headers)
                safe_name = sanitize_desktop_attachment_name(raw_filename, content_type)
                dest = (self._attachments_dir / f"{clean_id}-{safe_name}").resolve()
                root_resolved = self._attachments_dir.resolve()
                if dest.parent != root_resolved:
                    log.warning("Refusing attachment path outside cache dir: %s", dest)
                    return None

                fd, tmp_name = tempfile.mkstemp(prefix=".att.", dir=str(root_resolved))
                os.fchmod(fd, 0o600)
                total = 0
                with os.fdopen(fd, "wb") as fh:
                    async for chunk in resp.aiter_bytes():
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > self._max_attachment_bytes:
                            log.warning(
                                "Attachment %s stream exceeded max_attachment_bytes (%s)",
                                clean_id,
                                self._max_attachment_bytes,
                            )
                            fh.close()
                            with contextlib.suppress(OSError):
                                os.unlink(tmp_name)
                            return None
                        fh.write(chunk)
                os.replace(tmp_name, dest)
                tmp_name = None
                return dest
        except Exception as exc:
            log.warning("Failed to download attachment %s from gateway: %s", clean_id, exc)
            return None
        finally:
            if tmp_name is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)

    async def _download_notification_attachments(
        self,
        attachment_ids: list[str],
        preview_attachment_id: str | None,
    ) -> dict[str, Path]:
        ordered_ids: list[str] = []
        seen: set[str] = set()
        for raw in attachment_ids:
            aid = str(raw).strip()
            if aid and aid not in seen:
                seen.add(aid)
                ordered_ids.append(aid)
        if preview_attachment_id:
            prev = str(preview_attachment_id).strip()
            if prev and prev not in seen:
                seen.add(prev)
                ordered_ids.append(prev)
        if not ordered_ids:
            return {}

        self.prune_stale_attachments()
        downloaded: dict[str, Path] = {}
        for aid in ordered_ids:
            local = await self._download_attachment(aid)
            if local is not None:
                downloaded[aid] = local
        return downloaded

    async def send_notification(
        self,
        *,
        title: str,
        body: str,
        urgency: str = "normal",
        app_icon: str = "dialog-information",
        actions: list[tuple[str, str]] | None = None,
        request_id: str | None = None,
        kind: str = "inform",
        options: list[str] | None = None,
        dialog: dict[str, Any] | None = None,
        attachment_ids: list[str] | None = None,
        preview_attachment_id: str | None = None,
        replaces_id: int = 0,
        resident: bool = False,
        expire_timeout: int | None = None,
    ) -> int:
        norm_kind = str(kind or "inform").strip().lower()
        if norm_kind not in VALID_NOTIFICATION_KINDS:
            raise ValueError(
                f"Unsupported notification kind {kind!r}; "
                f"expected one of {', '.join(sorted(VALID_NOTIFICATION_KINDS))}"
            )

        eff_request_id = request_id
        eff_urgency = urgency
        eff_resident = resident
        eff_timeout = expire_timeout

        att_id_list = [str(a).strip() for a in (attachment_ids or []) if str(a).strip()]
        norm_preview = (
            str(preview_attachment_id).strip()
            if isinstance(preview_attachment_id, str) and preview_attachment_id.strip()
            else None
        )
        local_attachments = await self._download_notification_attachments(att_id_list, norm_preview)
        preview_path: Path | None = (
            local_attachments.get(norm_preview) if norm_preview is not None else None
        )

        effective_actions = list(actions or [])
        if (
            norm_kind == "inform"
            and (eff_request_id or local_attachments)
            and not any(aid == "default" for aid, _ in effective_actions)
        ):
            effective_actions.append(("default", "Open"))

        notify_kwargs: dict[str, Any] = {
            "title": title,
            "body": body,
            "urgency": eff_urgency,
            "app_icon": app_icon,
            "actions": effective_actions,
        }
        if replaces_id:
            notify_kwargs["replaces_id"] = int(replaces_id)
        if preview_path is not None:
            notify_kwargs["image_path"] = str(preview_path)
        if eff_resident:
            notify_kwargs["resident"] = True
        if eff_timeout is not None:
            notify_kwargs["expire_timeout"] = int(eff_timeout)

        try:
            nid = await self._dbus.notify(**notify_kwargs)
        except Exception:
            for path in local_attachments.values():
                with contextlib.suppress(OSError):
                    if path.is_file():
                        path.unlink()
            raise

        previous = self._notifications.get(nid)
        stale_by_req: TrackedNotification | None = None
        if eff_request_id:
            old_nid = self._req_to_nid.get(eff_request_id)
            if old_nid is not None and old_nid != nid:
                stale_by_req = self._notifications.pop(old_nid, None)
        tracked = TrackedNotification(
            notification_id=nid,
            request_id=eff_request_id,
            kind=norm_kind,
            title=title,
            body=body,
            options=list(options or []),
            dialog=dialog,
            attachment_ids=att_id_list,
            preview_attachment_id=norm_preview,
            local_attachments=local_attachments,
        )
        self._notifications[nid] = tracked
        if previous is not None:
            self._prune_tracked_attachments(
                previous, keep_paths=set(tracked.local_attachments.values())
            )
        if stale_by_req is not None:
            self._prune_tracked_attachments(
                stale_by_req, keep_paths=set(tracked.local_attachments.values())
            )
        if eff_request_id:
            self._req_to_nid[eff_request_id] = nid
        return nid

    async def close_notification(self, notification_id: int) -> bool:
        tracked = self._notifications.pop(notification_id, None)
        if tracked is not None:
            if tracked.request_id and self._req_to_nid.get(tracked.request_id) == notification_id:
                self._req_to_nid.pop(tracked.request_id, None)
            if tracked.request_id:
                await self.close_dialog(tracked.request_id)
            self._prune_tracked_attachments(tracked)
        await self._dbus.close_notification(notification_id)
        return tracked is not None

    async def close_request(self, request_id: str) -> bool:
        """Close both the GNOME notification and any open GTK4 dialog for request_id."""
        closed = await self.close_dialog(request_id)
        nid = self._req_to_nid.pop(request_id, None)
        if nid is not None:
            tracked = self._notifications.pop(nid, None)
            if tracked is not None:
                self._prune_tracked_attachments(tracked)
            await self._dbus.close_notification(nid)
            closed = True
        return closed

    async def close_dialog(self, request_id: str) -> bool:
        """Terminate any open GTK4/Libadwaita dialog subprocess for request_id."""
        proc = self._open_dialog_procs.pop(request_id, None)
        task = self._open_dialog_tasks.pop(request_id, None)
        closed = False
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            closed = True
        if task is not None and not task.done():
            task.cancel()
        return closed

    async def _open_local_file(self, path: Path) -> bool:
        try:
            opener = self._file_opener
            if callable(opener):
                opener(path)
            else:
                await asyncio.create_subprocess_exec(
                    "xdg-open",
                    str(path),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    start_new_session=True,
                )
            return True
        except Exception as exc:
            log.warning("Failed to open local attachment %s via xdg-open: %s", path, exc)
            return False

    async def handle_action_invoked(self, notification_id: int, action_key: str) -> None:
        tracked = self._notifications.get(notification_id)
        if tracked is not None:
            tracked.acted = True

        if action_key == "attention:open" or action_key.startswith("attention:"):
            await self.open_attention_gui()
            return

        if action_key.startswith("approve:"):
            req_id = action_key.split(":", 1)[1]
            await self._gateway_post(
                f"/v1/approvals/{req_id}/resolve",
                {"decision": "approved", "resolved_by": "desktop"},
            )
            await self.close_request(req_id)
            return

        if action_key.startswith("deny:"):
            req_id = action_key.split(":", 1)[1]
            await self._gateway_post(
                f"/v1/approvals/{req_id}/resolve",
                {"decision": "denied", "resolved_by": "desktop"},
            )
            await self.close_request(req_id)
            return

        if action_key.startswith("react:"):
            rest = action_key.split(":", 1)[1].strip()
            inform_id = ""
            emoji = ""
            if ":" in rest:
                cand_id, cand_emoji = rest.split(":", 1)
                if cand_id.startswith("IN-") or (
                    tracked is not None and tracked.request_id == cand_id
                ):
                    inform_id = cand_id.strip()
                    emoji = cand_emoji.strip()
            if not inform_id:
                inform_id = tracked.request_id if (tracked and tracked.request_id) else ""
                emoji = rest
            if inform_id and emoji:
                await self._gateway_post(
                    f"/v1/informs/{inform_id}/react",
                    {"emoji": emoji, "channel": "desktop"},
                )
                await self.close_request(inform_id)
                if notification_id in self._notifications:
                    await self.close_notification(notification_id)
            return

        if action_key.startswith("read:"):
            rest = action_key.split(":", 1)[1].strip()
            inform_id = rest or (tracked.request_id if (tracked and tracked.request_id) else "")
            if inform_id:
                await self._gateway_post(
                    f"/v1/informs/{inform_id}/read",
                    {"read_channel": "desktop"},
                )
                await self.close_request(inform_id)
                if notification_id in self._notifications:
                    await self.close_notification(notification_id)
            return

        if action_key.startswith("open_attachment:"):
            rest = action_key.split(":", 1)[1].strip()
            inform_id = tracked.request_id if (tracked and tracked.request_id) else ""
            att_id = rest
            if ":" in rest:
                cand_id, cand_att = rest.split(":", 1)
                if cand_id.startswith("IN-") or (
                    tracked is not None and tracked.request_id == cand_id
                ):
                    inform_id = cand_id.strip()
                    att_id = cand_att.strip()
            if tracked is not None:
                local_path = tracked.local_attachments.get(att_id) if att_id else None
                if local_path is None and not att_id and tracked.local_attachments:
                    local_path = next(iter(tracked.local_attachments.values()))
                if local_path is not None and local_path.is_file():
                    tracked.opened_attachment_paths.add(local_path)
                    await self._open_local_file(local_path)
            if inform_id and (tracked is None or tracked.kind == "inform"):
                await self._gateway_post(
                    f"/v1/informs/{inform_id}/read",
                    {"read_channel": "desktop"},
                )
            await self.close_notification(notification_id)
            return

        if action_key == "default":
            if tracked is None:
                return
            if tracked.local_attachments:
                target_id = (
                    tracked.preview_attachment_id
                    if (
                        tracked.preview_attachment_id
                        and tracked.preview_attachment_id in tracked.local_attachments
                    )
                    else next(iter(tracked.local_attachments))
                )
                local_path = tracked.local_attachments[target_id]
                if local_path.is_file():
                    tracked.opened_attachment_paths.add(local_path)
                    await self._open_local_file(local_path)
            if tracked.kind == "inform" and tracked.request_id:
                await self._gateway_post(
                    f"/v1/informs/{tracked.request_id}/read",
                    {"read_channel": "desktop"},
                )
                await self.close_notification(notification_id)
            return

        if action_key.startswith("pick:"):
            parts = action_key.split(":", 2)
            if len(parts) == 3:
                req_id, idx_str = parts[1], parts[2]
                opt_label = idx_str
                if tracked is not None and idx_str.isdigit():
                    idx = int(idx_str)
                    if 0 <= idx < len(tracked.options):
                        opt_label = tracked.options[idx]
                await self._gateway_post(
                    f"/v1/asks/{req_id}/answer",
                    {
                        "selected_options": [opt_label],
                        "answer": opt_label,
                        "resolved_by": "desktop",
                    },
                )
                await self.close_request(req_id)
            return

        if action_key.startswith("open_ui:"):
            next_path = action_key.split(":", 1)[1].strip() or "/ui"
            await self.open_control_plane_ui(next_path)
            return

        if action_key.startswith(("details:", "answer:")):
            req_id = action_key.split(":", 1)[1]
            spec = dict(tracked.dialog) if (tracked and tracked.dialog) else {}
            if not spec:
                spec = {
                    "kind": "approval" if action_key.startswith("details:") else "ask",
                    "request_id": req_id,
                    "title": tracked.title if tracked else req_id,
                    "summary": tracked.body if tracked else "",
                    "options": tracked.options if tracked else [],
                }
            spec.setdefault("request_id", req_id)
            self._spawn_dialog_task(req_id, spec)

    async def open_attention_gui(self) -> dict[str, Any]:
        """Launch the native GTK4/Libadwaita Quick-Attention GUI (``mypai-attention``) detached."""
        try:
            launcher = self._attention_launcher
            if callable(launcher):
                res = launcher()
                if asyncio.iscoroutine(res):
                    await res
                return {"ok": True, "launched": True}

            env = dict(os.environ)
            env["PRINCIPAL_GATEWAY_URL"] = self._gateway_url
            if self._callback_token_path is not None:
                env["MYPAI_BRIDGE_CALLBACK_TOKEN_PATH"] = str(self._callback_token_path)
            src_dir = str(Path(__file__).resolve().parent.parent.parent)
            existing_py = env.get("PYTHONPATH", "")
            if src_dir not in existing_py.split(":"):
                env["PYTHONPATH"] = f"{src_dir}:{existing_py}" if existing_py else src_dir

            bin_path = shutil.which("mypai-attention")
            if bin_path:
                cmd = [bin_path]
            else:
                cmd = [sys.executable, "-m", "mypai.desktop.attention_gui"]

            await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                env=env,
                start_new_session=True,
            )
            return {"ok": True, "launched": True}
        except Exception as exc:
            log.warning("Failed to launch mypai-attention GUI: %s", exc)
            return {"ok": False, "launched": False, "error": str(exc)}

    async def open_control_plane_ui(self, next_path: str = "/ui") -> dict[str, Any]:
        """Mint a 30s one-time UI launch ticket via gateway callback.token and open in browser."""
        clean_next = (
            next_path.strip() if isinstance(next_path, str) and next_path.strip() else "/ui"
        )
        if clean_next.startswith("#"):
            clean_next = f"/ui{clean_next}"
        res = await self._gateway_post("/v1/ui/tickets", {"next": clean_next})
        if not isinstance(res, dict) or not res.get("url"):
            return {"ok": False, "error": "Failed to mint UI launch ticket from gateway"}
        url = str(res["url"])
        try:
            opener = getattr(self, "_url_opener", None)
            if callable(opener):
                opener(url)
            else:
                await asyncio.create_subprocess_exec(
                    "xdg-open",
                    url,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    start_new_session=True,
                )
        except Exception as exc:
            log.warning("Failed to launch browser via xdg-open: %s", exc)
            return {"ok": False, "error": f"xdg-open failed: {exc}", "url": url}
        return {"ok": True, "url": url, "expires_in": res.get("expires_in")}

    async def capture_screen(self, *, timeout: float = 120.0) -> tuple[int, dict[str, Any]]:
        """Invoke host ``mypai-capture --upload`` (unconditionally interactive GNOME portal)."""
        if self._capture_runner is not None:
            return await self._capture_runner()

        env = dict(os.environ)
        env["PRINCIPAL_GATEWAY_URL"] = self._gateway_url
        if self._callback_token_path is not None:
            env["MYPAI_BRIDGE_CALLBACK_TOKEN_PATH"] = str(self._callback_token_path)
        src_dir = str(Path(__file__).resolve().parent.parent.parent)
        existing_py = env.get("PYTHONPATH", "")
        if src_dir not in existing_py.split(":"):
            env["PYTHONPATH"] = f"{src_dir}:{existing_py}" if existing_py else src_dir

        bin_path = shutil.which("mypai-capture")
        eff_timeout = max(5.0, float(timeout))
        if bin_path:
            cmd = [
                bin_path,
                "--upload",
                "--gateway-url",
                self._gateway_url,
                "--timeout",
                str(eff_timeout),
            ]
        else:
            cmd = [
                sys.executable,
                "-m",
                "mypai.desktop.capture",
                "--upload",
                "--gateway-url",
                self._gateway_url,
                "--timeout",
                str(eff_timeout),
            ]

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(),
                timeout=eff_timeout + 10.0,
            )
        except TimeoutError:
            return 504, {"ok": False, "error": "Interactive screen capture timed out"}
        except Exception as exc:
            log.warning("Failed to invoke mypai-capture: %s", exc)
            return 502, {"ok": False, "error": f"Failed to invoke mypai-capture: {exc}"}

        rc = proc.returncode if proc.returncode is not None else 1
        stderr_text = stderr_b.decode("utf-8", errors="replace").strip()
        stdout_text = stdout_b.decode("utf-8", errors="replace").strip()
        if rc == 2:
            return 409, {
                "ok": False,
                "cancelled": True,
                "error": stderr_text or "Screenshot cancelled by Principal",
            }
        if rc == 3:
            return 403, {
                "ok": False,
                "error": stderr_text or "mypai-capture cannot run inside a sandbox",
            }
        if rc != 0:
            return 502, {
                "ok": False,
                "error": stderr_text or f"mypai-capture exited with status {rc}",
            }

        try:
            parsed = json.loads(stdout_text)
        except ValueError:
            return 502, {"ok": False, "error": "mypai-capture returned invalid JSON"}
        if not isinstance(parsed, dict) or not parsed.get("attachment_id"):
            return 502, {"ok": False, "error": "mypai-capture response missing attachment_id"}

        att_obj = parsed.get("attachment") if isinstance(parsed.get("attachment"), dict) else {}
        return 200, {
            "ok": True,
            "attachment_id": str(parsed["attachment_id"]),
            "filename": att_obj.get("filename")
            or Path(str(parsed.get("path") or "capture.png")).name,
            "mime_type": str(att_obj.get("mime_type") or "image/png"),
            "size_bytes": att_obj.get("size_bytes"),
        }

    async def capture_ui_wish(self, *, timeout: float = 120.0) -> dict[str, Any]:
        """Host-local SNI tray flow: capture via ``mypai-capture`` then open GTK4 Wish dialog."""
        if self._wish_capture_runner is not None:
            rc, res = await self._wish_capture_runner()
            if rc != 200 or not res.get("ok"):
                return res
            raw_path = str(res.get("path") or "").strip()
            img_path = Path(raw_path) if raw_path else None
            launch_res = await self.open_wish_dialog(img_path, source="tray")
            return {"ok": bool(launch_res.get("ok")), "path": raw_path, **launch_res}

        env = dict(os.environ)
        env["PRINCIPAL_GATEWAY_URL"] = self._gateway_url
        if self._callback_token_path is not None:
            env["MYPAI_BRIDGE_CALLBACK_TOKEN_PATH"] = str(self._callback_token_path)
        src_dir = str(Path(__file__).resolve().parent.parent.parent)
        existing_py = env.get("PYTHONPATH", "")
        if src_dir not in existing_py.split(":"):
            env["PYTHONPATH"] = f"{src_dir}:{existing_py}" if existing_py else src_dir

        bin_path = shutil.which("mypai-capture")
        eff_timeout = max(5.0, float(timeout))
        base = [bin_path] if bin_path else [sys.executable, "-m", "mypai.desktop.capture"]
        cmd = [*base, "--timeout", str(eff_timeout)]

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(),
                timeout=eff_timeout + 10.0,
            )
        except TimeoutError:
            return {"ok": False, "error": "Interactive wish capture timed out"}
        except Exception as exc:
            log.warning("Failed to invoke mypai-capture for UI wish: %s", exc)
            return {"ok": False, "error": f"Failed to invoke mypai-capture: {exc}"}

        rc = proc.returncode if proc.returncode is not None else 1
        stderr_text = stderr_b.decode("utf-8", errors="replace").strip()
        stdout_text = stdout_b.decode("utf-8", errors="replace").strip()
        if rc == 2:
            return {
                "ok": False,
                "cancelled": True,
                "error": stderr_text or "Wish capture cancelled",
            }
        if rc != 0:
            return {
                "ok": False,
                "error": stderr_text or f"mypai-capture exited with status {rc}",
            }
        try:
            parsed = json.loads(stdout_text)
        except ValueError:
            return {"ok": False, "error": "mypai-capture returned invalid JSON"}
        raw_path = str(parsed.get("path") or "").strip() if isinstance(parsed, dict) else ""
        if not raw_path:
            return {"ok": False, "error": "mypai-capture response missing path"}

        launch_res = await self.open_wish_dialog(Path(raw_path), source="tray")
        return {"ok": bool(launch_res.get("ok")), "path": raw_path, **launch_res}

    async def open_wish_dialog(
        self,
        image_path: Path | None = None,
        *,
        source: str = "tray",
    ) -> dict[str, Any]:
        """Launch standalone lightweight GTK4 Wish dialog for a captured screenshot."""
        try:
            launcher = self._wish_dialog_launcher
            if callable(launcher):
                res = launcher(image_path, source)
                if asyncio.iscoroutine(res):
                    await res
                return {"ok": True, "launched": True}

            env = dict(os.environ)
            env["PRINCIPAL_GATEWAY_URL"] = self._gateway_url
            if self._callback_token_path is not None:
                env["MYPAI_BRIDGE_CALLBACK_TOKEN_PATH"] = str(self._callback_token_path)
            src_dir = str(Path(__file__).resolve().parent.parent.parent)
            existing_py = env.get("PYTHONPATH", "")
            if src_dir not in existing_py.split(":"):
                env["PYTHONPATH"] = f"{src_dir}:{existing_py}" if existing_py else src_dir

            bin_path = shutil.which("mypai-attention")
            base = [bin_path] if bin_path else [sys.executable, "-m", "mypai.desktop.attention_gui"]
            cmd = [*base, "--wish-dialog", "--wish-source", source]
            if image_path is not None:
                cmd.extend(["--wish-image", str(image_path)])

            await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                env=env,
                start_new_session=True,
            )
            return {"ok": True, "launched": True}
        except Exception as exc:
            log.warning("Failed to launch GTK4 Wish dialog: %s", exc)
            return {"ok": False, "launched": False, "error": str(exc)}

    async def trigger_biofeedback_checkin(self) -> dict[str, Any]:
        """Trigger instant on-demand ``(Bio)-Feedback`` A2UI check-in and focus ``mypai-attention``."""
        triggered = False
        trigger_error: str | None = None
        try:
            launcher = self._biofeedback_launcher
            if callable(launcher):
                res = launcher()
                if asyncio.iscoroutine(res):
                    await res
                triggered = True
            else:
                lifeos_dir = default_lifeos_dir()
                bio_script = lifeos_dir / "TOOLS" / "BioFeedback.ts"
                bun_bin = shutil.which("bun")
                if not bio_script.is_file():
                    trigger_error = f"BioFeedback tool not found at {bio_script}"
                elif not bun_bin:
                    trigger_error = "'bun' executable not found on PATH"
                else:
                    env = dict(os.environ)
                    env["PRINCIPAL_GATEWAY_URL"] = self._gateway_url
                    env.setdefault("LIFEOS_DIR", str(lifeos_dir))
                    env.setdefault("LIFEOS_CWD", str(default_lifeos_cwd()))
                    tok = self._gateway_token or resolve_gateway_token()
                    if tok:
                        env["PRINCIPAL_GATEWAY_TOKEN"] = tok
                    await asyncio.create_subprocess_exec(
                        bun_bin,
                        str(bio_script),
                        "checkin",
                        "--source",
                        "desktop",
                        stdin=asyncio.subprocess.DEVNULL,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                        env=env,
                        start_new_session=True,
                    )
                    triggered = True
        except Exception as exc:
            trigger_error = str(exc)
            log.warning("Failed to trigger Bio-Feedback check-in: %s", exc)

        if trigger_error:
            await self._send_local_dictation_notice("(Bio)-Feedback check-in", trigger_error)

        att_res = await self.open_attention_gui()
        return {
            "ok": triggered and bool(att_res.get("ok")),
            "triggered": triggered,
            "attention_opened": bool(att_res.get("ok")),
            "error": trigger_error or att_res.get("error"),
        }

    async def execute_device_action(
        self,
        device_id: str,
        *,
        action: str,
        url: str | None = None,
        text: str | None = None,
        file_path: str | None = None,
        attachment_id: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Execute a strictly allowlisted GSConnect Quick Action on the host session D-Bus."""
        eff_file_path = file_path
        extra_roots: list[Path] = []
        if action == "share_file" and not (eff_file_path or "").strip() and attachment_id:
            downloaded = await self._download_attachment(attachment_id)
            if downloaded is None:
                return 404, {
                    "ok": False,
                    "error": f"Attachment {attachment_id} could not be fetched for share_file",
                }
            eff_file_path = str(downloaded)
            extra_roots.append(self._attachments_dir)

        allowed_roots = default_allowed_share_roots(extra_roots=extra_roots)
        runner = self._device_action_runner
        try:
            if runner is not None:
                res = await runner(
                    device_id,
                    action=action,
                    url=url,
                    text=text,
                    file_path=eff_file_path,
                    allowed_share_roots=allowed_roots,
                )
            else:
                dbus_bus = getattr(self._dbus, "bus", None)
                res = await activate_gsconnect_action(
                    device_id,
                    action=action,
                    url=url,
                    text=text,
                    file_path=eff_file_path,
                    allowed_share_roots=allowed_roots,
                    bus=dbus_bus,
                )
            return 200, res
        except GSConnectActionError as exc:
            return exc.status_code, {"ok": False, "error": str(exc)}
        except Exception as exc:
            log.warning("GSConnect device action failed: %s", exc, exc_info=True)
            return 503, {"ok": False, "error": str(exc)}

    async def handle_notification_closed(self, notification_id: int, reason: int) -> None:
        tracked = self._notifications.pop(notification_id, None)
        if tracked is None:
            return
        if tracked.request_id and self._req_to_nid.get(tracked.request_id) == notification_id:
            self._req_to_nid.pop(tracked.request_id, None)
        self._prune_tracked_attachments(tracked)
        # reason == 2 -> explicitly dismissed by user without clicking an action
        if (
            reason == 2
            and not tracked.acted
            and tracked.request_id
            and tracked.kind in ("approval", "ask")
        ):
            await self._gateway_post(
                "/v1/desktop/dismissed",
                {
                    "request_id": tracked.request_id,
                    "kind": tracked.kind,
                    "notification_id": notification_id,
                    "reason": reason,
                },
            )

    def _spawn_dialog_task(self, request_id: str, spec: dict[str, Any]) -> None:
        if request_id in self._open_dialog_tasks and not self._open_dialog_tasks[request_id].done():
            return

        async def _runner() -> None:
            try:
                if self._dialog_launcher is not None:
                    result = await self._dialog_launcher(spec)
                else:
                    result = await self._run_dialog_subprocess(request_id, spec)
                if not result or not result.get("submitted"):
                    return
                if result.get("kind") == "approval":
                    delivered = await self._gateway_post(
                        f"/v1/approvals/{request_id}/resolve",
                        {
                            "decision": result.get("decision", "denied"),
                            "resolved_by": "desktop",
                            "note": result.get("note"),
                        },
                    )
                else:
                    raw_form = result.get("form_answers")
                    if not isinstance(raw_form, dict):
                        raw_form = result.get("answers")
                    form_answers = raw_form if isinstance(raw_form, dict) else {}
                    delivered = await self._gateway_post(
                        f"/v1/asks/{request_id}/answer",
                        {
                            "selected_options": result.get("selected_options") or [],
                            "answer": result.get("answer") or "",
                            "form_answers": form_answers,
                            "resolved_by": "desktop",
                        },
                    )
                if delivered is not None:
                    await self.close_request(request_id)
                else:
                    log.warning(
                        "Failed to deliver desktop dialog response for %s; leaving notification open",
                        request_id,
                    )
            except asyncio.CancelledError:
                return
            except Exception:
                log.warning("Desktop dialog task failed for %s", request_id, exc_info=True)
            finally:
                self._open_dialog_tasks.pop(request_id, None)

        self._open_dialog_tasks[request_id] = asyncio.create_task(
            _runner(), name=f"desktop-dialog-{request_id}"
        )

    async def _run_dialog_subprocess(
        self, request_id: str, spec: dict[str, Any]
    ) -> dict[str, Any] | None:
        env = dict(os.environ)
        src_dir = str(Path(__file__).resolve().parent.parent.parent)
        existing_py = env.get("PYTHONPATH", "")
        if src_dir not in existing_py.split(":"):
            env["PYTHONPATH"] = f"{src_dir}:{existing_py}" if existing_py else src_dir

        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "mypai.desktop.dialog",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self._open_dialog_procs[request_id] = proc
        try:
            stdout, stderr = await proc.communicate(json.dumps(spec).encode("utf-8"))
            if proc.returncode != 0:
                if stderr:
                    log.debug(
                        "Dialog %s exited rc=%s: %s", request_id, proc.returncode, stderr[:200]
                    )
                return None
            text = stdout.decode("utf-8", errors="ignore").strip()
            return json.loads(text) if text else None
        finally:
            self._open_dialog_procs.pop(request_id, None)


def create_bridge_app(service: DesktopBridgeService) -> Starlette:
    """Create Starlette HTTP app served over $XDG_RUNTIME_DIR/mypai/desktop-bridge/desktop-bridge.sock."""

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        await service.start()
        try:
            yield
        finally:
            await service.stop()

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "ok": True,
                "dbus_connected": service.presence.connected,
                "active_notifications": len(service.active_notifications),
                "system_ops_enabled": service.system_ops.enabled,
                "presence": service.presence.to_dict(),
                "mobile_presence": service.mobile_presence.to_dict(),
            }
        )

    async def get_presence(_request: Request) -> JSONResponse:
        return JSONResponse(service.presence.to_dict())

    async def get_mobile_presence(_request: Request) -> JSONResponse:
        return JSONResponse(service.mobile_presence.to_dict())

    async def get_mypai(request: Request) -> JSONResponse:
        target = request.query_params.get("target", "mypai").strip().lower() or "mypai"
        if target in ("mypai", "mypai.target"):
            return JSONResponse(await collect_mypai_units())
        if target in ("local-inference", "local-inference.target"):
            return JSONResponse(await collect_local_inference_units())
        if target == "all":
            mypai_snap, inf_snap = await asyncio.gather(
                collect_mypai_units(),
                collect_local_inference_units(),
            )
            return JSONResponse(
                {
                    **mypai_snap,
                    "mypai": mypai_snap,
                    "local_inference": inf_snap,
                }
            )
        return JSONResponse(
            {
                "ok": False,
                "error": f"Unsupported target '{target}' (use mypai|local-inference|all)",
            },
            status_code=400,
        )

    async def get_proc(request: Request) -> JSONResponse:
        slice_q = request.query_params.get("slice", "mypai").strip().lower() or "mypai"
        if slice_q in ("mypai", "mypai.slice"):
            return JSONResponse(await asyncio.to_thread(collect_mypai_procs))
        if slice_q in ("local-inference", "local-inference.slice"):
            return JSONResponse(await asyncio.to_thread(collect_local_inference_procs))
        if slice_q == "all":
            mypai_procs, inf_procs = await asyncio.gather(
                asyncio.to_thread(collect_mypai_procs),
                asyncio.to_thread(collect_local_inference_procs),
            )
            return JSONResponse(
                {
                    **mypai_procs,
                    "mypai": mypai_procs,
                    "local_inference": inf_procs,
                }
            )
        return JSONResponse(
            {
                "ok": False,
                "error": f"Unsupported slice '{slice_q}' (use mypai|local-inference|all)",
            },
            status_code=400,
        )

    async def get_inference_host(_request: Request) -> JSONResponse:
        return JSONResponse(await asyncio.to_thread(collect_inference_host))

    async def get_devices(_request: Request) -> JSONResponse:
        return JSONResponse(await collect_gsconnect_devices())

    async def _json_object(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
        try:
            body = await request.json()
        except Exception:
            return None, JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return None, JSONResponse(
                {"ok": False, "error": "JSON body must be an object"}, status_code=400
            )
        return body, None

    async def post_notify(request: Request) -> JSONResponse:
        body, err_resp = await _json_object(request)
        if err_resp is not None or body is None:
            return err_resp or JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        title = str(body.get("title") or "MyPAI")
        text = str(body.get("body") or "")
        urgency = str(body.get("urgency") or "normal").lower()
        raw_actions = body.get("actions") or []
        actions: list[tuple[str, str]] = []
        for item in raw_actions:
            if isinstance(item, dict) and item.get("id") and item.get("label"):
                actions.append((str(item["id"]), str(item["label"])))
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                actions.append((str(item[0]), str(item[1])))

        raw_att_ids = body.get("attachment_ids")
        attachment_ids = (
            [str(a) for a in raw_att_ids if str(a).strip()]
            if isinstance(raw_att_ids, list)
            else None
        )
        raw_preview = body.get("preview_attachment_id")
        preview_attachment_id = (
            str(raw_preview).strip()
            if isinstance(raw_preview, str) and raw_preview.strip()
            else None
        )
        raw_replaces = body.get("replaces_id", 0)
        replaces_id = int(raw_replaces) if isinstance(raw_replaces, int) and raw_replaces > 0 else 0
        resident = bool(body.get("resident", False))
        raw_timeout = body.get("expire_timeout")
        expire_timeout = (
            int(raw_timeout)
            if isinstance(raw_timeout, int) and not isinstance(raw_timeout, bool)
            else None
        )

        try:
            nid = await service.send_notification(
                title=title,
                body=text,
                urgency=urgency,
                app_icon=str(body.get("app_icon") or "dialog-information"),
                actions=actions,
                request_id=str(body["request_id"]) if body.get("request_id") else None,
                kind=str(body.get("kind") or "inform"),
                options=[str(o) for o in (body.get("options") or [])],
                dialog=body.get("dialog") if isinstance(body.get("dialog"), dict) else None,
                attachment_ids=attachment_ids,
                preview_attachment_id=preview_attachment_id,
                replaces_id=replaces_id,
                resident=resident,
                expire_timeout=expire_timeout,
            )
            return JSONResponse({"ok": True, "notification_id": nid})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)

    async def post_close_notification(request: Request) -> JSONResponse:
        nid = int(request.path_params["nid"])
        closed = await service.close_notification(nid)
        return JSONResponse({"ok": True, "closed": closed})

    async def post_close_request(request: Request) -> JSONResponse:
        req_id = str(request.path_params["request_id"])
        closed = await service.close_request(req_id)
        return JSONResponse({"ok": True, "closed": closed})

    async def post_system_preflight(request: Request) -> JSONResponse:
        body, err_resp = await _json_object(request)
        if err_resp is not None or body is None:
            return err_resp or JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        action = str(body.get("action") or "").strip().lower()
        target = str(body.get("target") or "").strip() or None
        if action not in ("restart", "upgrade"):
            return JSONResponse(
                {"ok": False, "error": "action must be 'restart' or 'upgrade'"},
                status_code=400,
            )
        try:
            res = await service.system_ops.preflight(action, target)  # type: ignore[arg-type]
            return JSONResponse(res)
        except PermissionError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def post_system_restart(request: Request) -> JSONResponse:
        body, err_resp = await _json_object(request)
        if err_resp is not None or body is None:
            return err_resp or JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        unit = str(body.get("unit") or "").strip()
        approval_id = str(body.get("approval_id") or "").strip()
        try:
            res = await service.system_ops.execute_restart(unit, approval_id=approval_id)
            return JSONResponse(res, status_code=202)
        except PermissionError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def post_system_upgrade(request: Request) -> JSONResponse:
        body, err_resp = await _json_object(request)
        if err_resp is not None or body is None:
            return err_resp or JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        target = str(body.get("target") or "").strip() or None
        approval_id = str(body.get("approval_id") or "").strip()
        expected_digest = str(body.get("expected_digest") or "").strip() or None
        try:
            res = await service.system_ops.execute_upgrade(
                target,
                approval_id=approval_id,
                expected_digest=expected_digest,
            )
            return JSONResponse(res, status_code=202)
        except PermissionError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def post_ui_open(request: Request) -> JSONResponse:
        next_path = "/ui"
        try:
            raw_body = await request.body()
            if raw_body.strip():
                parsed = json.loads(raw_body)
                if isinstance(parsed, dict) and isinstance(parsed.get("next"), str):
                    next_path = parsed["next"]
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        res = await service.open_control_plane_ui(next_path)
        status = 200 if res.get("ok") else 502
        return JSONResponse(res, status_code=status)

    async def post_attention_open(_request: Request) -> JSONResponse:
        res = await service.open_attention_gui()
        status = 200 if res.get("ok") else 502
        return JSONResponse(res, status_code=status)

    async def post_capture(_request: Request) -> JSONResponse:
        rc, res = await service.capture_screen()
        return JSONResponse(res, status_code=rc)

    async def post_device_action(request: Request) -> JSONResponse:
        body, err_resp = await _json_object(request)
        if err_resp is not None or body is None:
            return err_resp or JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        device_id = str(request.path_params["device_id"])
        action = str(body.get("action") or "").strip().lower()
        url = str(body["url"]) if body.get("url") is not None else None
        text = str(body["text"]) if body.get("text") is not None else None
        file_path = str(body["file_path"]) if body.get("file_path") is not None else None
        attachment_id = (
            str(body["attachment_id"]) if body.get("attachment_id") is not None else None
        )
        rc, res = await service.execute_device_action(
            device_id,
            action=action,
            url=url,
            text=text,
            file_path=file_path,
            attachment_id=attachment_id,
        )
        return JSONResponse(res, status_code=rc)

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/v1/presence", get_presence, methods=["GET"]),
        Route("/v1/presence/mobile", get_mobile_presence, methods=["GET"]),
        Route("/v1/mypai", get_mypai, methods=["GET"]),
        Route("/v1/proc", get_proc, methods=["GET"]),
        Route("/v1/inference-host", get_inference_host, methods=["GET"]),
        Route("/v1/devices", get_devices, methods=["GET"]),
        Route("/v1/devices/{device_id}/action", post_device_action, methods=["POST"]),
        Route("/v1/capture", post_capture, methods=["POST"]),
        Route("/v1/notifications", post_notify, methods=["POST"]),
        Route("/v1/notifications/{nid:int}/close", post_close_notification, methods=["POST"]),
        Route("/v1/requests/{request_id}/close", post_close_request, methods=["POST"]),
        Route("/v1/ui/open", post_ui_open, methods=["POST"]),
        Route("/v1/attention/open", post_attention_open, methods=["POST"]),
        Route("/v1/system/preflight", post_system_preflight, methods=["POST"]),
        Route("/v1/system/restart", post_system_restart, methods=["POST"]),
        Route("/v1/system/upgrade", post_system_upgrade, methods=["POST"]),
    ]
    return Starlette(routes=routes, lifespan=lifespan)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MyPAI GNOME Desktop Bridge")
    parser.add_argument("--socket", default=str(default_desktop_bridge_socket()))
    parser.add_argument(
        "--gateway-url", default=os.environ.get("PRINCIPAL_GATEWAY_URL", DEFAULT_GATEWAY_URL)
    )
    parser.add_argument("--afk-seconds", type=int, default=DEFAULT_DESKTOP_IDLE_AFK_SECONDS)
    parser.add_argument(
        "--enable-system-ops",
        action="store_true",
        default=False,
        help="Opt-in: allow allowlisted /v1/system/{preflight,restart,upgrade} host operations (default OFF)",
    )
    parser.add_argument(
        "--upgrade-source",
        default=None,
        help="Fixed host repo directory used for allowlisted /v1/system/upgrade operations",
    )
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    sock_path = Path(args.socket)
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(sock_path.parent, 0o700)
    if sock_path.exists():
        sock_path.unlink()

    token = os.environ.get("PRINCIPAL_GATEWAY_TOKEN", "").strip()
    cb_path, cb_token = write_callback_token(sock_path)
    sys_ops = SystemOpsManager(
        enabled=bool(args.enable_system_ops),
        upgrade_source=Path(args.upgrade_source) if args.upgrade_source else None,
        gateway_url=args.gateway_url,
    )
    service = DesktopBridgeService(
        gateway_url=args.gateway_url,
        gateway_token=token,
        callback_token=cb_token,
        callback_token_path=cb_path,
        afk_threshold_ms=args.afk_seconds * 1000,
        system_ops=sys_ops,
        attachments_dir=default_desktop_attachments_dir(sock_path),
    )
    app = create_bridge_app(service)

    async def _serve() -> None:
        config = uvicorn.Config(
            app,
            uds=str(sock_path),
            log_level=args.log_level.lower(),
            access_log=False,
        )
        server = uvicorn.Server(config)

        async def _chmod_when_ready() -> None:
            for _ in range(50):
                if sock_path.exists():
                    with contextlib.suppress(OSError):
                        os.chmod(sock_path, 0o600)
                    return
                await asyncio.sleep(0.1)

        chmod_task = asyncio.create_task(_chmod_when_ready())
        try:
            await server.serve()
        finally:
            chmod_task.cancel()
            with contextlib.suppress(OSError):
                if sock_path.exists():
                    sock_path.unlink()

    asyncio.run(_serve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
