"""mypai-desktop-bridge: host GNOME event-driven presence sensor, D-Bus notifier, MPRIS+, Preferences & Bauchbinde proxy.

Runs on the host (zero GNOME Keyring / org.freedesktop.secrets access), exposing a
0600 Unix domain socket at ``$XDG_RUNTIME_DIR/mypai/desktop-bridge/desktop-bridge.sock`` mounted into
``mypai-gateway``. Delegates persistent D-Bus presence signals, notifications, and Bauchbinde
banner dispatch to ``DesktopDbusBackend`` (zero polling loops, zero ``gsettings`` subprocesses).
Global hotkeys (7 locked German QWERTZ bindings) and ``phone_call_active`` are owned exclusively
by the GNOME Shell 51 ``mypai@mypai`` extension.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib
import json
import logging
import mimetypes
import os
import re
import shutil
import socket
import stat
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mypai.defaults import (
    ALLOWED_BANNER_LEVELS,
    DEFAULT_ATTACHMENT_UPLOAD_TTL_SECONDS,
    DEFAULT_DESKTOP_IDLE_AFK_SECONDS,
    DEFAULT_GATEWAY_URL,
    DEFAULT_ROUTER_BASE_URL,
    default_desktop_bridge_socket,
    normalize_router_base_url,
    resolve_desktop_bridge_token,
)
from mypai.desktop.console import (
    CONSOLE_DBUS_NAME,
    MAX_FONT_SCALE,
    MIN_FONT_SCALE,
    ConsolePrefs,
    default_console_prefs_path,
    load_console_prefs,
    normalize_color_scheme,
    normalize_font_scale,
    normalize_geometry_mode,
    save_console_prefs,
    send_dbus_command,
)
from mypai.desktop.dbus_backend import DesktopDbusBackend, DesktopPresenceSnapshot
from mypai.desktop.dictation import (
    DBUS_INTERFACE,
    MPRIS_BUS_PREFIX,
    MPRIS_OBJECT_PATH,
    MPRIS_PLAYER_INTERFACE,
    PROPERTIES_INTERFACE,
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
    collect_host_metrics,
    collect_inference_host,
    collect_local_inference_procs,
    collect_local_inference_units,
    collect_mypai_procs,
    collect_mypai_units,
)
from mypai.desktop.mpris_ctl import (
    MPRIS_MATCH_RULES,
    VALID_MEDIA_ACTIONS,
    MprisController,
    MusicPlaybackStatus,
    empty_media_status,
    normalize_music_status,
    pick_best_media_player,
    validate_default_audio_player,
)
from mypai.desktop.system_ops import SystemOpsManager
from mypai.desktop.voice_note import DesktopVoiceNoteController, VoiceNoteCaptureResult

log = logging.getLogger("mypai.desktop.bridge")

RoutingMode = Literal["auto", "desktop", "mobile", "dnd"]


@dataclass
class IndicatorState:
    """Strictly non-PII top-bar indicator counters and flags for ``mypai@mypai``."""

    attention_count: int = 0
    urgent_count: int = 0
    ap_count: int = 0
    ak_count: int = 0
    in_count: int = 0
    tok_per_sec: float = 0.0
    active_agents: int = 0
    routing_mode: RoutingMode = "auto"
    preferred_channel: str = "desktop"
    desktop_dnd: bool = False
    working: bool = False
    recording: bool = False
    voice_note_recording: bool = False


VALID_NOTIFICATION_KINDS: frozenset[str] = frozenset({"inform", "ask", "approval"})
VALID_BANNER_LEVELS: frozenset[str] = frozenset(ALLOWED_BANNER_LEVELS)
_MIC_MODE_LOOKUP: dict[str, MicRecordingMode] = {
    "idle": "idle",
    "dictation": "dictation",
    "voice_note": "voice_note",
    "live_voice": "live_voice",
    "passive_coach": "passive_coach",
}
VALID_MIC_RECORDING_MODES: frozenset[str] = frozenset(_MIC_MODE_LOOKUP.keys())
MicRecordingMode = Literal["idle", "dictation", "voice_note", "live_voice", "passive_coach"]

MYPAI_EXTENSION_SCHEMA_ID = "org.gnome.shell.extensions.mypai"
_VALID_POSITIONS: frozenset[str] = frozenset({"left", "center", "right"})
_VALID_CONSOLE_MODES: frozenset[str] = frozenset({"half", "full"})
_VALID_THEMES: frozenset[str] = frozenset({"system", "light", "dark"})

# Canonical GSettings key specifications: snake_name -> (gsettings_key, kind, default)
_HOST_GSETTINGS_SPECS: dict[str, tuple[str, str, Any]] = {
    "half_console_position": ("half-console-position", "position", "right"),
    "default_console_mode": ("default-console-mode", "console_mode", "half"),
    "show_myinfo": ("show-myinfo", "bool", True),
    "show_net_disk": ("show-net-disk", "bool", True),
    "hide_activities_button": ("hide-activities-button", "bool", True),
    "myinfo_position": ("myinfo-position", "position", "left"),
    "mypai_position": ("mypai-position", "position", "right"),
    "myinfo_refresh_seconds": ("myinfo-refresh-seconds", "int_1_30", 2),
    "bauchbinde_enabled": ("bauchbinde-enabled", "bool", True),
    "bauchbinde_source": ("bauchbinde-source-file", "str_path", ""),
    "bauchbinde_interval_seconds": ("bauchbinde-interval-sec", "int_5_3600", 30),
    "bauchbinde_duration_ms": ("bauchbinde-duration-ms", "int_1000_60000", 6000),
}
_PREF_KEY_ALIASES: dict[str, str] = {
    "half-console-position": "half_console_position",
    "default-console-mode": "default_console_mode",
    "console_mode": "default_console_mode",
    "show-myinfo": "show_myinfo",
    "show-net-disk": "show_net_disk",
    "hide-activities-button": "hide_activities_button",
    "myinfo-position": "myinfo_position",
    "mypai-position": "mypai_position",
    "myinfo-refresh-seconds": "myinfo_refresh_seconds",
    "bauchbinde-enabled": "bauchbinde_enabled",
    "bauchbinde-source-file": "bauchbinde_source",
    "bauchbinde_source_file": "bauchbinde_source",
    "bauchbinde-interval-sec": "bauchbinde_interval_seconds",
    "bauchbinde_interval_sec": "bauchbinde_interval_seconds",
    "bauchbinde-duration-ms": "bauchbinde_duration_ms",
}
_CONSOLE_PREF_KEYS: frozenset[str] = frozenset(
    {"default_console_mode", "theme", "font_scale", "focus_halo", "default_audio_player"}
)
_ALL_HOST_PREF_KEYS: frozenset[str] = frozenset(_HOST_GSETTINGS_SPECS.keys()) | _CONSOLE_PREF_KEYS

ALLOWED_DESKTOP_SOUNDS: dict[str, tuple[str, ...]] = {
    "bell": ("bell.oga", "bell.ogg", "bell.wav"),
    "chime": ("complete.oga", "bell.oga", "message.oga"),
    "complete": ("complete.oga", "complete.ogg", "bell.oga"),
    "done": ("complete.oga", "bell.oga"),
    "success": ("complete.oga", "bell.oga"),
    "message": ("message.oga", "message-new-instant.oga", "bell.oga"),
    "notification": ("message.oga", "message-new-instant.oga", "bell.oga"),
    "attention": ("message-new-instant.oga", "message.oga", "bell.oga"),
    "info": ("dialog-information.oga", "message.oga", "bell.oga"),
    "warning": ("dialog-warning.oga", "bell.oga"),
    "alert": ("dialog-warning.oga", "alarm-clock-elapsed.oga", "bell.oga"),
    "urgent": ("alarm-clock-elapsed.oga", "dialog-warning.oga", "bell.oga"),
    "alarm": ("alarm-clock-elapsed.oga", "bell.oga"),
    "error": ("dialog-error.oga", "dialog-warning.oga", "bell.oga"),
    "click": ("audio-volume-change.oga", "bell.oga"),
}
ALLOWED_SOUND_EXTENSIONS: frozenset[str] = frozenset(
    {".wav", ".oga", ".ogg", ".flac", ".mp3", ".opus", ".m4a"}
)
DEFAULT_MAX_DESKTOP_ATTACHMENT_BYTES = 50 * 1024 * 1024
_SAFE_ATTACHMENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,80}$")
_SAFE_ATTACHMENT_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_CD_FILENAME_STAR_RE = re.compile(r"filename\*\s*=\s*(?:[A-Za-z0-9_-]+''|utf-8'')([^;]+)", re.I)
_CD_FILENAME_RE = re.compile(r'filename\s*=\s*(?:"([^"]+)"|([^;\s]+))', re.I)

BRIDGE_DBUS_NAME = "org.mypai.DesktopBridge"
BRIDGE_DBUS_PATH = "/org/mypai/DesktopBridge"
BRIDGE_DBUS_INTERFACE = "org.mypai.DesktopBridge"

ALLOWED_DBUS_INDICATOR_KEYS: frozenset[str] = frozenset(
    {
        "state",
        "color",
        "led_color",
        "pulse",
        "ap_count",
        "ak_count",
        "in_count",
        "attention_count",
        "urgent_count",
        "tok_per_sec",
        "active_agents",
        "mic_active",
        "mic_mode",
        "music_status",
        "dnd",
        "routing_mode",
        "preferred_channel",
        "working",
        "phone_call_active",
        "call_state",
    }
)

__all__ = [
    "ALLOWED_DBUS_INDICATOR_KEYS",
    "ALLOWED_DESKTOP_SOUNDS",
    "ALLOWED_SOUND_EXTENSIONS",
    "BRIDGE_DBUS_INTERFACE",
    "BRIDGE_DBUS_NAME",
    "BRIDGE_DBUS_PATH",
    "DesktopBridgeDbusExporter",
    "DesktopBridgeService",
    "DesktopDbusBackend",
    "DesktopPresenceSnapshot",
    "HostGSettingsBackend",
    "IndicatorState",
    "MYPAI_EXTENSION_SCHEMA_ID",
    "MprisController",
    "MusicPlaybackStatus",
    "RoutingMode",
    "TrackedNotification",
    "VALID_BANNER_LEVELS",
    "VALID_MEDIA_ACTIONS",
    "VALID_MIC_RECORDING_MODES",
    "VALID_NOTIFICATION_KINDS",
    "bind_unix_socket",
    "compute_top_bar_led_state",
    "create_bridge_app",
    "default_allowed_sound_roots",
    "main",
    "resolve_desktop_bridge_token",
    "sanitize_desktop_attachment_name",
]


def bind_unix_socket(socket_path: Path, *, mode: int = 0o600, backlog: int = 128) -> socket.socket:
    """Pre-bind and chmod a Unix stream socket BEFORE starting uvicorn (zero chmod poll race)."""
    socket_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(socket_path.parent, 0o700)

    if socket_path.exists() or socket_path.is_symlink():
        st = os.lstat(socket_path)
        if not stat.S_ISSOCK(st.st_mode):
            raise RuntimeError(f"Refusing to remove non-socket path: {socket_path}")
        socket_path.unlink()

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(str(socket_path))
        os.chmod(socket_path, mode)
        sock.listen(backlog)
        sock.setblocking(False)
    except BaseException:
        sock.close()
        raise
    return sock


def _open_mypai_gsettings() -> Any | None:
    """Open ``Gio.Settings`` for ``org.gnome.shell.extensions.mypai`` (user or system schema)."""
    try:
        gi: Any = importlib.import_module("gi")
        gi.require_version("Gio", "2.0")
        Gio: Any = importlib.import_module("gi.repository.Gio")
    except Exception:
        return None

    default_source = Gio.SettingsSchemaSource.get_default()
    if default_source is not None:
        schema = default_source.lookup(MYPAI_EXTENSION_SCHEMA_ID, True)
        if schema is not None:
            return Gio.Settings.new_full(schema, None, None)

    xdg_data = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    candidate_dirs = [
        xdg_data / "gnome-shell" / "extensions" / "mypai@mypai" / "schemas",
        Path("/usr/share/gnome-shell/extensions/mypai@mypai/schemas"),
        Path("/usr/share/mypai/gnome-extension/schemas"),
    ]
    for schema_dir in candidate_dirs:
        if not (schema_dir / "gschemas.compiled").is_file():
            continue
        try:
            src = Gio.SettingsSchemaSource.new_from_directory(
                str(schema_dir), default_source, False
            )
            schema = src.lookup(MYPAI_EXTENSION_SCHEMA_ID, False)
            if schema is not None:
                return Gio.Settings.new_full(schema, None, None)
        except Exception:
            continue
    return None


class HostGSettingsBackend:
    """In-process ``Gio.Settings`` reader/writer for ``org.gnome.shell.extensions.mypai``."""

    def __init__(self, *, settings_factory: Callable[[], Any | None] | None = None) -> None:
        self._factory = settings_factory or _open_mypai_gsettings

    def _get_settings(self) -> Any | None:
        try:
            return self._factory()
        except Exception:
            log.debug(
                "Could not open Gio.Settings for %s", MYPAI_EXTENSION_SCHEMA_ID, exc_info=True
            )
            return None

    def read_all(self) -> tuple[bool, dict[str, Any]]:
        settings = self._get_settings()
        if settings is None:
            return False, {snake: spec[2] for snake, spec in _HOST_GSETTINGS_SPECS.items()}
        out: dict[str, Any] = {}
        for snake, (gkey, kind, default) in _HOST_GSETTINGS_SPECS.items():
            try:
                if kind == "bool":
                    out[snake] = bool(settings.get_boolean(gkey))
                elif kind.startswith("int_"):
                    out[snake] = int(settings.get_int(gkey))
                else:
                    out[snake] = str(settings.get_string(gkey))
            except Exception:
                out[snake] = default
        return True, out

    def write(self, updates: Mapping[str, Any]) -> bool:
        settings = self._get_settings()
        if settings is None:
            return False
        for snake, value in updates.items():
            spec = _HOST_GSETTINGS_SPECS.get(snake)
            if spec is None:
                continue
            gkey, kind, _default = spec
            if kind == "bool":
                settings.set_boolean(gkey, bool(value))
            elif kind.startswith("int_"):
                settings.set_int(gkey, int(value))
            else:
                settings.set_string(gkey, str(value))
        if hasattr(settings, "sync"):
            with contextlib.suppress(Exception):
                settings.sync()
        return True


def _validate_host_pref_value(snake_key: str, raw_value: Any) -> Any:
    """Validate and normalize a single preference value for ``PATCH /v1/preferences``."""
    if snake_key in _HOST_GSETTINGS_SPECS:
        _gkey, kind, _default = _HOST_GSETTINGS_SPECS[snake_key]
        if kind == "bool":
            if not isinstance(raw_value, bool):
                raise ValueError(f"Preference '{snake_key}' must be a boolean")
            return raw_value
        if kind == "position":
            val = str(raw_value or "").strip().lower()
            if val not in _VALID_POSITIONS:
                raise ValueError(f"Preference '{snake_key}' must be one of: left, center, right")
            return val
        if kind == "console_mode":
            val = str(raw_value or "").strip().lower()
            if val not in _VALID_CONSOLE_MODES:
                raise ValueError(f"Preference '{snake_key}' must be 'half' or 'full'")
            return val
        if kind == "int_1_30":
            if isinstance(raw_value, bool) or not isinstance(raw_value, int):
                raise ValueError(f"Preference '{snake_key}' must be an integer between 1 and 30")
            if not (1 <= raw_value <= 30):
                raise ValueError(f"Preference '{snake_key}' must be between 1 and 30")
            return raw_value
        if kind == "int_5_3600":
            if isinstance(raw_value, bool) or not isinstance(raw_value, int):
                raise ValueError(f"Preference '{snake_key}' must be an integer between 5 and 3600")
            if not (5 <= raw_value <= 3600):
                raise ValueError(f"Preference '{snake_key}' must be between 5 and 3600")
            return raw_value
        if kind == "int_1000_60000":
            if isinstance(raw_value, bool) or not isinstance(raw_value, int):
                raise ValueError(
                    f"Preference '{snake_key}' must be an integer between 1000 and 60000"
                )
            if not (1000 <= raw_value <= 60000):
                raise ValueError(f"Preference '{snake_key}' must be between 1000 and 60000")
            return raw_value
        if kind == "str_path":
            if not isinstance(raw_value, str):
                raise ValueError(f"Preference '{snake_key}' must be a string")
            cleaned = raw_value.strip()
            if not cleaned:
                return ""
            if "\x00" in cleaned or "\n" in cleaned or "\r" in cleaned or len(cleaned) > 256:
                raise ValueError(f"Invalid path string for '{snake_key}'")
            raw_path = Path(cleaned)
            if ".." in raw_path.parts:
                raise ValueError(f"Preference '{snake_key}' must not contain '..' path segments")
            expanded = raw_path.expanduser()
            if not expanded.is_absolute():
                raise ValueError(
                    f"Preference '{snake_key}' must be an absolute or ~/ path under $HOME"
                )
            home = Path.home().resolve()
            resolved = Path(os.path.realpath(str(expanded)))
            if resolved == home or not resolved.is_relative_to(home):
                raise ValueError(f"Preference '{snake_key}' must resolve inside $HOME")
            if expanded.is_symlink() and not resolved.exists():
                raise ValueError(f"Preference '{snake_key}' cannot point to a dangling symlink")
            if resolved.exists():
                st = resolved.stat()
                if not stat.S_ISREG(st.st_mode):
                    raise ValueError(f"Preference '{snake_key}' must be a regular file")
            return cleaned

    if snake_key == "theme":
        val = str(raw_value or "").strip().lower()
        if val not in _VALID_THEMES:
            raise ValueError("Preference 'theme' must be one of: system, light, dark")
        return val
    if snake_key == "font_scale":
        if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
            raise ValueError(
                f"Preference 'font_scale' must be a number between {MIN_FONT_SCALE} and {MAX_FONT_SCALE}"
            )
        if not (MIN_FONT_SCALE <= float(raw_value) <= MAX_FONT_SCALE):
            raise ValueError(
                f"Preference 'font_scale' must be between {MIN_FONT_SCALE} and {MAX_FONT_SCALE}"
            )
        return normalize_font_scale(raw_value)
    if snake_key == "focus_halo":
        if not isinstance(raw_value, bool):
            raise ValueError("Preference 'focus_halo' must be a boolean")
        return raw_value
    if snake_key == "default_audio_player":
        if not isinstance(raw_value, str):
            raise ValueError("Preference 'default_audio_player' must be a string")
        return validate_default_audio_player(raw_value)

    raise ValueError(f"Unknown host preference key: {snake_key!r}")


def _empty_media_status() -> dict[str, Any]:
    return empty_media_status()


def default_allowed_sound_roots(*, extra_roots: Sequence[Path] = ()) -> list[Path]:
    """Return allowlisted read-only host roots for ``play_sound(file_path=...)``."""
    xdg_data = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    xdg_run = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    roots = [
        (xdg_data / "mypai" / "sounds").expanduser().resolve(),
        (xdg_data / "sounds").expanduser().resolve(),
        Path("/usr/share/sounds").resolve(),
        (xdg_run / "mypai").expanduser().resolve(),
    ]
    for extra in extra_roots:
        res = extra.expanduser().resolve()
        if res not in roots:
            roots.append(res)
    return roots


def compute_top_bar_led_state(
    *,
    attention_count: int = 0,
    urgent_count: int = 0,
    ap_count: int = 0,
    ak_count: int = 0,
    in_count: int = 0,
    tok_per_sec: float = 0.0,
    active_agents: int = 0,
    routing_mode: RoutingMode = "auto",
    preferred_channel: str = "desktop",
    desktop_dnd: bool = False,
    working: bool = False,
    mic_recording: Mapping[str, Any] | None = None,
    desktop_music: Mapping[str, Any] | None = None,
    phone_call_active: bool = False,
    call_state: str = "idle",
) -> dict[str, Any]:
    """Build strictly non-PII LED & badge state payload for the GNOME Shell 51 ``mypai@mypai`` extension.

    Priority:
    Indigo (Voice/Mic) > Rose (Urgent) > Amber (Pending Action / DND) > Emerald (Working) > Slate (Idle).

    Zero PII invariant: never includes message text, titles, sender names, caller info, track names, or tokens.
    """
    mic_active = bool((mic_recording or {}).get("active", False))
    raw_mic_mode = str((mic_recording or {}).get("mode") or "idle").strip().lower()
    mic_mode = raw_mic_mode if raw_mic_mode in VALID_MIC_RECORDING_MODES else "idle"
    if not mic_active:
        mic_mode = "idle"
    music_status = normalize_music_status(str((desktop_music or {}).get("status") or "stopped"))
    dnd = bool(desktop_dnd or routing_mode == "dnd")
    ap = max(0, int(ap_count))
    ak = max(0, int(ak_count))
    inf = max(0, int(in_count))
    att = max(0, int(attention_count), ap + ak)
    urg = max(0, int(urgent_count))
    eff_tok = max(0.0, round(float(tok_per_sec or 0.0), 1))
    eff_agents = max(0, int(active_agents))
    is_working = bool(working or eff_agents > 0 or eff_tok > 0.0)
    norm_call = str(call_state or "idle").strip().lower()
    eff_call_state = norm_call if norm_call in ("idle", "ringing", "talking") else "idle"
    eff_call_active = bool(phone_call_active or eff_call_state in ("ringing", "talking"))
    if not eff_call_active:
        eff_call_state = "idle"
    elif eff_call_state == "idle":
        eff_call_state = "ringing"
    eff_channel = (
        "mobile"
        if str(preferred_channel).strip().lower() in ("messenger", "mobile", "signal")
        else "desktop"
    )

    if mic_active:
        state = "recording"
        color = "indigo"
        pulse = True
    elif urg > 0:
        state = "urgent"
        color = "rose"
        pulse = True
    elif dnd:
        state = "dnd"
        color = "amber"
        pulse = False
    elif att > 0:
        state = "attention"
        color = "amber"
        pulse = False
    elif is_working:
        state = "working"
        color = "emerald"
        pulse = True
    else:
        state = "idle"
        color = "slate"
        pulse = False

    return {
        "state": state,
        "color": color,
        "led_color": color,
        "pulse": pulse,
        "ap_count": ap,
        "ak_count": ak,
        "in_count": inf,
        "attention_count": att,
        "urgent_count": urg,
        "tok_per_sec": eff_tok,
        "active_agents": eff_agents,
        "mic_active": mic_active,
        "mic_mode": mic_mode,
        "music_status": music_status,
        "dnd": dnd,
        "routing_mode": routing_mode,
        "preferred_channel": eff_channel,
        "working": is_working,
        "phone_call_active": eff_call_active,
        "call_state": eff_call_state,
    }


def _dbus_bridge_sig(ret: str | None = None, **params: str) -> Callable[[Any], Any]:
    """Attach D-Bus signature annotations cleanly for ``dbus-fast``."""

    def _wrap(fn: Any) -> Any:
        ann = dict(params)
        if ret is not None:
            ann["return"] = ret
        fn.__annotations__ = ann
        return fn

    return _wrap


def _indicator_state_to_dbus_variants(state: Mapping[str, Any]) -> dict[str, Any]:
    """Serialize strictly allowlisted non-PII indicator state keys to D-Bus Variants."""
    from dbus_fast import Variant

    out: dict[str, Any] = {}
    for key in sorted(ALLOWED_DBUS_INDICATOR_KEYS):
        if key not in state:
            continue
        val = state[key]
        if isinstance(val, bool):
            out[key] = Variant("b", val)
        elif isinstance(val, float):
            out[key] = Variant("d", max(0.0, float(val)))
        elif isinstance(val, int):
            out[key] = Variant("u", max(0, val))
        else:
            out[key] = Variant("s", str(val))
    return out


class DesktopBridgeDbusExporter:
    """Exports strictly non-PII LED/badge state & menu actions on ``org.mypai.DesktopBridge``."""

    def __init__(self, service: DesktopBridgeService, *, timeout: float = 2.0) -> None:
        self._service = service
        self._timeout = max(0.2, float(timeout))
        self._bus: Any = None
        self._iface: Any = None
        self._exported: bool = False
        self._name_requested: bool = False
        self._last_state: dict[str, Any] | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    @property
    def exported(self) -> bool:
        return self._exported

    @property
    def interface(self) -> Any:
        return self._iface

    def _spawn(self, coro: Awaitable[Any]) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _run() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("org.mypai.DesktopBridge D-Bus action failed", exc_info=True)

        task = loop.create_task(_run())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _build_interface(self) -> Any:
        from dbus_fast.service import (
            PropertyAccess,
            ServiceInterface,
            dbus_property,
            method,
            signal,
        )

        svc = self._service
        exporter = self

        class _BridgeDbusInterface(ServiceInterface):
            def __init__(self) -> None:
                super().__init__(BRIDGE_DBUS_INTERFACE)

            @dbus_property(access=PropertyAccess.READ)
            @_dbus_bridge_sig("s")
            def LedColor(self) -> str:
                return str(svc.top_bar_led_state()["led_color"])

            @dbus_property(access=PropertyAccess.READ)
            @_dbus_bridge_sig("s")
            def LedState(self) -> str:
                return str(svc.top_bar_led_state()["state"])

            @dbus_property(access=PropertyAccess.READ)
            @_dbus_bridge_sig("b")
            def LedPulse(self) -> bool:
                return bool(svc.top_bar_led_state()["pulse"])

            @dbus_property(access=PropertyAccess.READ)
            @_dbus_bridge_sig("u")
            def ApCount(self) -> int:
                return int(svc.top_bar_led_state()["ap_count"])

            @dbus_property(access=PropertyAccess.READ)
            @_dbus_bridge_sig("u")
            def AkCount(self) -> int:
                return int(svc.top_bar_led_state()["ak_count"])

            @dbus_property(access=PropertyAccess.READ)
            @_dbus_bridge_sig("u")
            def InCount(self) -> int:
                return int(svc.top_bar_led_state()["in_count"])

            @dbus_property(access=PropertyAccess.READ)
            @_dbus_bridge_sig("u")
            def AttentionCount(self) -> int:
                return int(svc.top_bar_led_state()["attention_count"])

            @dbus_property(access=PropertyAccess.READ)
            @_dbus_bridge_sig("u")
            def UrgentCount(self) -> int:
                return int(svc.top_bar_led_state()["urgent_count"])

            @dbus_property(access=PropertyAccess.READ)
            @_dbus_bridge_sig("s")
            def RoutingMode(self) -> str:
                return str(svc.top_bar_led_state()["routing_mode"])

            @dbus_property(access=PropertyAccess.READ)
            @_dbus_bridge_sig("s")
            def PreferredChannel(self) -> str:
                return str(svc.top_bar_led_state()["preferred_channel"])

            @dbus_property(access=PropertyAccess.READ)
            @_dbus_bridge_sig("s")
            def MicMode(self) -> str:
                return str(svc.top_bar_led_state()["mic_mode"])

            @dbus_property(access=PropertyAccess.READ)
            @_dbus_bridge_sig("b")
            def Working(self) -> bool:
                return bool(svc.top_bar_led_state()["working"])

            @dbus_property(access=PropertyAccess.READ)
            @_dbus_bridge_sig("d")
            def TokPerSec(self) -> float:
                return float(svc.top_bar_led_state()["tok_per_sec"])

            @dbus_property(access=PropertyAccess.READ)
            @_dbus_bridge_sig("u")
            def ActiveAgents(self) -> int:
                return int(svc.top_bar_led_state()["active_agents"])

            @dbus_property(access=PropertyAccess.READ)
            @_dbus_bridge_sig("b")
            def PhoneCallActive(self) -> bool:
                return bool(svc.top_bar_led_state()["phone_call_active"])

            @dbus_property(access=PropertyAccess.READ)
            @_dbus_bridge_sig("s")
            def CallState(self) -> str:
                return str(svc.top_bar_led_state()["call_state"])

            @method()
            @_dbus_bridge_sig("a{sv}")
            def GetIndicatorState(self) -> dict[str, Any]:
                return _indicator_state_to_dbus_variants(svc.top_bar_led_state())

            @method()
            @_dbus_bridge_sig("b")
            def ToggleConsole(self) -> bool:
                exporter._spawn(svc.toggle_console())
                return True

            @method()
            @_dbus_bridge_sig("b", focus_target="s")
            def FocusConsole(self, focus_target: str) -> bool:
                exporter._spawn(svc.show_console(str(focus_target or "")))
                return True

            @method()
            @_dbus_bridge_sig("b")
            def ToggleHalfFull(self) -> bool:
                exporter._spawn(svc.toggle_console_half_full())
                return True

            @method()
            @_dbus_bridge_sig("b", mode="s")
            def SetGeometryMode(self, mode: str) -> bool:
                clean = str(mode or "").strip().lower()
                if clean not in ("half", "full"):
                    return False
                exporter._spawn(svc.set_console_geometry_mode(clean))
                return True

            @method()
            @_dbus_bridge_sig("b", mode="s")
            def SetRoutingMode(self, mode: str) -> bool:
                clean = str(mode or "").strip().lower()
                if clean not in ("auto", "desktop", "mobile", "dnd"):
                    return False
                exporter._spawn(svc.set_routing_mode(clean))  # type: ignore[arg-type]
                return True

            @method()
            @_dbus_bridge_sig("b")
            def ToggleDictation(self) -> bool:
                exporter._spawn(svc.toggle_dictation())
                return True

            @method()
            @_dbus_bridge_sig("b")
            def ToggleVoiceNote(self) -> bool:
                exporter._spawn(svc.toggle_voice_note())
                return True

            @method()
            @_dbus_bridge_sig("b")
            def ShowVoiceLive(self) -> bool:
                exporter._spawn(svc.show_voice_live())
                return True

            @method()
            @_dbus_bridge_sig("b")
            def CaptureScreen(self) -> bool:
                exporter._spawn(svc.capture_screen())
                return True

            @method()
            @_dbus_bridge_sig("b")
            def CaptureUiWish(self) -> bool:
                exporter._spawn(svc.capture_ui_wish())
                return True

            @method()
            @_dbus_bridge_sig("b", route="s")
            def OpenFullBrowser(self, route: str) -> bool:
                target = str(route or "/ui#/chat").strip() or "/ui#/chat"
                exporter._spawn(svc.open_control_plane_ui(target))
                return True

            @method()
            @_dbus_bridge_sig("b", active="b", call_state="s")
            def ReportPhoneCallState(self, active: bool, call_state: str) -> bool:
                exporter._spawn(
                    svc.report_shell_phone_call(bool(active), str(call_state or "idle"))
                )
                return True

            @method()
            @_dbus_bridge_sig("b")
            def RefreshState(self) -> bool:
                exporter._spawn(svc.refresh_indicator_from_gateway())
                return True

            @method()
            @_dbus_bridge_sig("b", text="s", title="s", level="s", duration_ms="u", source="s")
            def ShowBanner(
                self,
                text: str,
                title: str,
                level: str,
                duration_ms: int,
                source: str,
            ) -> bool:
                clean_text = str(text or "").strip()
                if not clean_text:
                    return False
                exporter._spawn(
                    svc.show_banner(
                        clean_text,
                        title=str(title or ""),
                        level=str(level or "info"),
                        duration_ms=int(duration_ms or 4500),
                        source=str(source or "dbus"),
                    )
                )
                return True

            @signal()
            @_dbus_bridge_sig("a{sv}", state="a{sv}")
            def IndicatorStateChanged(self, state: dict[str, Any]) -> dict[str, Any]:
                return state

            @signal()
            @_dbus_bridge_sig(
                "(sssus)", text="s", title="s", level="s", duration_ms="u", source="s"
            )
            def BannerTriggered(
                self,
                text: str,
                title: str,
                level: str,
                duration_ms: int,
                source: str,
            ) -> list[Any]:
                return [
                    str(text),
                    str(title),
                    str(level),
                    max(1000, min(60000, int(duration_ms))),
                    str(source),
                ]

        return _BridgeDbusInterface()

    async def start(self, *, bus: Any | None = None) -> bool:
        if bus is None or not hasattr(bus, "export"):
            return False
        self._bus = bus
        try:
            self._iface = self._build_interface()
            bus.export(BRIDGE_DBUS_PATH, self._iface)
            self._exported = True
            if hasattr(bus, "request_name"):
                await asyncio.wait_for(bus.request_name(BRIDGE_DBUS_NAME), timeout=self._timeout)
                self._name_requested = True
            self._last_state = dict(self._service.top_bar_led_state())
            return True
        except Exception as exc:
            log.warning("Failed to export %s on session D-Bus: %s", BRIDGE_DBUS_NAME, exc)
            return False

    def emit_if_changed(self, *, force: bool = False) -> bool:
        if not self._exported or self._iface is None:
            return False
        current = dict(self._service.top_bar_led_state())
        if not force and self._last_state == current:
            return False
        self._last_state = current
        with contextlib.suppress(Exception):
            self._iface.IndicatorStateChanged(_indicator_state_to_dbus_variants(current))
            return True
        return False

    def emit_banner(
        self,
        *,
        text: str,
        title: str = "",
        level: str = "info",
        duration_ms: int = 4500,
        source: str = "gateway",
    ) -> bool:
        if not self._exported or self._iface is None:
            return False
        with contextlib.suppress(Exception):
            self._iface.BannerTriggered(
                str(text),
                str(title),
                str(level),
                max(1000, min(60000, int(duration_ms))),
                str(source),
            )
            return True
        return False

    async def stop(self) -> None:
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        if self._bg_tasks:
            with contextlib.suppress(Exception):
                await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        self._bg_tasks.clear()

        if self._bus is not None:
            if self._exported and self._iface is not None and hasattr(self._bus, "unexport"):
                with contextlib.suppress(Exception):
                    self._bus.unexport(BRIDGE_DBUS_PATH, self._iface)
            if self._name_requested and hasattr(self._bus, "release_name"):
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self._bus.release_name(BRIDGE_DBUS_NAME), timeout=1.0)

        self._exported = False
        self._name_requested = False
        self._iface = None
        self._bus = None
        self._last_state = None


async def _default_bridge_command(cmd: list[str], timeout: float = 5.0) -> tuple[int, str, str]:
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
        return 124, "", f"Command timed out after {timeout}s"
    return (
        int(proc.returncode or 0),
        out_b.decode("utf-8", errors="replace"),
        err_b.decode("utf-8", errors="replace"),
    )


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


class DesktopBridgeService:
    """Core bridge state machine: event-driven presence, notifications, attachments, MPRIS+, preferences & banners."""

    _pick_best_media_player = staticmethod(pick_best_media_player)

    def __init__(
        self,
        *,
        gateway_url: str = DEFAULT_GATEWAY_URL,
        gateway_token: str = "",
        desktop_bridge_token: str = "",
        afk_threshold_ms: int = DEFAULT_DESKTOP_IDLE_AFK_SECONDS * 1000,
        dbus_backend: DesktopDbusBackend | None = None,
        gsconnect_monitor: GSConnectMonitor | None = None,
        attention_launcher: Callable[[], Any] | None = None,
        console_caller: Callable[[str, str], Awaitable[dict[str, Any]]] | None = None,
        capture_runner: Callable[[], Awaitable[tuple[int, dict[str, Any]]]] | None = None,
        wish_capture_runner: Callable[[], Awaitable[tuple[int, dict[str, Any]]]] | None = None,
        wish_dialog_launcher: Callable[[Path | None, str], Any] | None = None,
        biofeedback_launcher: Callable[[], Any] | None = None,
        device_action_runner: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        media_command_runner: Callable[[list[str], float], Awaitable[tuple[int, str, str]]]
        | None = None,
        player_launcher: Callable[[list[str]], Awaitable[bool] | bool] | None = None,
        sound_command_runner: Callable[[list[str], float], Awaitable[tuple[int, str, str]]]
        | None = None,
        which: Callable[[str], str | None] = shutil.which,
        allowed_sound_roots: Sequence[Path] | None = None,
        presence_refresh_interval_seconds: float = 15.0,
        http_client: httpx.AsyncClient | None = None,
        system_ops: SystemOpsManager | None = None,
        attachments_dir: Path | None = None,
        max_attachment_bytes: int = DEFAULT_MAX_DESKTOP_ATTACHMENT_BYTES,
        attachment_ttl_seconds: float = float(DEFAULT_ATTACHMENT_UPLOAD_TTL_SECONDS),
        router_base_url: str | None = None,
        dictation: DictationController | None = None,
        voice_note: DesktopVoiceNoteController | None = None,
        mpris_controller: MprisController | None = None,
        gsettings_backend: HostGSettingsBackend | None = None,
        console_prefs_path: Path | None = None,
        default_audio_player: str = "",
        enable_dbus_indicator: bool = True,
    ) -> None:
        self._gateway_url = gateway_url.rstrip("/")
        self._router_base_url = normalize_router_base_url(
            router_base_url or DEFAULT_ROUTER_BASE_URL
        )
        self._desktop_bridge_token = desktop_bridge_token.strip()
        self._gateway_token = gateway_token.strip()
        self._media_cmd_runner = media_command_runner or _default_bridge_command
        self._sound_cmd_runner = sound_command_runner or _default_bridge_command
        self._which = which
        self._allowed_sound_roots = (
            [p.expanduser().resolve() for p in allowed_sound_roots]
            if allowed_sound_roots is not None
            else None
        )
        self._presence_refresh_interval_seconds = max(0.0, float(presence_refresh_interval_seconds))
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
        self._enable_dbus_indicator = bool(enable_dbus_indicator)
        self._indicator_state = IndicatorState()
        self._dbus_exporter = DesktopBridgeDbusExporter(self)
        self._gsettings = gsettings_backend or HostGSettingsBackend()
        self._console_prefs_path = (
            console_prefs_path if console_prefs_path is not None else default_console_prefs_path()
        )
        saved_console_prefs = load_console_prefs(self._console_prefs_path)
        eff_default_player = (
            default_audio_player.strip()
            if default_audio_player.strip()
            else saved_console_prefs.default_audio_player
        )
        self._mpris = mpris_controller or MprisController(
            command_runner=self._media_cmd_runner,
            player_launcher=player_launcher,
            which=self._which,
            default_audio_player=eff_default_player,
        )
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
                on_open_dropdown=self.show_console,
                on_state_changed=self._on_voice_note_recording_changed,
                on_notify=self._send_local_dictation_notice,
            )
        self._attention_launcher = attention_launcher
        self._console_caller = console_caller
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
        self._desktop_music: dict[str, Any] = _empty_media_status()
        self._mic_mode_override: MicRecordingMode = "idle"
        self._last_pushed: dict[str, Any] | None = None
        self._last_pushed_mobile: dict[str, Any] | None = None
        self._notifications: dict[int, TrackedNotification] = {}
        self._req_to_nid: dict[str, int] = {}
        self._startup_sync_task: asyncio.Task[None] | None = None
        self._presence_refresh_task: asyncio.Task[None] | None = None
        self._mpris_refresh_task: asyncio.Task[None] | None = None
        self._mpris_matches: list[str] = []
        self._mpris_handler_attached: bool = False
        self._mpris_signals_subscribed: bool = False
        self._bg_presence_tasks: set[asyncio.Task[Any]] = set()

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
    def dbus_exporter(self) -> DesktopBridgeDbusExporter:
        return self._dbus_exporter

    @property
    def indicator_state(self) -> IndicatorState:
        return self._indicator_state

    @property
    def mpris(self) -> MprisController:
        return self._mpris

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

    @property
    def active_auth_token(self) -> str:
        """Return effective Gateway Bearer token (role-bound ``token:desktop-bridge``)."""
        return self._desktop_bridge_token or self._gateway_token

    @property
    def desktop_music(self) -> dict[str, Any]:
        return dict(self._desktop_music)

    def mic_recording_state(self) -> dict[str, Any]:
        """Return structured microphone recording state matching Phase 21 §6 contract."""
        if getattr(self._dictation, "recording", False):
            return {"active": True, "mode": "dictation"}
        if getattr(self._voice_note, "recording", False):
            return {"active": True, "mode": "voice_note"}
        if self._mic_mode_override != "idle":
            return {"active": True, "mode": self._mic_mode_override}
        return {"active": False, "mode": "idle"}

    def update_indicator_state(
        self,
        *,
        attention_count: int | None = None,
        urgent_count: int | None = None,
        ap_count: int | None = None,
        ak_count: int | None = None,
        in_count: int | None = None,
        tok_per_sec: float | None = None,
        active_agents: int | None = None,
        routing_mode: RoutingMode | None = None,
        preferred_channel: str | None = None,
        desktop_dnd: bool | None = None,
        working: bool | None = None,
        recording: bool | None = None,
        voice_note_recording: bool | None = None,
    ) -> dict[str, Any]:
        """Update strictly non-PII indicator state for ``mypai@mypai`` and emit D-Bus delta."""
        st = self._indicator_state
        if attention_count is not None:
            st.attention_count = max(0, int(attention_count))
        if urgent_count is not None:
            st.urgent_count = max(0, int(urgent_count))
        if ap_count is not None:
            st.ap_count = max(0, int(ap_count))
        if ak_count is not None:
            st.ak_count = max(0, int(ak_count))
        if in_count is not None:
            st.in_count = max(0, int(in_count))
        if tok_per_sec is not None:
            st.tok_per_sec = max(0.0, round(float(tok_per_sec), 1))
        if active_agents is not None:
            st.active_agents = max(0, int(active_agents))
        if routing_mode is not None:
            st.routing_mode = routing_mode
        if preferred_channel is not None:
            st.preferred_channel = preferred_channel
        if desktop_dnd is not None:
            st.desktop_dnd = bool(desktop_dnd)
        if working is not None:
            st.working = bool(working)
        if recording is not None:
            st.recording = bool(recording)
        if voice_note_recording is not None:
            st.voice_note_recording = bool(voice_note_recording)
        self._dbus_exporter.emit_if_changed()
        return self.top_bar_led_state()

    def set_mic_recording_mode(self, mode: str) -> dict[str, Any]:
        """Update external microphone recording mode (e.g. ``live_voice``, ``passive_coach``)."""
        norm = str(mode or "idle").strip().lower()
        typed_mode = _MIC_MODE_LOOKUP.get(norm)
        if typed_mode is None:
            raise ValueError(
                f"Invalid mic_recording mode {mode!r}; expected one of {', '.join(sorted(VALID_MIC_RECORDING_MODES))}"
            )
        self._mic_mode_override = typed_mode
        self._indicator_state.recording = bool(self.mic_recording_state()["active"])
        self._dbus_exporter.emit_if_changed()
        self._schedule_presence_push()
        return self.mic_recording_state()

    def set_working_state(self, working: bool) -> dict[str, Any]:
        """Update non-PII streaming/working LED state for the GNOME top-bar indicator."""
        self._indicator_state.working = bool(working)
        self._dbus_exporter.emit_if_changed()
        return self.top_bar_led_state()

    def desktop_presence_payload(self) -> dict[str, Any]:
        """Return full desktop presence payload enriched with ``desktop_music`` and ``mic_recording``."""
        return {
            **self._presence.to_dict(),
            "desktop_music": dict(self._desktop_music),
            "mic_recording": self.mic_recording_state(),
        }

    def top_bar_led_state(self) -> dict[str, Any]:
        """Return strictly non-PII LED, tok/s, active agents, and badge state for ``mypai@mypai``."""
        st = self._indicator_state
        return compute_top_bar_led_state(
            attention_count=st.attention_count,
            urgent_count=st.urgent_count,
            ap_count=st.ap_count,
            ak_count=st.ak_count,
            in_count=st.in_count,
            tok_per_sec=st.tok_per_sec,
            active_agents=st.active_agents,
            routing_mode=st.routing_mode,
            preferred_channel=st.preferred_channel,
            desktop_dnd=self._presence.dnd or st.desktop_dnd,
            working=st.working,
            mic_recording=self.mic_recording_state(),
            desktop_music=self._desktop_music,
            phone_call_active=self._mobile_presence.phone_call_active,
            call_state=self._mobile_presence.call_state,
        )

    async def report_shell_phone_call(
        self,
        active: bool,
        call_state: str = "idle",
    ) -> dict[str, Any]:
        """Ingest strictly non-PII ``phone_call_active`` / ``call_state`` from ``mypai@mypai``."""
        snap = await self._gsconnect.report_shell_call_state(active, call_state)
        self._mobile_presence = snap
        self._dbus_exporter.emit_if_changed()
        return {
            "ok": True,
            "phone_call_active": snap.phone_call_active,
            "call_state": snap.call_state,
        }

    def _schedule_presence_push(self) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        task = asyncio.create_task(self._push_presence())
        self._bg_presence_tasks.add(task)
        task.add_done_callback(self._bg_presence_tasks.discard)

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
        self._indicator_state.recording = recording
        self._dbus_exporter.emit_if_changed()
        self._schedule_presence_push()

    def _on_voice_note_recording_changed(self, recording: bool) -> None:
        self._indicator_state.voice_note_recording = recording
        self._dbus_exporter.emit_if_changed()
        self._schedule_presence_push()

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
        """Strictly host-local dictation toggle (Ctrl+Alt+Space or mypai@mypai menu only)."""
        if getattr(self._voice_note, "recording", False):
            return DictationResult(ok=False, error="Voice note recording already in progress")
        return await self._dictation.toggle()

    async def toggle_voice_note(self) -> VoiceNoteCaptureResult:
        """Strictly host-local voice-note capture toggle (Super+Shift+E or mypai@mypai menu only)."""
        if getattr(self._dictation, "recording", False):
            return VoiceNoteCaptureResult(ok=False, error="Dictation recording already in progress")
        return await self._voice_note.toggle()

    async def set_routing_mode(self, mode: RoutingMode) -> dict[str, Any] | None:
        """Update Gateway routing mode via verified ``token:desktop-bridge`` ``POST /v1/presence/routing``."""
        res = await self._gateway_post("/v1/presence/routing", {"mode": mode})
        if isinstance(res, dict):
            eff_mode = str(res.get("routing_mode") or mode).strip().lower()
            norm_mode: RoutingMode = (
                eff_mode if eff_mode in ("auto", "desktop", "mobile", "dnd") else mode
            )  # type: ignore[assignment]
            pref_chan = str(res.get("preferred_channel") or self._indicator_state.preferred_channel)
            self.update_indicator_state(routing_mode=norm_mode, preferred_channel=pref_chan)
        return res

    async def refresh_indicator_from_gateway(self) -> None:
        """Fetch strictly non-PII counts, live tok/s, active agents & routing mode from Gateway."""
        att = await self._gateway_get("/v1/attention?include_informs=true")
        pres = await self._gateway_get("/v1/presence")
        att_count: int | None = None
        urg_count: int | None = None
        ap_count: int | None = None
        ak_count: int | None = None
        in_count: int | None = None
        tok_per_sec: float | None = None
        active_agents: int | None = None
        if isinstance(att, dict):
            if isinstance(att.get("count"), int):
                att_count = int(att["count"])
            if isinstance(att.get("urgent_count"), int):
                urg_count = int(att["urgent_count"])
            items = att.get("items")
            if isinstance(items, list):
                ap = 0
                ak = 0
                inf = 0
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    kind = str(item.get("kind") or "").strip().lower()
                    if kind in ("approval", "board_plan", "board_review"):
                        ap += 1
                    elif kind == "ask":
                        ak += 1
                    elif kind == "inform":
                        inf += 1
                ap_count = ap
                ak_count = ak
                in_count = inf
                if att_count is None:
                    att_count = ap + ak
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
            raw_tps = pres.get("tok_per_sec")
            if isinstance(raw_tps, (int, float)) and not isinstance(raw_tps, bool):
                tok_per_sec = float(raw_tps)
            raw_agents = pres.get("active_agents")
            if isinstance(raw_agents, int) and not isinstance(raw_agents, bool):
                active_agents = int(raw_agents)
        self.update_indicator_state(
            attention_count=att_count,
            urgent_count=urg_count,
            ap_count=ap_count,
            ak_count=ak_count,
            in_count=in_count,
            tok_per_sec=tok_per_sec,
            active_agents=active_agents,
            routing_mode=r_mode,
            preferred_channel=pref_chan,
            desktop_dnd=self._presence.dnd,
        )

    async def show_banner(
        self,
        text: str,
        *,
        title: str = "",
        level: str = "info",
        duration_ms: int = 4500,
        source: str = "gateway",
    ) -> dict[str, Any]:
        """Validate and dispatch a Bauchbinde lower-third banner to GNOME ``mypai@mypai``."""
        clean_text = " ".join(str(text or "").split()).strip()
        if not clean_text:
            raise ValueError("Banner text must not be empty")
        clean_text = clean_text[:280]
        clean_title = " ".join(str(title or "").split()).strip()[:80]
        norm_level = str(level or "info").strip().lower()
        if norm_level not in VALID_BANNER_LEVELS:
            raise ValueError(
                f"Unsupported banner level {level!r}; allowed: {', '.join(sorted(VALID_BANNER_LEVELS))}"
            )
        if isinstance(duration_ms, bool) or not isinstance(duration_ms, (int, float)):
            raise ValueError("duration_ms must be an integer between 1000 and 60000")
        eff_duration = max(1000, min(60000, int(duration_ms)))
        clean_source = " ".join(str(source or "gateway").split()).strip()[:64] or "gateway"

        res: dict[str, Any] = {
            "ok": True,
            "displayed": False,
            "reason": "gnome_extension_unavailable",
        }
        dbus_show = getattr(self._dbus, "show_banner", None)
        if callable(dbus_show):
            raw = await dbus_show(
                clean_text,
                title=clean_title,
                level=norm_level,
                duration_ms=eff_duration,
                source=clean_source,
            )
            if isinstance(raw, dict):
                res = dict(raw)

        if not res.get("displayed") and self._dbus_exporter.exported:
            if self._dbus_exporter.emit_banner(
                text=clean_text,
                title=clean_title,
                level=norm_level,
                duration_ms=eff_duration,
                source=clean_source,
            ):
                res["signal_emitted"] = True

        return {
            "ok": bool(res.get("ok", True)),
            "displayed": bool(res.get("displayed", False)),
            "reason": str(res.get("reason") or "gnome_extension_unavailable"),
            "text": clean_text,
            "title": clean_title,
            "level": norm_level,
            "duration_ms": eff_duration,
            "source": clean_source,
        }

    def get_preferences(self) -> dict[str, Any]:
        """Read merged host GSettings (``mypai@mypai``) and ``console-prefs.json`` preferences."""
        gsettings_ok, gs_vals = self._gsettings.read_all()
        console_prefs = load_console_prefs(self._console_prefs_path)
        prefs: dict[str, Any] = {
            **gs_vals,
            "default_console_mode": (
                gs_vals["default_console_mode"] if gsettings_ok else console_prefs.console_mode
            ),
            "theme": console_prefs.color_scheme,
            "font_scale": console_prefs.font_scale,
            "focus_halo": console_prefs.focus_halo,
            "default_audio_player": (
                self._mpris.default_audio_player or console_prefs.default_audio_player
            ),
        }
        return {
            "ok": True,
            "gsettings_available": gsettings_ok,
            "preferences": prefs,
        }

    async def patch_preferences(self, raw_updates: Mapping[str, Any]) -> dict[str, Any]:
        """Validate and apply updates to host GSettings and ``console-prefs.json``."""
        if not raw_updates:
            raise ValueError("Provide at least one preference field to update")

        normalized: dict[str, Any] = {}
        for raw_key, raw_val in raw_updates.items():
            key = _PREF_KEY_ALIASES.get(str(raw_key).strip(), str(raw_key).strip())
            if key not in _ALL_HOST_PREF_KEYS:
                raise ValueError(f"Unknown host preference key: {raw_key!r}")
            normalized[key] = _validate_host_pref_value(key, raw_val)

        gsettings_updates = {k: v for k, v in normalized.items() if k in _HOST_GSETTINGS_SPECS}
        gsettings_written = False
        if gsettings_updates:
            gsettings_written = self._gsettings.write(gsettings_updates)

        console_changed = any(k in _CONSOLE_PREF_KEYS for k in normalized)
        if console_changed:
            cur = load_console_prefs(self._console_prefs_path)
            next_prefs = ConsolePrefs(
                console_mode=normalize_geometry_mode(
                    normalized.get("default_console_mode", cur.console_mode),
                    default=cur.console_mode,
                ),
                color_scheme=normalize_color_scheme(
                    normalized.get("theme", cur.color_scheme),
                    default=cur.color_scheme,
                ),
                font_scale=int(normalized.get("font_scale", cur.font_scale)),
                focus_halo=bool(normalized.get("focus_halo", cur.focus_halo)),
                default_audio_player=str(
                    normalized.get("default_audio_player", cur.default_audio_player)
                ),
            )
            save_console_prefs(next_prefs, self._console_prefs_path)
            if "default_audio_player" in normalized:
                self._mpris.set_default_audio_player(next_prefs.default_audio_player)
            if "default_console_mode" in normalized and getattr(self._dbus, "bus", None):
                with contextlib.suppress(Exception):
                    await self.set_console_geometry_mode(next_prefs.console_mode)

        current = self.get_preferences()
        current["updated_keys"] = sorted(normalized.keys())
        current["gsettings_written"] = gsettings_written
        return current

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
        if dbus_bus is not None and self._enable_dbus_indicator:
            with contextlib.suppress(Exception):
                await self._dbus_exporter.start(bus=dbus_bus)
            self._indicator_state.desktop_dnd = self._presence.dnd
            with contextlib.suppress(Exception):
                await self.refresh_indicator_from_gateway()
        self._dbus_exporter.emit_if_changed(force=True)
        if dbus_bus is not None:
            with contextlib.suppress(Exception):
                await self._start_mpris_monitor(
                    bus=dbus_bus,
                    match_adder=match_adder,
                    match_remover=match_remover,
                )
        with contextlib.suppress(Exception):
            await self.get_media_status()
            await self._push_presence()
            self._dbus_exporter.emit_if_changed()
        if self._last_pushed is None:
            self._startup_sync_task = asyncio.create_task(
                self._retry_initial_presence_push(),
                name="desktop-bridge-initial-presence-sync",
            )
        # Only fall back to periodic MPRIS polling when D-Bus MPRIS signal subscription is unavailable.
        if not self._mpris_signals_subscribed and self._presence_refresh_interval_seconds > 0:
            self._presence_refresh_task = asyncio.create_task(
                self._periodic_presence_refresh_loop(),
                name="desktop-bridge-presence-refresh",
            )

    async def _start_mpris_monitor(
        self,
        *,
        bus: Any,
        match_adder: Callable[[str], Awaitable[bool]] | None = None,
        match_remover: Callable[[str], Awaitable[None]] | None = None,
    ) -> bool:
        """Subscribe to MPRIS player lifecycle and playback/metadata D-Bus signals (zero polling)."""
        if not hasattr(bus, "add_message_handler") or match_adder is None:
            return False
        added_all = True
        for rule in MPRIS_MATCH_RULES:
            ok = await match_adder(rule)
            if ok:
                self._mpris_matches.append(rule)
            else:
                added_all = False
        if added_all and self._mpris_matches:
            bus.add_message_handler(self._handle_mpris_dbus_message)
            self._mpris_handler_attached = True
            self._mpris_signals_subscribed = True
            return True
        if match_remover is not None:
            for rule in list(self._mpris_matches):
                with contextlib.suppress(Exception):
                    await match_remover(rule)
        self._mpris_matches.clear()
        self._mpris_signals_subscribed = False
        return False

    async def _stop_mpris_monitor(self) -> None:
        if self._mpris_refresh_task is not None:
            self._mpris_refresh_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._mpris_refresh_task
            self._mpris_refresh_task = None
        dbus_bus = getattr(self._dbus, "bus", None)
        if (
            self._mpris_handler_attached
            and dbus_bus is not None
            and hasattr(dbus_bus, "remove_message_handler")
        ):
            with contextlib.suppress(Exception):
                dbus_bus.remove_message_handler(self._handle_mpris_dbus_message)
        self._mpris_handler_attached = False
        remove_match = getattr(self._dbus, "remove_match", None)
        if callable(remove_match):
            for rule in list(self._mpris_matches):
                with contextlib.suppress(Exception):
                    await remove_match(rule)
        self._mpris_matches.clear()
        self._mpris_signals_subscribed = False

    def _schedule_mpris_refresh(self, delay_s: float = 0.1) -> None:
        if self._mpris_refresh_task is not None and not self._mpris_refresh_task.done():
            return

        async def _run() -> None:
            try:
                if delay_s > 0:
                    await asyncio.sleep(delay_s)
                await self.get_media_status()
                await self._push_presence()
                self._dbus_exporter.emit_if_changed()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("Event-driven MPRIS refresh failed", exc_info=True)

        self._mpris_refresh_task = asyncio.create_task(_run(), name="desktop-bridge-mpris-refresh")

    def _handle_mpris_dbus_message(self, msg: Any) -> bool | None:
        try:
            from dbus_fast import MessageType

            if getattr(msg, "message_type", None) != MessageType.SIGNAL:
                return None
            iface = str(getattr(msg, "interface", "") or "")
            member = str(getattr(msg, "member", "") or "")
            path = str(getattr(msg, "path", "") or "")
            body = getattr(msg, "body", None) or []

            if iface == DBUS_INTERFACE and member == "NameOwnerChanged":
                if body and str(body[0]).startswith(MPRIS_BUS_PREFIX):
                    self._schedule_mpris_refresh()
                return None
            if (
                iface == PROPERTIES_INTERFACE
                and member == "PropertiesChanged"
                and path == MPRIS_OBJECT_PATH
                and body
                and str(body[0]) == MPRIS_PLAYER_INTERFACE
            ):
                self._schedule_mpris_refresh()
        except Exception:
            log.debug("Failed to process MPRIS D-Bus signal", exc_info=True)
        return None

    async def _periodic_presence_refresh_loop(self) -> None:
        """Periodically refresh MPRIS music state and push desktop presence deltas to Gateway."""
        interval = max(0.2, self._presence_refresh_interval_seconds)
        try:
            while True:
                await asyncio.sleep(interval)
                with contextlib.suppress(Exception):
                    await self.get_media_status()
                with contextlib.suppress(Exception):
                    await self._push_presence()
        except asyncio.CancelledError:
            return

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
        if self._presence_refresh_task is not None:
            self._presence_refresh_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._presence_refresh_task
            self._presence_refresh_task = None
        await self._stop_mpris_monitor()
        for task in list(self._bg_presence_tasks):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._bg_presence_tasks.clear()

        for nid in list(self._notifications):
            tracked = self._notifications.pop(nid, None)
            if tracked is not None:
                self._prune_tracked_attachments(tracked, force_opened=True)
        self._req_to_nid.clear()

        with contextlib.suppress(Exception):
            await self._dbus_exporter.stop()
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
        token = self.active_auth_token
        return {"Authorization": f"Bearer {token}"} if token else {}

    def _apply_child_auth_env(self, env: dict[str, str]) -> None:
        """Inject role-bound ``token:desktop-bridge`` env vars for host helpers."""
        env["PRINCIPAL_GATEWAY_URL"] = self._gateway_url
        if self._desktop_bridge_token:
            env["MYPAI_TOKEN_DESKTOP_BRIDGE"] = self._desktop_bridge_token
            env["MYPAI_GATEWAY_TOKEN"] = self._desktop_bridge_token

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
        self._indicator_state.desktop_dnd = snapshot.dnd
        self._dbus_exporter.emit_if_changed()
        await self._push_presence()

    async def _on_mobile_presence_changed(self, snapshot: MobilePresenceSnapshot) -> None:
        self._mobile_presence = snapshot
        self._dbus_exporter.emit_if_changed()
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
        snap = self.desktop_presence_payload()
        changed = self._last_pushed is None or (
            snap["active"] != self._last_pushed.get("active")
            or snap["locked"] != self._last_pushed.get("locked")
            or snap["dnd"] != self._last_pushed.get("dnd")
            or snap["connected"] != self._last_pushed.get("connected")
            or snap["desktop_music"] != self._last_pushed.get("desktop_music")
            or snap["mic_recording"] != self._last_pushed.get("mic_recording")
        )
        if force or changed:
            res = await self._gateway_post("/v1/presence/desktop", snap)
            if res is not None:
                self._last_pushed = snap

    async def get_media_players(self) -> dict[str, Any]:
        """Enumerate all active MPRIS players along with selected & default audio player."""
        bus = getattr(self._dbus, "bus", None)
        players = await self._mpris.list_players(bus=bus)
        status = await self.get_media_status()
        return {
            "ok": True,
            "players": players,
            "selected_player": self._mpris.selected_player,
            "default_audio_player": self._mpris.default_audio_player,
            **status,
        }

    async def get_media_status(self, *, player: str | None = None) -> dict[str, Any]:
        """Return ``{status, player, title, artist}`` cleanly even when no MPRIS player runs."""
        bus = getattr(self._dbus, "bus", None)
        snap = await self._mpris.get_status(bus=bus, player=player)
        if player is None or not str(player).strip():
            self._desktop_music = dict(snap)
        return snap

    async def media_control(self, action: str, *, player: str | None = None) -> dict[str, Any]:
        """Execute an allowlisted MPRIS+ action without crashing when no player is running."""
        bus = getattr(self._dbus, "bus", None)
        res = await self._mpris.control(action, bus=bus, player=player)
        self._desktop_music = self._mpris.last_status
        await self._push_presence()
        return res

    def _resolve_sound_target(
        self,
        *,
        sound: str | None = None,
        file_path: str | None = None,
    ) -> tuple[Path, str]:
        """Resolve an allowlisted sound name or validated audio file path under safe roots."""
        clean_sound = sound.strip().lower() if isinstance(sound, str) and sound.strip() else None
        clean_path = file_path.strip() if isinstance(file_path, str) and file_path.strip() else None
        if not clean_sound and not clean_path:
            raise ValueError("play_sound requires either 'sound' or 'file_path'")

        allowed_roots = (
            self._allowed_sound_roots
            if self._allowed_sound_roots is not None
            else default_allowed_sound_roots()
        )

        if clean_path is not None:
            if "\x00" in clean_path or "\n" in clean_path or "\r" in clean_path:
                raise ValueError("Invalid characters in sound file_path")
            cand = Path(os.path.expandvars(clean_path)).expanduser()
            if not cand.is_absolute():
                raise ValueError("Sound file_path must be an absolute path")
            resolved = cand.resolve()
            if not any(resolved == root or resolved.is_relative_to(root) for root in allowed_roots):
                raise ValueError(
                    f"Sound file_path is outside allowed audio directories: {clean_path}"
                )
            if resolved.suffix.lower() not in ALLOWED_SOUND_EXTENSIONS:
                raise ValueError(f"Unsupported sound file extension: {resolved.suffix or '(none)'}")
            if not resolved.is_file():
                raise ValueError(f"Sound file does not exist: {resolved}")
            return resolved, clean_sound or resolved.stem

        assert clean_sound is not None
        candidates = ALLOWED_DESKTOP_SOUNDS.get(clean_sound)
        if candidates is None:
            allowed = ", ".join(sorted(ALLOWED_DESKTOP_SOUNDS))
            raise ValueError(f"Unknown sound name '{sound}'; allowed: {allowed}")

        search_dirs: list[Path] = []
        for root in allowed_roots:
            search_dirs.append(root)
            stereo = root / "freedesktop" / "stereo"
            if stereo not in search_dirs:
                search_dirs.append(stereo)

        for fname in candidates:
            for directory in search_dirs:
                probe = directory / fname
                try:
                    res = probe.resolve()
                except OSError:
                    continue
                if res.is_file() and any(res.is_relative_to(r) for r in allowed_roots):
                    return res, clean_sound

        raise FileNotFoundError(
            f"No installed audio asset found for allowlisted sound '{clean_sound}'"
        )

    async def play_sound(
        self,
        *,
        sound: str | None = None,
        file_path: str | None = None,
        volume: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Play an allowlisted desktop sound or validated audio file via ``pw-play`` / ``paplay``."""
        eff_vol: float | None = None
        if volume is not None:
            if isinstance(volume, bool) or not isinstance(volume, (int, float)):
                raise ValueError("volume must be a number between 0.0 and 1.5")
            eff_vol = float(volume)
            if not (0.0 <= eff_vol <= 1.5):
                raise ValueError("volume must be between 0.0 and 1.5")

        try:
            target_path, label = self._resolve_sound_target(sound=sound, file_path=file_path)
        except FileNotFoundError as exc:
            return 404, {"ok": False, "error": str(exc)}

        pw_play = self._which("pw-play")
        paplay = self._which("paplay")
        if pw_play:
            player_bin = "pw-play"
            cmd = [pw_play]
            if eff_vol is not None:
                cmd.extend(["--volume", f"{eff_vol:.3f}"])
            cmd.append(str(target_path))
        elif paplay:
            player_bin = "paplay"
            cmd = [paplay]
            if eff_vol is not None:
                pa_vol = max(0, min(98304, int(round(eff_vol * 65536))))
                cmd.extend(["--volume", str(pa_vol)])
            cmd.append(str(target_path))
        else:
            return 503, {"ok": False, "error": "Neither pw-play nor paplay is installed on host"}

        rc, _out, err = await self._sound_cmd_runner(cmd, 10.0)
        if rc != 0:
            return 502, {
                "ok": False,
                "player": player_bin,
                "sound": label,
                "file_path": str(target_path),
                "error": err.strip() or f"{player_bin} exited with status {rc}",
            }
        return 200, {
            "ok": True,
            "player": player_bin,
            "sound": label,
            "file_path": str(target_path),
            "volume": eff_vol,
        }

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

    async def close_notification(self, notification_id: int, *, force_opened: bool = True) -> bool:
        tracked = self._notifications.pop(notification_id, None)
        if tracked is not None:
            if tracked.request_id and self._req_to_nid.get(tracked.request_id) == notification_id:
                self._req_to_nid.pop(tracked.request_id, None)
            self._prune_tracked_attachments(tracked, force_opened=force_opened)
        await self._dbus.close_notification(notification_id)
        return tracked is not None

    async def close_request(self, request_id: str) -> bool:
        """Close the GNOME notification associated with request_id."""
        closed = False
        nid = self._req_to_nid.pop(request_id, None)
        if nid is not None:
            tracked = self._notifications.pop(nid, None)
            if tracked is not None:
                self._prune_tracked_attachments(tracked, force_opened=True)
            await self._dbus.close_notification(nid)
            closed = True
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
            await self.close_notification(notification_id, force_opened=False)
            return

        if action_key == "default":
            if tracked is None:
                return
            opened_any = False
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
                    opened_any = await self._open_local_file(local_path)
            if tracked.kind == "inform" and tracked.request_id:
                await self._gateway_post(
                    f"/v1/informs/{tracked.request_id}/read",
                    {"read_channel": "desktop"},
                )
                await self.close_notification(notification_id, force_opened=not opened_any)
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
            req_id = action_key.split(":", 1)[1].strip()
            if action_key.startswith("details:"):
                focus_target = f"approval:{req_id}" if req_id else "inbox"
            else:
                focus_target = f"ask:{req_id}" if req_id else "questions"
            await self.show_console(focus_target)

    async def _call_console(
        self,
        method: str,
        focus_target: str = "",
        *,
        geometry_mode: str = "",
    ) -> dict[str, Any]:
        """Invoke ``org.mypai.Console`` over session D-Bus (or injected test hook)."""
        if self._console_caller is not None:
            arg = geometry_mode if method == "SetGeometryMode" else focus_target
            return await self._console_caller(method, arg)
        dbus_bus = getattr(self._dbus, "bus", None)
        if dbus_bus is not None and hasattr(dbus_bus, "call"):
            ok, detail = await send_dbus_command(
                method,
                focus_target=focus_target,
                geometry_mode=geometry_mode,
                bus=dbus_bus,
            )
            if ok:
                if method in ("ToggleHalfFull", "SetGeometryMode"):
                    return {"ok": True, "method": method, "mode": str(detail)}
                return {"ok": True, "method": method, "visible": bool(detail)}
            log.debug(
                "%s.%s over session D-Bus failed (%s); falling back to browser",
                CONSOLE_DBUS_NAME,
                method,
                detail,
            )
        # Fallback if preloaded console daemon is not running
        if method == "Hide":
            return {"ok": True, "method": method, "visible": False}
        if method in ("ToggleHalfFull", "SetGeometryMode"):
            return await self.open_control_plane_ui("/ui#/chat")
        route = "/ui#/chat"
        if method == "Show" and focus_target == "inbox":
            route = "/ui#/chat?focus=inbox"
        elif method == "Show" and focus_target == "questions":
            route = "/ui#/chat?focus=questions"
        elif method == "Show" and focus_target.startswith("approval:"):
            item_id = focus_target.split(":", 1)[1].strip()
            route = f"/ui#/chat?focus=inbox&item={item_id}" if item_id else "/ui#/chat?focus=inbox"
        elif method == "Show" and focus_target.startswith("ask:"):
            item_id = focus_target.split(":", 1)[1].strip()
            route = (
                f"/ui#/chat?focus=questions&item={item_id}"
                if item_id
                else "/ui#/chat?focus=questions"
            )
        elif method == "Show" and focus_target in ("host", "board", "sessions", "pim", "bio"):
            route = f"/ui#/{focus_target}"
        elif method == "ShowWishModal":
            route = "/ui#/chat?modal=wish"
        elif method == "ShowVoiceLive":
            route = "/ui#/chat?audio=live"
        return await self.open_control_plane_ui(route)

    async def toggle_console(self) -> dict[str, Any]:
        """Toggle the preloaded GNOME Console (``org.mypai.Console.Toggle``)."""
        return await self._call_console("Toggle")

    async def toggle_console_half_full(self) -> dict[str, Any]:
        """Toggle the Console between Half-GUI (50%) and Full-GUI (100%)."""
        return await self._call_console("ToggleHalfFull")

    async def set_console_geometry_mode(self, mode: str) -> dict[str, Any]:
        """Set the Console geometry mode to ``'half'`` or ``'full'``."""
        norm = normalize_geometry_mode(mode)
        return await self._call_console("SetGeometryMode", geometry_mode=norm)

    async def show_console(self, focus_target: str = "") -> dict[str, Any]:
        """Show the preloaded GNOME Console focused on *focus_target*."""
        return await self._call_console("Show", focus_target)

    async def hide_console(self) -> dict[str, Any]:
        """Hide the preloaded GNOME Console."""
        return await self._call_console("Hide")

    async def show_wish_modal(self) -> dict[str, Any]:
        """Open the Console directly to the WebUI Capture UI Wish modal."""
        return await self._call_console("ShowWishModal", "wish")

    async def show_voice_live(self) -> dict[str, Any]:
        """Open the Console directly to the inline Live Voice / Audio Dock."""
        return await self._call_console("ShowVoiceLive", "voice_live")

    async def open_attention_gui(self) -> dict[str, Any]:
        """Focus Unified Chat Approvals/Inbox inside the Console (replaces retired GTK4 GUI)."""
        try:
            launcher = self._attention_launcher
            if callable(launcher):
                res = launcher()
                if asyncio.iscoroutine(res):
                    await res
                return {"ok": True, "launched": True}
            res = await self.show_console("inbox")
            return {"ok": bool(res.get("ok")), "launched": bool(res.get("ok")), **res}
        except Exception as exc:
            log.warning("Failed to open Unified Chat inbox console: %s", exc)
            return {"ok": False, "launched": False, "error": str(exc)}

    async def open_control_plane_ui(self, next_path: str = "/ui") -> dict[str, Any]:
        """Mint a 30s one-time UI launch ticket via ``token:desktop-bridge`` and open in browser."""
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
        if getattr(self._dbus, "bus", None) is not None:
            with contextlib.suppress(Exception):
                await self.hide_console()
        return {"ok": True, "url": url, "expires_in": res.get("expires_in")}

    async def capture_screen(self, *, timeout: float = 120.0) -> tuple[int, dict[str, Any]]:
        """Invoke host ``mypai-capture --upload`` (unconditionally interactive GNOME portal)."""
        if self._capture_runner is not None:
            return await self._capture_runner()

        env = dict(os.environ)
        self._apply_child_auth_env(env)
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
        self._apply_child_auth_env(env)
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
        """Open the WebUI Capture UI Wish modal inside the Console."""
        try:
            launcher = self._wish_dialog_launcher
            if callable(launcher):
                res = launcher(image_path, source)
                if asyncio.iscoroutine(res):
                    await res
                return {"ok": True, "launched": True}

            res = await self.show_wish_modal()
            return {"ok": bool(res.get("ok")), "launched": bool(res.get("ok")), **res}
        except Exception as exc:
            log.warning("Failed to open WebUI Wish modal: %s", exc)
            return {"ok": False, "launched": False, "error": str(exc)}

    async def trigger_biofeedback_checkin(self) -> dict[str, Any]:
        """Trigger instant on-demand ``(Bio)-Feedback`` A2UI check-in via Gateway (role='limited').

        Never spawns ``BioFeedback.ts`` directly with ``MYPAI_TOKEN_DESKTOP_BRIDGE``
        (``principal_verified=True``). Delegates to ``POST /v1/biofeedback/checkin`` so
        ``mypai-gateway`` spawns the check-in with strictly ``role="limited"``.
        """
        triggered = False
        trigger_error: str | None = None
        try:
            launcher = self._biofeedback_launcher
            if callable(launcher):
                res = launcher()
                if asyncio.iscoroutine(res):
                    await res
                triggered = True
            elif self._http_client is None:
                trigger_error = "Gateway HTTP client unavailable"
            else:
                resp = await self._http_client.post(
                    "/v1/biofeedback/checkin",
                    json={"source": "desktop"},
                    headers=self._auth_headers(),
                )
                if 200 <= resp.status_code < 300:
                    triggered = True
                else:
                    detail = ""
                    with contextlib.suppress(Exception):
                        payload = resp.json()
                        if isinstance(payload, dict):
                            detail = str(payload.get("error") or payload.get("detail") or "")
                    trigger_error = detail or f"Gateway returned HTTP {resp.status_code}"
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
        self._prune_tracked_attachments(tracked, force_opened=True)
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
                "presence": service.desktop_presence_payload(),
                "mobile_presence": service.mobile_presence.to_dict(),
                "desktop_music": service.desktop_music,
                "mic_recording": service.mic_recording_state(),
                "led_state": service.top_bar_led_state(),
            }
        )

    async def get_presence(_request: Request) -> JSONResponse:
        return JSONResponse(service.desktop_presence_payload())

    async def get_led_state(_request: Request) -> JSONResponse:
        return JSONResponse(service.top_bar_led_state())

    async def get_media_status_route(_request: Request) -> JSONResponse:
        player = _request.query_params.get("player")
        try:
            res = await service.get_media_status(player=player)
            return JSONResponse(res)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    async def get_media_players_route(_request: Request) -> JSONResponse:
        res = await service.get_media_players()
        return JSONResponse(res)

    async def get_preferences_route(_request: Request) -> JSONResponse:
        return JSONResponse(service.get_preferences())

    async def patch_preferences_route(request: Request) -> JSONResponse:
        body, err_resp = await _json_object(request)
        if err_resp is not None or body is None:
            return err_resp or JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        try:
            res = await service.patch_preferences(body)
            return JSONResponse(res)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def post_banner_route(request: Request) -> JSONResponse:
        body, err_resp = await _json_object(request)
        if err_resp is not None or body is None:
            return err_resp or JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        try:
            res = await service.show_banner(
                str(body.get("text") or ""),
                title=str(body.get("title") or ""),
                level=str(body.get("level") or "info"),
                duration_ms=body.get("duration_ms", 4500),
                source=str(body.get("source") or "gateway"),
            )
            return JSONResponse(res)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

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

    async def get_host_metrics(_request: Request) -> JSONResponse:
        return JSONResponse(await asyncio.to_thread(collect_host_metrics))

    async def post_indicator(request: Request) -> JSONResponse:
        body, err_resp = await _json_object(request)
        if err_resp is not None or body is None:
            return err_resp or JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        kwargs: dict[str, Any] = {}
        for int_key in (
            "attention_count",
            "urgent_count",
            "ap_count",
            "ak_count",
            "in_count",
            "active_agents",
        ):
            val = body.get(int_key)
            if isinstance(val, int) and not isinstance(val, bool):
                kwargs[int_key] = val
        raw_tps = body.get("tok_per_sec")
        if isinstance(raw_tps, (int, float)) and not isinstance(raw_tps, bool):
            kwargs["tok_per_sec"] = float(raw_tps)
        if isinstance(body.get("working"), bool):
            kwargs["working"] = body["working"]
        raw_rm = body.get("routing_mode")
        if isinstance(raw_rm, str) and raw_rm.strip().lower() in (
            "auto",
            "desktop",
            "mobile",
            "dnd",
        ):
            kwargs["routing_mode"] = raw_rm.strip().lower()
        raw_pc = body.get("preferred_channel")
        if isinstance(raw_pc, str) and raw_pc.strip():
            kwargs["preferred_channel"] = raw_pc.strip()
        state = service.update_indicator_state(**kwargs)
        return JSONResponse({"ok": True, "led_state": state})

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

    async def post_privileged_run(request: Request) -> JSONResponse:
        body, err_resp = await _json_object(request)
        if err_resp is not None or body is None:
            return err_resp or JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        profile = str(body.get("profile") or "").strip()
        raw_args = body.get("args")
        if raw_args is None:
            args_list: list[str] = []
        elif isinstance(raw_args, list) and all(isinstance(a, str) for a in raw_args):
            args_list = list(raw_args)
        else:
            return JSONResponse(
                {"ok": False, "error": "'args' must be a list of strings"},
                status_code=400,
            )
        digest = str(body.get("digest") or "").strip()
        approval_id = str(body.get("approval_id") or "").strip()
        raw_timeout = body.get("timeout_seconds")
        timeout_seconds: float | None = None
        if raw_timeout is not None:
            if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
                return JSONResponse(
                    {"ok": False, "error": "'timeout_seconds' must be numeric"},
                    status_code=400,
                )
            timeout_seconds = float(raw_timeout)
        try:
            res = await service.system_ops.execute_privileged_profile(
                profile=profile,
                args=args_list,
                expected_digest=digest,
                approval_id=approval_id,
                timeout_seconds=timeout_seconds,
            )
            status_code = 504 if res.get("timed_out") else 200
            return JSONResponse(res, status_code=status_code)
        except PermissionError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def post_media_control(request: Request) -> JSONResponse:
        body, err_resp = await _json_object(request)
        if err_resp is not None or body is None:
            return err_resp or JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        action = str(body.get("action") or "").strip()
        raw_player = body.get("player")
        player = str(raw_player) if raw_player is not None else None
        try:
            res = await service.media_control(action, player=player)
            return JSONResponse(res, status_code=200)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def post_play_sound(request: Request) -> JSONResponse:
        body, err_resp = await _json_object(request)
        if err_resp is not None or body is None:
            return err_resp or JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        raw_sound = body.get("sound")
        raw_file = body.get("file_path")
        sound = str(raw_sound) if raw_sound is not None else None
        file_path = str(raw_file) if raw_file is not None else None
        volume = body.get("volume")
        try:
            rc, res = await service.play_sound(
                sound=sound,
                file_path=file_path,
                volume=volume,
            )
            return JSONResponse(res, status_code=rc)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/v1/presence", get_presence, methods=["GET"]),
        Route("/v1/presence/mobile", get_mobile_presence, methods=["GET"]),
        Route("/v1/led-state", get_led_state, methods=["GET"]),
        Route("/v1/indicator", post_indicator, methods=["POST"]),
        Route("/v1/host-metrics", get_host_metrics, methods=["GET"]),
        Route("/v1/media/status", get_media_status_route, methods=["GET"]),
        Route("/v1/media/players", get_media_players_route, methods=["GET"]),
        Route("/v1/media/control", post_media_control, methods=["POST"]),
        Route("/v1/media/sound", post_play_sound, methods=["POST"]),
        Route("/v1/preferences", get_preferences_route, methods=["GET"]),
        Route("/v1/preferences", patch_preferences_route, methods=["PATCH"]),
        Route("/v1/banner", post_banner_route, methods=["POST"]),
        Route("/v1/privileged/run", post_privileged_run, methods=["POST"]),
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
    sock = bind_unix_socket(sock_path, mode=0o600)

    role_token = resolve_desktop_bridge_token()
    sys_ops = SystemOpsManager(
        enabled=bool(args.enable_system_ops),
        upgrade_source=Path(args.upgrade_source) if args.upgrade_source else None,
        gateway_url=args.gateway_url,
    )
    service = DesktopBridgeService(
        gateway_url=args.gateway_url,
        desktop_bridge_token=role_token,
        afk_threshold_ms=args.afk_seconds * 1000,
        system_ops=sys_ops,
        attachments_dir=default_desktop_attachments_dir(sock_path),
    )
    app = create_bridge_app(service)

    async def _serve() -> None:
        config = uvicorn.Config(
            app,
            log_level=args.log_level.lower(),
            access_log=False,
        )
        server = uvicorn.Server(config)
        try:
            await server.serve(sockets=[sock])
        finally:
            with contextlib.suppress(OSError):
                sock.close()
            with contextlib.suppress(OSError):
                if sock_path.exists():
                    sock_path.unlink()

    asyncio.run(_serve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
