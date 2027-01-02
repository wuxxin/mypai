"""Preloaded GNOME 51 Console WebView Daemon (GTK4 + WebKitGTK 6.0).

Runs on the host alongside ``mypai-desktop-bridge``, keeping a single borderless,
full-width, square-corner GTK4 + WebKitGTK 6.0 window permanently preloaded on
``http://127.0.0.1:22085/ui#/chat?surface=console`` for ``<30ms`` instant
show/hide toggling via D-Bus (``org.mypai.Console``).

TRUST-BOUNDARY & AUTH INVARIANTS (Phase 21 §1.2, §1.3, §7):
- Strictly host-only (refuses execution when ``SANDBOX`` / ``SANDBOX_NAME`` is set).
- Uses ``WebKit.NetworkSession.new_ephemeral()`` — zero cookies/cache on disk,
  zero Bearer tokens ever injected into WebView DOM, JS, or localStorage.
- Authenticates strictly with role-bound host token (``MYPAI_TOKEN_DESKTOP_BRIDGE``
  or ``MYPAI_GATEWAY_TOKEN``, never ``PRINCIPAL_GATEWAY_TOKEN``) via
  ``POST /v1/ui/tickets`` -> ``GET /ui/auth?ticket=...`` -> ``HttpOnly`` cookie;
  silently re-mints a fresh single-use ticket on HTTP ``401`` (with cooldown guard).
- Strict loopback-only WebKit navigation policy: only ``http://127.0.0.1:22085/*``
  (matching configured loopback gateway origin) may load inside the WebView;
  external ``http(s)://`` links delegate to ``xdg-open``; all other schemes block.
- Auto-grants WebKit microphone ``permission-request`` strictly for audio-only
  requests originating from ``http://127.0.0.1:22085``; denies video/other origins.
- All auth, routing, navigation policy, geometry, and D-Bus controller logic is
  strictly GTK-free so it can be unit-tested offline without display/GTK4.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib
import json
import logging
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx

from mypai.defaults import (
    DEFAULT_GATEWAY_URL,
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    default_desktop_bridge_socket,
)
from mypai.gateway.ui_auth import sanitize_next_path

log = logging.getLogger("mypai.desktop.console")

DROPDOWN_APP_ID = "org.mypai.Console"
DROPDOWN_DBUS_NAME = "org.mypai.Console"
DROPDOWN_DBUS_PATH = "/org/mypai/Console"
DROPDOWN_DBUS_INTERFACE = "org.mypai.Console"

DEFAULT_DROPDOWN_NEXT = "/ui#/chat?surface=console"
DEFAULT_DROPDOWN_HEIGHT_RATIO = 1.0
MIN_DROPDOWN_HEIGHT_RATIO = 0.40
MAX_DROPDOWN_HEIGHT_RATIO = 1.0
DEFAULT_PANEL_HEIGHT_PX = 32
DEFAULT_REMINT_COOLDOWN_SECONDS = 3.0
DEFAULT_MAX_CONSECUTIVE_REMINTS = 3
INITIAL_PRELOAD_RETRY_DELAYS_SECONDS: tuple[int, ...] = (1, 2, 3, 5, 8, 10, 15, 15)

ConsoleGeometryMode = Literal["half", "full"]
ColorSchemePref = Literal["system", "light", "dark"]
DEFAULT_DROPDOWN_GEOMETRY_MODE: ConsoleGeometryMode = "half"
VALID_GEOMETRY_MODES: frozenset[str] = frozenset({"half", "full"})
VALID_COLOR_SCHEMES: frozenset[str] = frozenset({"system", "light", "dark"})
DEFAULT_FONT_SCALE = 100
MIN_FONT_SCALE = 80
MAX_FONT_SCALE = 140
FONT_SCALE_STEP = 5

DROPDOWN_GTK_CSS = """
window.mypai-console-window {
    border-radius: 0px;
    border-top: none;
    border-left: none;
    border-right: none;
    border-bottom: 1px solid alpha(@window_fg_color, 0.16);
    box-shadow: none;
    padding: 0px;
    margin: 0px;
}
"""

DROPDOWN_DBUS_XML = f"""
<node>
  <interface name="{DROPDOWN_DBUS_INTERFACE}">
    <method name="Toggle">
      <arg type="b" name="visible" direction="out"/>
    </method>
    <method name="Show">
      <arg type="s" name="focus_target" direction="in"/>
      <arg type="b" name="visible" direction="out"/>
    </method>
    <method name="FocusConsole">
      <arg type="s" name="focus_target" direction="in"/>
      <arg type="b" name="visible" direction="out"/>
    </method>
    <method name="Hide">
      <arg type="b" name="visible" direction="out"/>
    </method>
    <method name="ShowWishModal">
      <arg type="b" name="visible" direction="out"/>
    </method>
    <method name="ShowVoiceLive">
      <arg type="b" name="visible" direction="out"/>
    </method>
    <method name="ToggleHalfFull">
      <arg type="s" name="mode" direction="out"/>
    </method>
    <method name="SetGeometryMode">
      <arg type="s" name="mode" direction="in"/>
      <arg type="s" name="active_mode" direction="out"/>
    </method>
    <property name="Visible" type="b" access="read"/>
    <property name="HeightRatio" type="d" access="read"/>
    <property name="FocusTarget" type="s" access="read"/>
    <property name="GeometryMode" type="s" access="read"/>
    <signal name="VisibilityChanged">
      <arg type="b" name="visible"/>
    </signal>
    <signal name="GeometryModeChanged">
      <arg type="s" name="mode"/>
    </signal>
  </interface>
</node>
"""

NavigationDecision = Literal["allow", "open_external", "block"]

FOCUS_TARGET_TO_NEXT: dict[str, str] = {
    "": "/ui#/chat?surface=console",
    "chat": "/ui#/chat?surface=console",
    "inbox": "/ui#/chat?surface=console&focus=inbox",
    "approvals": "/ui#/chat?surface=console&focus=inbox",
    "questions": "/ui#/chat?surface=console&focus=questions",
    "notices": "/ui#/chat?surface=console&focus=notices",
    "wish": "/ui#/chat?surface=console&modal=wish",
    "voice_live": "/ui#/chat?surface=console&audio=live",
    "voice": "/ui#/chat?surface=console&audio=live",
    "board": "/ui#/board?surface=console",
    "sessions": "/ui#/sessions?surface=console",
    "bio": "/ui#/bio?surface=console",
    "host": "/ui#/host?surface=console",
}

__all__ = [
    "ConsoleGeometryMode",
    "ConsolePrefs",
    "ColorSchemePref",
    "DEFAULT_DROPDOWN_GEOMETRY_MODE",
    "DEFAULT_FONT_SCALE",
    "build_console_prefs_bootstrap_js",
    "default_console_prefs_path",
    "load_console_prefs",
    "normalize_color_scheme",
    "normalize_font_scale",
    "save_console_prefs",
    "DEFAULT_DROPDOWN_HEIGHT_RATIO",
    "DEFAULT_DROPDOWN_NEXT",
    "DEFAULT_MAX_CONSECUTIVE_REMINTS",
    "DEFAULT_PANEL_HEIGHT_PX",
    "DEFAULT_REMINT_COOLDOWN_SECONDS",
    "DROPDOWN_APP_ID",
    "DROPDOWN_DBUS_INTERFACE",
    "DROPDOWN_DBUS_NAME",
    "DROPDOWN_DBUS_PATH",
    "DROPDOWN_DBUS_XML",
    "DROPDOWN_GTK_CSS",
    "DropdownAuthError",
    "DropdownController",
    "DropdownError",
    "DropdownGeometry",
    "DropdownSandboxForbiddenError",
    "FOCUS_TARGET_TO_NEXT",
    "INITIAL_PRELOAD_RETRY_DELAYS_SECONDS",
    "MAX_DROPDOWN_HEIGHT_RATIO",
    "MIN_DROPDOWN_HEIGHT_RATIO",
    "NavigationDecision",
    "VALID_GEOMETRY_MODES",
    "build_arg_parser",
    "build_dropdown_next_path",
    "build_focus_dispatch_js",
    "build_geometry_mode_dispatch_js",
    "clamp_height_ratio",
    "compute_dropdown_geometry",
    "decide_navigation_action",
    "ensure_host_dropdown_environment",
    "is_allowed_loopback_url",
    "main",
    "normalize_focus_target",
    "normalize_geometry_mode",
    "open_browser_ui",
    "resolve_dropdown_token",
    "resolve_open_full_url",
    "run_dropdown_daemon",
    "send_dbus_command",
    "should_grant_permission",
]


def resolve_open_full_url(raw_route: Any, *, gateway_url: str) -> str:
    """Validate an ``open_full`` JS route via ``sanitize_next_path`` before joining ``gateway_url``."""
    route = str(raw_route or "/ui#/chat").strip()
    if route.startswith("#"):
        route = f"/ui{route}"
    safe_route = sanitize_next_path(route)
    return f"{gateway_url.rstrip('/')}{safe_route}"


class DropdownError(RuntimeError):
    """Base error for Console daemon operations."""


class DropdownAuthError(DropdownError):
    """Raised when minting or validating a one-time UI ticket fails."""


class DropdownSandboxForbiddenError(DropdownError):
    """Raised when ``mypai-console`` is invoked inside a sandboxed environment."""


@dataclass(frozen=True)
class DropdownGeometry:
    """Computed monitor-anchored Console geometry (right-docked half or full width)."""

    x: int
    y: int
    width: int
    height: int
    height_ratio: float
    corner_radius_px: int = 0
    bottom_hairline_px: int = 1
    geometry_mode: ConsoleGeometryMode = "full"


def ensure_host_dropdown_environment() -> None:
    """Enforce that ``mypai-console`` runs strictly on the host (never inside a sandbox)."""
    sandbox = (os.environ.get("SANDBOX") or os.environ.get("SANDBOX_NAME") or "").strip()
    if sandbox:
        raise DropdownSandboxForbiddenError(
            f"mypai-console is host-only and cannot run inside sandbox '{sandbox}'"
        )


def resolve_dropdown_token(
    explicit_token: str = "",
    *,
    env: Mapping[str, str] | None = None,
    allow_kpxc_fallback: bool = False,
) -> str:
    """Resolve strictly host-only ``token:desktop-bridge`` (never ``PRINCIPAL_GATEWAY_TOKEN``).

    Precedence: explicit arg -> ``MYPAI_TOKEN_DESKTOP_BRIDGE`` -> ``MYPAI_GATEWAY_TOKEN``
    -> optional host KeePassXC lookup for ``gateway-token-desktop-bridge.localhost``.
    """
    cleaned = explicit_token.strip()
    if cleaned:
        return cleaned
    source = os.environ if env is None else env
    for key in ("MYPAI_TOKEN_DESKTOP_BRIDGE", "MYPAI_GATEWAY_TOKEN"):
        val = (source.get(key) or "").strip()
        if val:
            return val
    if allow_kpxc_fallback:
        from mypai.defaults import resolve_desktop_bridge_host_token

        return resolve_desktop_bridge_host_token(env=source)
    return ""


def normalize_geometry_mode(
    mode: str | None,
    *,
    default: ConsoleGeometryMode = DEFAULT_DROPDOWN_GEOMETRY_MODE,
) -> ConsoleGeometryMode:
    """Normalize a console geometry mode into ``'half'`` or ``'full'``."""
    norm = str(mode or "").strip().lower()
    if norm == "half":
        return "half"
    if norm == "full":
        return "full"
    return default


def clamp_height_ratio(value: float) -> float:
    """Clamp configurable Console height ratio to safe bounds (40%..100%)."""
    return max(MIN_DROPDOWN_HEIGHT_RATIO, min(MAX_DROPDOWN_HEIGHT_RATIO, float(value)))


def compute_dropdown_geometry(
    monitor_x: int,
    monitor_y: int,
    monitor_width: int,
    monitor_height: int,
    *,
    panel_height: int = DEFAULT_PANEL_HEIGHT_PX,
    height_ratio: float = DEFAULT_DROPDOWN_HEIGHT_RATIO,
    geometry_mode: ConsoleGeometryMode = "full",
) -> DropdownGeometry:
    """Compute flush-under-panel Console geometry (right-docked 50% ``half`` or 100% ``full``)."""
    ratio = clamp_height_ratio(height_ratio)
    eff_mode = normalize_geometry_mode(geometry_mode, default="full")
    eff_panel = max(0, int(panel_height))
    eff_width = max(320, int(monitor_width))
    usable_height = max(240, int(monitor_height) - eff_panel)
    target_height = max(240, min(usable_height, int(round(usable_height * ratio))))
    if eff_mode == "half":
        half_width = max(320, int(round(eff_width * 0.5)))
        target_x = int(monitor_x) + (eff_width - half_width)
        target_w = half_width
    else:
        target_x = int(monitor_x)
        target_w = eff_width
    return DropdownGeometry(
        x=target_x,
        y=int(monitor_y) + eff_panel,
        width=target_w,
        height=target_height,
        height_ratio=ratio,
        corner_radius_px=0,
        bottom_hairline_px=1,
        geometry_mode=eff_mode,
    )


def normalize_focus_target(focus_target: str | None) -> str:
    """Normalize a D-Bus focus target into a known canonical key or targeted AP-/AK- item."""
    raw = str(focus_target or "").strip()
    if not raw:
        return "chat"
    if raw.startswith(("approval:", "ask:", "item:")):
        prefix, item_id = raw.split(":", 1)
        clean_id = item_id.strip()
        if clean_id and all(ch.isalnum() or ch in "-_" for ch in clean_id):
            return f"{prefix.lower()}:{clean_id}"
    if raw.startswith(("AP-", "AK-")) and all(ch.isalnum() or ch in "-_" for ch in raw):
        return f"approval:{raw}" if raw.startswith("AP-") else f"ask:{raw}"
    norm = raw.lower().replace("-", "_")
    if norm in FOCUS_TARGET_TO_NEXT:
        return norm or "chat"
    return "chat"


def build_dropdown_next_path(focus_target: str | None = None) -> str:
    """Return canonical ``/ui#/chat?surface=console...`` path for *focus_target*."""
    key = normalize_focus_target(focus_target)
    if key.startswith("approval:"):
        item_id = key.split(":", 1)[1]
        return f"/ui#/chat?surface=console&focus=inbox&item={item_id}"
    if key.startswith("ask:"):
        item_id = key.split(":", 1)[1]
        return f"/ui#/chat?surface=console&focus=questions&item={item_id}"
    if key.startswith("item:"):
        item_id = key.split(":", 1)[1]
        return f"/ui#/chat?surface=console&focus=inbox&item={item_id}"
    return FOCUS_TARGET_TO_NEXT.get(key, DEFAULT_DROPDOWN_NEXT)


def build_focus_dispatch_js(focus_target: str | None = None) -> str:
    """Return safe, zero-token JS snippet to focus an already-loaded Unified Chat SPA."""
    target = normalize_focus_target(focus_target)
    next_path = build_dropdown_next_path(target)
    hash_part = next_path.split("#", 1)[1] if "#" in next_path else "/chat?surface=console"
    target_json = json.dumps(target)
    hash_json = json.dumps(f"#{hash_part}")
    return (
        f"(() => {{"
        f" if (window.location.hash !== {hash_json}) {{ window.location.hash = {hash_json}; }}"
        f" window.dispatchEvent(new CustomEvent('mypai:console-focus', "
        f"{{ detail: {{ target: {target_json} }} }}));"
        f"}})()"
    )


def normalize_color_scheme(raw: Any, default: ColorSchemePref = "system") -> ColorSchemePref:
    """Normalize color-scheme preference to ``system``, ``light``, or ``dark``."""
    val = str(raw or "").strip().lower()
    if val == "light":
        return "light"
    if val == "dark":
        return "dark"
    if val == "system":
        return "system"
    return default


def normalize_font_scale(raw: Any, default: int = DEFAULT_FONT_SCALE) -> int:
    """Snap and clamp text zoom percentage to 80..140 in 5% steps."""
    try:
        num = float(raw)
    except (TypeError, ValueError):
        return default
    if num != num:  # NaN
        return default
    snapped = round(num / FONT_SCALE_STEP) * FONT_SCALE_STEP
    return max(MIN_FONT_SCALE, min(MAX_FONT_SCALE, int(snapped)))


@dataclass(frozen=True)
class ConsolePrefs:
    """Non-secret, non-PII persistent UI preferences for the ephemeral Console WebView."""

    console_mode: ConsoleGeometryMode = DEFAULT_DROPDOWN_GEOMETRY_MODE
    color_scheme: ColorSchemePref = "system"
    font_scale: int = DEFAULT_FONT_SCALE
    focus_halo: bool = True
    default_audio_player: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "console_mode": self.console_mode,
            "color_scheme": self.color_scheme,
            "font_scale": self.font_scale,
            "focus_halo": self.focus_halo,
        }
        if self.default_audio_player:
            out["default_audio_player"] = self.default_audio_player
        return out


def default_console_prefs_path(*, env: Mapping[str, str] | None = None) -> Path:
    """Return host XDG config path for non-PII Console UI preferences."""
    source = env if env is not None else os.environ
    xdg = (source.get("XDG_CONFIG_HOME") or "").strip()
    base = Path(xdg) if xdg else (Path.home() / ".config")
    return base / "mypai" / "console-prefs.json"


def load_console_prefs(path: Path) -> ConsolePrefs:
    """Load and validate Console UI preferences from *path*, falling back cleanly to defaults."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return ConsolePrefs()
    if not isinstance(raw, Mapping):
        return ConsolePrefs()
    raw_halo = raw.get("focus_halo", True)
    if isinstance(raw_halo, bool):
        focus_halo = raw_halo
    elif isinstance(raw_halo, str):
        focus_halo = raw_halo.strip().lower() not in ("0", "false", "off", "no")
    else:
        focus_halo = bool(raw_halo)
    raw_player = raw.get("default_audio_player", "")
    default_player = (
        raw_player.strip()
        if isinstance(raw_player, str) and "\x00" not in raw_player and "\n" not in raw_player
        else ""
    )
    return ConsolePrefs(
        console_mode=normalize_geometry_mode(raw.get("console_mode")),
        color_scheme=normalize_color_scheme(raw.get("color_scheme")),
        font_scale=normalize_font_scale(raw.get("font_scale")),
        focus_halo=focus_halo,
        default_audio_player=default_player,
    )


def save_console_prefs(prefs: ConsolePrefs, path: Path) -> None:
    """Atomically write validated non-PII Console UI preferences to *path*."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
        tmp.write_text(
            json.dumps(prefs.to_dict(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception as exc:
        log.warning("Failed to persist Console prefs to %s: %s", path, exc)


def build_console_prefs_bootstrap_js(prefs: ConsolePrefs) -> str:
    """Build a zero-token DOCUMENT_START JS snippet seeding ephemeral localStorage with saved UI prefs."""
    items = {
        "mypai-console-mode": prefs.console_mode,
        "mypai-color-scheme": prefs.color_scheme,
        "mypai-font-scale": str(prefs.font_scale),
        "mypai-focus-halo": "on" if prefs.focus_halo else "off",
    }
    payload_json = json.dumps(items)
    return (
        f"(() => {{"
        f" try {{"
        f" const p = {payload_json};"
        f" for (const [k, v] of Object.entries(p)) {{ window.localStorage.setItem(k, v); }}"
        f" }} catch (_) {{}}"
        f"}})()"
    )


def build_geometry_mode_dispatch_js(mode: ConsoleGeometryMode) -> str:
    """Return safe, zero-token JS snippet notifying the SPA of Half (50%) <-> Full (100%) change."""
    eff_mode = normalize_geometry_mode(mode)
    mode_json = json.dumps(eff_mode)
    return (
        f"(() => {{"
        f" window.dispatchEvent(new CustomEvent('mypai:geometry-mode', "
        f"{{ detail: {{ mode: {mode_json} }} }}));"
        f"}})()"
    )


def _canonical_origin(url: str) -> tuple[str, str, int] | None:
    """Return ``(scheme, hostname, port)`` for a validated URL without userinfo."""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, host, port


def is_allowed_loopback_url(url: str, *, gateway_url: str = DEFAULT_GATEWAY_URL) -> bool:
    """Return True iff *url* matches the exact loopback gateway origin (e.g. ``http://127.0.0.1:22085/*``)."""
    gw_origin = _canonical_origin(gateway_url)
    if gw_origin is None or gw_origin[1] not in ("127.0.0.1", "::1"):
        return False
    target_origin = _canonical_origin(url)
    if target_origin is None:
        return False
    return target_origin == gw_origin


def decide_navigation_action(
    url: str,
    *,
    gateway_url: str = DEFAULT_GATEWAY_URL,
) -> NavigationDecision:
    """Enforce strict loopback-only WebView navigation policy.

    - Matching loopback gateway origin (``http://127.0.0.1:22085/*``): ``"allow"``
    - External ``http://`` or ``https://`` URLs: ``"open_external"`` (delegate to ``xdg-open``)
    - Anything else (``file://``, ``javascript:``, ``data:``, etc.): ``"block"``
    """
    cleaned = str(url or "").strip()
    if not cleaned:
        return "block"
    if is_allowed_loopback_url(cleaned, gateway_url=gateway_url):
        return "allow"
    origin = _canonical_origin(cleaned)
    if origin is not None and origin[0] in ("http", "https"):
        return "open_external"
    return "block"


def should_grant_permission(
    origin_url: str,
    permission_kind: str,
    *,
    is_audio: bool = False,
    is_video: bool = False,
    gateway_url: str = DEFAULT_GATEWAY_URL,
) -> bool:
    """Auto-grant microphone permission strictly for audio-only requests from loopback gateway."""
    if not is_allowed_loopback_url(origin_url, gateway_url=gateway_url):
        return False
    norm_kind = str(permission_kind or "").strip().lower()
    if norm_kind == "microphone":
        return not is_video
    if norm_kind == "user_media":
        return bool(is_audio) and not bool(is_video)
    return False


def open_browser_ui(
    next_path: str = "/ui",
    *,
    gateway_url: str = DEFAULT_GATEWAY_URL,
    bridge_socket: Path | None = None,
    external_opener: Callable[[str], Any] | None = None,
    timeout: float = 5.0,
) -> bool:
    """Open the MyPAI Control Plane WebUI in the host browser (replaces retired ``mypai-ui-open``).

    When host ``desktop-bridge.sock`` is present, posts ``{"next": safe_next}`` to
    ``POST /v1/ui/open`` so the browser opens pre-authenticated via a 30s single-use ticket.
    Falls back cleanly to opening ``{gateway_url}/ui/login`` via ``xdg-open``.
    """
    raw_next = str(next_path or "/ui").strip() or "/ui"
    if raw_next.startswith("#"):
        raw_next = f"/ui{raw_next}"
    safe_next = sanitize_next_path(raw_next)
    sock = bridge_socket if bridge_socket is not None else default_desktop_bridge_socket()
    try:
        if sock.exists():
            transport = httpx.HTTPTransport(uds=str(sock))
            with httpx.Client(
                transport=transport,
                base_url="http://localhost",
                timeout=max(1.0, float(timeout)),
            ) as client:
                resp = client.post("/v1/ui/open", json={"next": safe_next})
                if 200 <= resp.status_code < 300:
                    return True
    except Exception as exc:
        log.debug("desktop-bridge /v1/ui/open unavailable (%s); falling back to browser login", exc)

    opener = external_opener or open_external_url
    fallback_url = f"{gateway_url.rstrip('/')}/ui/login"
    return bool(opener(fallback_url))


def open_external_url(url: str) -> bool:
    """Open an external ``http(s)://`` URL in the host browser via ``xdg-open``."""
    origin = _canonical_origin(url)
    if origin is None or origin[0] not in ("http", "https"):
        return False
    try:
        subprocess.Popen(
            ["xdg-open", url],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except Exception as exc:
        log.warning("Failed to delegate external URL via xdg-open: %s", exc)
        return False


class DropdownController:
    """Headless, GTK-free controller for ``mypai-console`` auth, policy, geometry, and D-Bus state."""

    def __init__(
        self,
        *,
        gateway_url: str = DEFAULT_GATEWAY_URL,
        token: str = "",
        height_ratio: float = DEFAULT_DROPDOWN_HEIGHT_RATIO,
        geometry_mode: ConsoleGeometryMode = DEFAULT_DROPDOWN_GEOMETRY_MODE,
        http_client: httpx.Client | None = None,
        external_opener: Callable[[str], Any] | None = None,
        clock: Callable[[], float] | None = None,
        remint_cooldown_seconds: float = DEFAULT_REMINT_COOLDOWN_SECONDS,
        max_consecutive_remints: int = DEFAULT_MAX_CONSECUTIVE_REMINTS,
        timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
        prefs_path: Path | None = None,
        initial_prefs: ConsolePrefs | None = None,
        on_show: Callable[[str], None] | None = None,
        on_hide: Callable[[], None] | None = None,
        on_navigate: Callable[[str], None] | None = None,
        on_visibility_changed: Callable[[bool], None] | None = None,
        on_geometry_mode_changed: Callable[[ConsoleGeometryMode], None] | None = None,
        on_prefs_changed: Callable[[ConsolePrefs], None] | None = None,
    ) -> None:
        self._gateway_url = gateway_url.rstrip("/")
        self._token = token.strip()
        self._height_ratio = clamp_height_ratio(height_ratio)
        self._prefs_path: Path | None = prefs_path
        loaded_prefs = (
            initial_prefs
            if initial_prefs is not None
            else (load_console_prefs(prefs_path) if prefs_path is not None else ConsolePrefs())
        )
        eff_mode = normalize_geometry_mode(geometry_mode)
        self._geometry_mode: ConsoleGeometryMode = eff_mode
        self._prefs: ConsolePrefs = ConsolePrefs(
            console_mode=eff_mode,
            color_scheme=loaded_prefs.color_scheme,
            font_scale=loaded_prefs.font_scale,
            focus_halo=loaded_prefs.focus_halo,
            default_audio_player=loaded_prefs.default_audio_player,
        )
        self._timeout = max(1.0, float(timeout))
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            base_url=self._gateway_url,
            timeout=self._timeout,
        )
        self._external_opener = external_opener or open_external_url
        self._clock = clock or time.monotonic
        self._remint_cooldown_seconds = max(0.0, float(remint_cooldown_seconds))
        self._max_consecutive_remints = max(1, int(max_consecutive_remints))

        self._on_show = on_show
        self._on_hide = on_hide
        self._on_navigate = on_navigate
        self._on_visibility_changed = on_visibility_changed
        self._on_geometry_mode_changed = on_geometry_mode_changed
        self._on_prefs_changed = on_prefs_changed

        self._visible: bool = False
        self._focus_target: str = "chat"
        self._authenticated: bool = False
        self._last_remint_at: float = -1e9
        self._consecutive_remints: int = 0

    @property
    def gateway_url(self) -> str:
        return self._gateway_url

    @property
    def visible(self) -> bool:
        return self._visible

    @property
    def height_ratio(self) -> float:
        return self._height_ratio

    @property
    def geometry_mode(self) -> ConsoleGeometryMode:
        return self._geometry_mode

    @property
    def prefs(self) -> ConsolePrefs:
        return self._prefs

    @property
    def focus_target(self) -> str:
        return self._focus_target

    @property
    def authenticated(self) -> bool:
        return self._authenticated

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def set_ui_hooks(
        self,
        *,
        on_show: Callable[[str], None] | None = None,
        on_hide: Callable[[], None] | None = None,
        on_navigate: Callable[[str], None] | None = None,
        on_visibility_changed: Callable[[bool], None] | None = None,
        on_geometry_mode_changed: Callable[[ConsoleGeometryMode], None] | None = None,
        on_prefs_changed: Callable[[ConsolePrefs], None] | None = None,
    ) -> None:
        if on_show is not None:
            self._on_show = on_show
        if on_hide is not None:
            self._on_hide = on_hide
        if on_navigate is not None:
            self._on_navigate = on_navigate
        if on_visibility_changed is not None:
            self._on_visibility_changed = on_visibility_changed
        if on_geometry_mode_changed is not None:
            self._on_geometry_mode_changed = on_geometry_mode_changed
        if on_prefs_changed is not None:
            self._on_prefs_changed = on_prefs_changed

    def _persist_prefs(self) -> None:
        if self._prefs_path is not None:
            save_console_prefs(self._prefs, self._prefs_path)
        if self._on_prefs_changed is not None:
            with contextlib.suppress(Exception):
                self._on_prefs_changed(self._prefs)

    def update_prefs(self, patch: Mapping[str, Any]) -> ConsolePrefs:
        """Validate, apply, and atomically persist allowlisted Console UI preferences."""
        next_mode = self._prefs.console_mode
        if "console_mode" in patch:
            raw_mode = str(patch.get("console_mode") or "").strip().lower()
            if raw_mode in VALID_GEOMETRY_MODES:
                next_mode = "half" if raw_mode == "half" else "full"
        next_scheme = (
            normalize_color_scheme(patch.get("color_scheme"), self._prefs.color_scheme)
            if "color_scheme" in patch
            else self._prefs.color_scheme
        )
        next_scale = (
            normalize_font_scale(patch.get("font_scale"), self._prefs.font_scale)
            if "font_scale" in patch
            else self._prefs.font_scale
        )
        next_halo = self._prefs.focus_halo
        if "focus_halo" in patch:
            raw_halo = patch.get("focus_halo")
            if isinstance(raw_halo, bool):
                next_halo = raw_halo
            elif isinstance(raw_halo, str):
                next_halo = raw_halo.strip().lower() not in ("0", "false", "off", "no")
            else:
                next_halo = bool(raw_halo)

        next_player = self._prefs.default_audio_player
        if "default_audio_player" in patch:
            raw_player = patch.get("default_audio_player")
            if isinstance(raw_player, str):
                next_player = raw_player.strip()
            elif raw_player is None:
                next_player = ""

        updated = ConsolePrefs(
            console_mode=next_mode,
            color_scheme=next_scheme,
            font_scale=next_scale,
            focus_halo=next_halo,
            default_audio_player=next_player,
        )
        mode_changed = next_mode != self._geometry_mode
        prefs_changed = updated != self._prefs
        self._prefs = updated
        self._geometry_mode = next_mode
        if prefs_changed:
            self._persist_prefs()
        if mode_changed and self._on_geometry_mode_changed is not None:
            with contextlib.suppress(Exception):
                self._on_geometry_mode_changed(next_mode)
        return self._prefs

    def _mint_ticket_url(self, next_path: str) -> str:
        """Mint a single-use ``GET /ui/auth?ticket=...`` URL for *next_path*."""
        if not self._token:
            raise DropdownAuthError(
                "Missing MYPAI_TOKEN_DESKTOP_BRIDGE / MYPAI_GATEWAY_TOKEN for dropdown ticket mint"
            )
        try:
            resp = self._client.post(
                "/v1/ui/tickets",
                json={"next": next_path},
                headers={"Authorization": f"Bearer {self._token}"},
            )
        except Exception as exc:
            raise DropdownAuthError(f"POST /v1/ui/tickets failed: {exc}") from exc

        if resp.status_code >= 400:
            detail = resp.text[:240].strip()
            raise DropdownAuthError(
                f"POST /v1/ui/tickets returned HTTP {resp.status_code}: {detail}"
            )

        data = resp.json()
        if not isinstance(data, dict):
            raise DropdownAuthError("POST /v1/ui/tickets returned non-object JSON")
        raw_url = str(data.get("url") or "").strip()
        if not raw_url:
            ticket = str(data.get("ticket") or "").strip()
            if ticket:
                raw_url = f"{self._gateway_url}/ui/auth?ticket={ticket}"
        if not raw_url or not is_allowed_loopback_url(raw_url, gateway_url=self._gateway_url):
            raise DropdownAuthError(
                f"Gateway ticket mint returned non-loopback or empty URL: {raw_url!r}"
            )
        return raw_url

    def mint_launch_url(self, focus_target: str | None = None) -> str:
        """Request a single-use launch ticket from ``POST /v1/ui/tickets`` using ``token:desktop-bridge``.

        Returns a validated loopback ``GET /ui/auth?ticket=...`` URL. Never embeds any Bearer
        token into WebView JS/DOM or returns non-loopback URLs.
        """
        next_path = build_dropdown_next_path(focus_target or self._focus_target)
        return self._mint_ticket_url(next_path)

    def mint_launch_url_for_path(self, next_path: str) -> str:
        """Mint a single-use launch ticket for a sanitized ``/ui``, ``/dagu``, or ``/pulse`` path."""
        from mypai.gateway.ui_auth import sanitize_next_path

        return self._mint_ticket_url(sanitize_next_path(next_path))

    def mark_auth_succeeded(self) -> None:
        """Reset 401 re-mint backoff once an authenticated loopback UI response succeeds."""
        self._authenticated = True
        self._consecutive_remints = 0

    def handle_http_status(self, url: str, status_code: int) -> str | None:
        """Silently re-mint a fresh single-use ticket when the gateway returns HTTP 401.

        Returns the new ``/ui/auth?ticket=...`` URL to load (and invokes ``on_navigate``)
        or ``None`` if ignored / rate-limited.
        """
        if not is_allowed_loopback_url(url, gateway_url=self._gateway_url):
            return None
        if 200 <= int(status_code) < 300:
            if "/ui/auth" not in url and "/ui/login" not in url:
                self.mark_auth_succeeded()
            return None
        if int(status_code) != 401:
            return None
        return self.remint_after_unauthorized()

    def handle_login_redirect(self, url: str) -> str | None:
        """Handle a redirect to ``/ui/login`` (expired ephemeral cookie) by silent ticket re-mint."""
        if not is_allowed_loopback_url(url, gateway_url=self._gateway_url):
            return None
        parsed = urlparse(url)
        if parsed.path.rstrip("/") != "/ui/login":
            return None
        return self.remint_after_unauthorized()

    def remint_after_unauthorized(self) -> str | None:
        """Rate-limited single-use ticket re-mint on 401 / session expiry."""
        now = self._clock()
        if self._consecutive_remints >= self._max_consecutive_remints:
            log.warning(
                "Skipping silent ticket re-mint after %d consecutive 401 responses",
                self._consecutive_remints,
            )
            return None
        if (now - self._last_remint_at) < self._remint_cooldown_seconds:
            return None
        self._authenticated = False
        self._last_remint_at = now
        self._consecutive_remints += 1
        try:
            url = self.mint_launch_url(self._focus_target)
        except DropdownAuthError as exc:
            log.warning("Silent dropdown ticket re-mint failed: %s", exc)
            return None
        if self._on_navigate is not None:
            self._on_navigate(url)
        return url

    def handle_navigation(self, url: str) -> NavigationDecision:
        """Apply strict loopback navigation policy, opening external http(s) links via xdg-open."""
        decision = decide_navigation_action(url, gateway_url=self._gateway_url)
        if decision == "open_external":
            opened = self._external_opener(url)
            if opened is not False and self._visible:
                self.hide()
        return decision

    def handle_new_window(self, url: str) -> bool:
        """Open a ``target="_blank"`` / ``window.open`` / ``open_full`` URL in the host browser and hide Console.

        For cookie-gated loopback gateway routes (``/ui``, ``/dagu``, ``/pulse``), attempts to
        mint a single-use launch ticket so the external browser opens already authenticated.
        """
        cleaned = str(url or "").strip()
        origin = _canonical_origin(cleaned)
        if origin is None or origin[0] not in ("http", "https"):
            return False

        target_url = cleaned
        if is_allowed_loopback_url(cleaned, gateway_url=self._gateway_url) and self._token:
            parsed = urlparse(cleaned)
            path = parsed.path or "/ui"
            if (
                path in ("/ui", "/dagu", "/pulse") or path.startswith(("/ui/", "/dagu/", "/pulse/"))
            ) and not path.startswith(("/ui/auth", "/ui/login")):
                rel = path
                if parsed.query:
                    rel = f"{rel}?{parsed.query}"
                if parsed.fragment:
                    rel = f"{rel}#{parsed.fragment}"
                with contextlib.suppress(DropdownAuthError):
                    target_url = self.mint_launch_url_for_path(rel)

        opened = self._external_opener(target_url)
        if opened is False:
            return False
        if self._visible:
            self.hide()
        return True

    def handle_permission_request(
        self,
        origin_url: str,
        permission_kind: str,
        *,
        is_audio: bool = False,
        is_video: bool = False,
    ) -> bool:
        """Apply strict loopback microphone-only permission auto-grant policy."""
        return should_grant_permission(
            origin_url,
            permission_kind,
            is_audio=is_audio,
            is_video=is_video,
            gateway_url=self._gateway_url,
        )

    def _emit_visibility(self, visible: bool) -> None:
        if self._on_visibility_changed is not None:
            with contextlib.suppress(Exception):
                self._on_visibility_changed(visible)

    def show(self, focus_target: str = "") -> bool:
        """Show the preloaded dropdown window and focus *focus_target*."""
        target = normalize_focus_target(focus_target)
        self._focus_target = target
        was_visible = self._visible
        self._visible = True
        if self._on_show is not None:
            self._on_show(target)
        if not was_visible:
            self._emit_visibility(True)
        return True

    def hide(self) -> bool:
        """Hide the preloaded dropdown window (never destroys WebView)."""
        was_visible = self._visible
        self._visible = False
        if self._on_hide is not None:
            self._on_hide()
        if was_visible:
            self._emit_visibility(False)
        return False

    def toggle(self) -> bool:
        """Toggle dropdown visibility (<30ms show/hide)."""
        if self._visible:
            return self.hide()
        return self.show("chat")

    def show_wish_modal(self) -> bool:
        """Open dropdown focused directly on the Capture UI Wish modal."""
        return self.show("wish")

    def show_voice_live(self) -> bool:
        """Open dropdown focused directly on the inline Live Voice / Audio Dock."""
        return self.show("voice_live")

    def focus_console(self, focus_target: str = "") -> bool:
        """Show and focus the Console on *focus_target*."""
        return self.show(focus_target)

    def set_geometry_mode(self, mode: str) -> ConsoleGeometryMode:
        """Switch Console geometry between right-docked 50% (``half``) and 100% (``full``)."""
        norm = str(mode or "").strip().lower()
        if norm not in VALID_GEOMETRY_MODES:
            raise DropdownError(f"Invalid geometry mode {mode!r}; expected 'half' or 'full'")
        typed_mode: ConsoleGeometryMode = "half" if norm == "half" else "full"
        changed = typed_mode != self._geometry_mode
        self._geometry_mode = typed_mode
        if self._prefs.console_mode != typed_mode:
            self._prefs = ConsolePrefs(
                console_mode=typed_mode,
                color_scheme=self._prefs.color_scheme,
                font_scale=self._prefs.font_scale,
                focus_halo=self._prefs.focus_halo,
                default_audio_player=self._prefs.default_audio_player,
            )
            self._persist_prefs()
        if changed and self._on_geometry_mode_changed is not None:
            with contextlib.suppress(Exception):
                self._on_geometry_mode_changed(typed_mode)
        return self._geometry_mode

    def toggle_half_full(self) -> ConsoleGeometryMode:
        """Toggle Console geometry between Half-GUI (50%) and Full-GUI (100%)."""
        next_mode: ConsoleGeometryMode = "full" if self._geometry_mode == "half" else "half"
        return self.set_geometry_mode(next_mode)

    def dispatch_dbus_method(self, method_name: str, params: tuple[Any, ...] = ()) -> bool | str:
        """Dispatch an ``org.mypai.Console`` D-Bus method call deterministically."""
        if method_name == "Toggle":
            return self.toggle()
        if method_name in ("Show", "FocusConsole"):
            target = str(params[0]) if params else ""
            return self.show(target)
        if method_name == "Hide":
            return self.hide()
        if method_name == "ShowWishModal":
            return self.show_wish_modal()
        if method_name == "ShowVoiceLive":
            return self.show_voice_live()
        if method_name == "ToggleHalfFull":
            return self.toggle_half_full()
        if method_name == "SetGeometryMode":
            mode = str(params[0]) if params else ""
            return self.set_geometry_mode(mode)
        raise DropdownError(f"Unknown D-Bus method: {method_name}")

    def get_dbus_property(self, prop_name: str) -> Any:
        """Read an ``org.mypai.Console`` D-Bus property value."""
        if prop_name == "Visible":
            return self._visible
        if prop_name == "HeightRatio":
            return self._height_ratio
        if prop_name == "FocusTarget":
            return self._focus_target
        if prop_name == "GeometryMode":
            return self._geometry_mode
        raise DropdownError(f"Unknown D-Bus property: {prop_name}")


async def send_dbus_command(
    method: str,
    *,
    focus_target: str = "",
    geometry_mode: str = "",
    bus: Any | None = None,
    timeout: float = 2.0,
) -> tuple[bool, Any]:
    """Send a D-Bus method call to a running ``org.mypai.Console`` daemon."""
    from dbus_fast import Message, MessageFlag, MessageType
    from dbus_fast.aio import MessageBus

    owns_bus = bus is None
    active_bus = bus
    try:
        if active_bus is None:
            active_bus = await asyncio.wait_for(MessageBus().connect(), timeout=timeout)
        if method in ("Show", "FocusConsole"):
            signature = "s"
            body: list[Any] = [focus_target]
        elif method == "SetGeometryMode":
            signature = "s"
            body = [geometry_mode]
        else:
            signature = ""
            body = []
        msg = Message(
            destination=DROPDOWN_DBUS_NAME,
            path=DROPDOWN_DBUS_PATH,
            interface=DROPDOWN_DBUS_INTERFACE,
            member=method,
            signature=signature,
            body=body,
            flags=MessageFlag.NO_AUTOSTART,
        )
        reply = await asyncio.wait_for(active_bus.call(msg), timeout=timeout)
        if getattr(reply, "message_type", None) != MessageType.METHOD_RETURN:
            err = str(getattr(reply, "error_name", "") or "D-Bus error")
            return False, err
        rep_body = getattr(reply, "body", None) or []
        return True, (rep_body[0] if rep_body else True)
    except Exception as exc:
        return False, str(exc)
    finally:
        if owns_bus and active_bus is not None and hasattr(active_bus, "disconnect"):
            with contextlib.suppress(Exception):
                active_bus.disconnect()


def run_dropdown_daemon(
    controller: DropdownController,
    *,
    start_visible: bool = False,
) -> int:
    """Run the persistent host GTK4 + WebKitGTK 6.0 preloaded Console daemon.

    Lazily imports ``gi`` (GTK 4.0, WebKit 6.0, Gdk 4.0, Gio 2.0, GLib 2.0) so
    headless imports and unit tests never require a display server.
    """
    ensure_host_dropdown_environment()

    gi: Any = importlib.import_module("gi")
    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    gi.require_version("Gio", "2.0")
    gi.require_version("GLib", "2.0")
    gi.require_version("WebKit", "6.0")

    Gtk: Any = importlib.import_module("gi.repository.Gtk")
    Gdk: Any = importlib.import_module("gi.repository.Gdk")
    Gio: Any = importlib.import_module("gi.repository.Gio")
    GLib: Any = importlib.import_module("gi.repository.GLib")
    WebKit: Any = importlib.import_module("gi.repository.WebKit")

    node_info = Gio.DBusNodeInfo.new_for_xml(DROPDOWN_DBUS_XML)
    iface_info = node_info.interfaces[0]

    class _DropdownApp(Gtk.Application):
        def __init__(self) -> None:
            super().__init__(
                application_id=DROPDOWN_APP_ID,
                flags=Gio.ApplicationFlags.FLAGS_NONE,
            )
            self._window: Any = None
            self._webview: Any = None
            self._ucm: Any = None
            self._dbus_conn: Any = None
            self._dbus_reg_id: int = 0
            self._bus_owner_id: int = 0
            self._loaded_initial: bool = False
            self._last_applied_mode: ConsoleGeometryMode | None = None
            self._preload_retry_idx: int = 0
            self._preload_retry_source_id: int = 0

        def _apply_css(self) -> None:
            display = Gdk.Display.get_default()
            if display is None:
                return
            provider = Gtk.CssProvider()
            provider.load_from_string(DROPDOWN_GTK_CSS)
            Gtk.StyleContext.add_provider_for_display(
                display,
                provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )

        def _apply_monitor_size(self, *, force: bool = False) -> None:
            if self._window is None:
                return
            if not force and self._last_applied_mode == controller.geometry_mode:
                # Let Mutter (mypai@mypai) own Half-GUI monitor & Left/Middle/Right geometry
                return
            display = Gdk.Display.get_default()
            if display is None:
                return
            monitors = display.get_monitors()
            if monitors is None or monitors.get_n_items() == 0:
                return
            mon = monitors.get_item(0)
            if mon is None:
                return
            rect = mon.get_geometry()
            geom = compute_dropdown_geometry(
                rect.x,
                rect.y,
                rect.width,
                rect.height,
                height_ratio=controller.height_ratio,
                geometry_mode=controller.geometry_mode,
            )
            self._last_applied_mode = controller.geometry_mode
            if controller.geometry_mode == "full" and controller.height_ratio >= 0.999:
                self._window.set_default_size(geom.width, geom.height)
                if hasattr(self._window, "maximize"):
                    self._window.maximize()
            else:
                if hasattr(self._window, "unmaximize"):
                    self._window.unmaximize()
                self._window.set_default_size(geom.width, geom.height)

        def _cancel_preload_retry(self) -> None:
            if self._preload_retry_source_id:
                with contextlib.suppress(Exception):
                    GLib.source_remove(self._preload_retry_source_id)
                self._preload_retry_source_id = 0

        def _load_authenticated_url(
            self, focus_target: str = "chat", *, load_fallback: bool = False
        ) -> bool:
            if self._webview is None:
                return False
            try:
                auth_url = controller.mint_launch_url(focus_target)
            except DropdownAuthError as exc:
                log.warning("Dropdown ticket mint failed: %s", exc)
                if load_fallback:
                    fallback = f"{controller.gateway_url}{build_dropdown_next_path(focus_target)}"
                    self._webview.load_uri(fallback)
                return False
            self._cancel_preload_retry()
            self._loaded_initial = True
            self._webview.load_uri(auth_url)
            return True

        def _schedule_preload_retry(self, focus_target: str = "chat") -> bool:
            if self._loaded_initial or self._preload_retry_source_id:
                return False
            if self._preload_retry_idx >= len(INITIAL_PRELOAD_RETRY_DELAYS_SECONDS):
                return False
            delay = INITIAL_PRELOAD_RETRY_DELAYS_SECONDS[self._preload_retry_idx]
            self._preload_retry_idx += 1

            def _retry_cb() -> bool:
                self._preload_retry_source_id = 0
                if self._loaded_initial:
                    return False
                if not self._load_authenticated_url(focus_target, load_fallback=False):
                    if not self._schedule_preload_retry(focus_target) and self._webview is not None:
                        fallback = (
                            f"{controller.gateway_url}{build_dropdown_next_path(focus_target)}"
                        )
                        self._webview.load_uri(fallback)
                return False

            if hasattr(GLib, "timeout_add_seconds"):
                self._preload_retry_source_id = int(GLib.timeout_add_seconds(delay, _retry_cb))
                return True
            return False

        def _dispatch_post_show_focus(self, focus_target: str) -> None:
            if self._webview is None:
                return
            js = build_focus_dispatch_js(focus_target)
            mode_js = build_geometry_mode_dispatch_js(controller.geometry_mode)
            if hasattr(self._webview, "grab_focus"):
                with contextlib.suppress(Exception):
                    self._webview.grab_focus()
            with contextlib.suppress(Exception):
                self._webview.evaluate_javascript(js, -1, None, None, None, None, None)
                self._webview.evaluate_javascript(mode_js, -1, None, None, None, None, None)

        def _on_ui_show(self, focus_target: str) -> None:
            if self._window is None:
                return
            self._apply_monitor_size(force=False)
            if not self._loaded_initial:
                if not self._load_authenticated_url(focus_target, load_fallback=True):
                    self._schedule_preload_retry(focus_target)
            self._window.set_visible(True)
            self._window.present()
            if self._loaded_initial and self._webview is not None:
                self._dispatch_post_show_focus(focus_target)
                # Re-assert WebView & composer focus once GTK4/Wayland finishes mapping
                if hasattr(GLib, "timeout_add"):

                    def _refocus_cb() -> bool:
                        if controller.visible:
                            self._dispatch_post_show_focus(focus_target)
                        return False

                    with contextlib.suppress(Exception):
                        GLib.timeout_add(60, _refocus_cb)

        def _on_ui_hide(self) -> None:
            if self._window is not None:
                self._window.set_visible(False)

        def _on_ui_navigate(self, url: str) -> None:
            if self._webview is not None:
                self._webview.load_uri(url)

        def _on_visibility_changed(self, visible: bool) -> None:
            if self._dbus_conn is None:
                return
            with contextlib.suppress(Exception):
                self._dbus_conn.emit_signal(
                    None,
                    DROPDOWN_DBUS_PATH,
                    DROPDOWN_DBUS_INTERFACE,
                    "VisibilityChanged",
                    GLib.Variant("(b)", (bool(visible),)),
                )

        def _sync_prefs_user_script(self, prefs: ConsolePrefs) -> None:
            if self._ucm is None:
                return
            js = build_console_prefs_bootstrap_js(prefs)
            with contextlib.suppress(Exception):
                if hasattr(self._ucm, "remove_all_scripts"):
                    self._ucm.remove_all_scripts()
                script = WebKit.UserScript(
                    js,
                    WebKit.UserContentInjectedFrames.TOP_FRAME,
                    WebKit.UserScriptInjectionTime.START,
                    None,
                    None,
                )
                self._ucm.add_script(script)

        def _on_geometry_mode_changed(self, mode: ConsoleGeometryMode) -> None:
            self._apply_monitor_size(force=True)
            self._sync_prefs_user_script(controller.prefs)
            if self._webview is not None:
                js = build_geometry_mode_dispatch_js(mode)
                with contextlib.suppress(Exception):
                    self._webview.evaluate_javascript(js, -1, None, None, None, None, None)
            if self._dbus_conn is None:
                return
            with contextlib.suppress(Exception):
                self._dbus_conn.emit_signal(
                    None,
                    DROPDOWN_DBUS_PATH,
                    DROPDOWN_DBUS_INTERFACE,
                    "GeometryModeChanged",
                    GLib.Variant("(s)", (str(mode),)),
                )

        def _on_decide_policy(
            self,
            _webview: Any,
            decision: Any,
            decision_type: Any,
        ) -> bool:
            if decision_type == WebKit.PolicyDecisionType.NEW_WINDOW_ACTION:
                action = decision.get_navigation_action()
                req = action.get_request() if action is not None else None
                uri = str(req.get_uri() or "") if req is not None else ""
                if uri and uri != "about:blank":
                    controller.handle_new_window(uri)
                decision.ignore()
                return True

            if decision_type == WebKit.PolicyDecisionType.NAVIGATION_ACTION:
                action = decision.get_navigation_action()
                req = action.get_request() if action is not None else None
                uri = str(req.get_uri() or "") if req is not None else ""
                if not uri or uri == "about:blank":
                    decision.use()
                    return True
                policy = controller.handle_navigation(uri)
                if policy == "allow":
                    if controller.handle_login_redirect(uri) is not None:
                        decision.ignore()
                        return True
                    decision.use()
                else:
                    decision.ignore()
                return True

            if decision_type == WebKit.PolicyDecisionType.RESPONSE:
                resp = decision.get_response()
                if resp is not None:
                    uri = str(resp.get_uri() or "")
                    status = int(resp.get_status_code())
                    if controller.handle_http_status(uri, status) is not None:
                        decision.ignore()
                        return True
                decision.use()
                return True
            return False

        def _on_create_webview(self, _webview: Any, navigation_action: Any) -> Any:
            req = (
                navigation_action.get_request()
                if navigation_action is not None and hasattr(navigation_action, "get_request")
                else None
            )
            uri = str(req.get_uri() or "") if req is not None else ""
            if uri and uri != "about:blank":
                controller.handle_new_window(uri)
            return None

        def _on_permission_request(self, webview: Any, request: Any) -> bool:
            origin_url = str(webview.get_uri() or "")
            is_user_media = isinstance(request, WebKit.UserMediaPermissionRequest)
            if is_user_media:
                is_audio = bool(request.is_for_audio_device())
                is_video = bool(request.is_for_video_device())
                if controller.handle_permission_request(
                    origin_url,
                    "user_media",
                    is_audio=is_audio,
                    is_video=is_video,
                ):
                    request.allow()
                else:
                    request.deny()
                return True
            request.deny()
            return True

        def _on_script_message(self, _manager: Any, js_value: Any) -> None:
            raw = ""
            with contextlib.suppress(Exception):
                raw = str(js_value.to_json(0) or "")
            try:
                payload = json.loads(raw) if raw else {}
            except ValueError:
                payload = {}
            action = str(payload.get("action") or "").strip().lower()
            if action == "hide":
                controller.hide()
            elif action == "toggle_half_full":
                controller.toggle_half_full()
            elif action == "set_geometry_mode":
                with contextlib.suppress(DropdownError):
                    controller.set_geometry_mode(str(payload.get("mode") or ""))
            elif action == "open_full":
                controller.handle_new_window(
                    resolve_open_full_url(
                        payload.get("route"),
                        gateway_url=controller.gateway_url,
                    )
                )
            elif action == "open_external":
                raw_url = str(payload.get("url") or "").strip()
                if raw_url:
                    controller.handle_new_window(raw_url)
            elif action == "save_prefs":
                controller.update_prefs(payload)

        def _on_dbus_method_call(
            self,
            _conn: Any,
            _sender: str,
            _path: str,
            _iface: str,
            method_name: str,
            parameters: Any,
            invocation: Any,
        ) -> None:
            try:
                unpacked = parameters.unpack() if parameters is not None else ()
                result = controller.dispatch_dbus_method(method_name, tuple(unpacked))
                if method_name in ("ToggleHalfFull", "SetGeometryMode"):
                    invocation.return_value(GLib.Variant("(s)", (str(result),)))
                else:
                    invocation.return_value(GLib.Variant("(b)", (bool(result),)))
            except Exception as exc:
                invocation.return_dbus_error(f"{DROPDOWN_DBUS_INTERFACE}.Error", str(exc))

        def _on_dbus_get_property(
            self,
            _conn: Any,
            _sender: str,
            _path: str,
            _iface: str,
            prop_name: str,
        ) -> Any:
            val = controller.get_dbus_property(prop_name)
            if prop_name == "Visible":
                return GLib.Variant("b", bool(val))
            if prop_name == "HeightRatio":
                return GLib.Variant("d", float(val))
            return GLib.Variant("s", str(val))

        def _register_dbus(self) -> None:
            def _on_bus_acquired(conn: Any, _name: str) -> None:
                self._dbus_conn = conn
                self._dbus_reg_id = conn.register_object(
                    DROPDOWN_DBUS_PATH,
                    iface_info,
                    self._on_dbus_method_call,
                    self._on_dbus_get_property,
                    None,
                )

            self._bus_owner_id = Gio.bus_own_name(
                Gio.BusType.SESSION,
                DROPDOWN_DBUS_NAME,
                Gio.BusNameOwnerFlags.REPLACE,
                _on_bus_acquired,
                None,
                None,
            )

        def do_activate(self) -> None:
            if self._window is not None:
                controller.toggle()
                return

            self.hold()
            self._apply_css()

            # Strictly ephemeral network session: zero cookies or cache ever touch disk
            network_session = WebKit.NetworkSession.new_ephemeral()
            ucm = WebKit.UserContentManager()
            self._ucm = ucm
            with contextlib.suppress(Exception):
                ucm.register_script_message_handler("mypaiConsole")
                ucm.connect("script-message-received::mypaiConsole", self._on_script_message)
            self._sync_prefs_user_script(controller.prefs)

            webview = WebKit.WebView(
                network_session=network_session,
                user_content_manager=ucm,
            )
            settings = webview.get_settings()
            with contextlib.suppress(Exception):
                settings.set_enable_media_stream(True)
                settings.set_enable_webaudio(True)
                settings.set_enable_developer_extras(False)
                settings.set_enable_write_console_messages_to_stdout(False)

            webview.connect("decide-policy", self._on_decide_policy)
            webview.connect("create", self._on_create_webview)
            webview.connect("permission-request", self._on_permission_request)

            with contextlib.suppress(Exception):
                Gtk.Window.set_default_icon_name("mypai")

            window = Gtk.ApplicationWindow(application=self)
            window.set_title("MyPAI Console")
            with contextlib.suppress(Exception):
                window.set_icon_name("mypai")
            window.set_decorated(False)
            window.add_css_class("mypai-console-window")
            window.set_child(webview)

            def _on_close_request(_win: Any) -> bool:
                controller.hide()
                return True

            window.connect("close-request", _on_close_request)

            self._window = window
            self._webview = webview
            self._apply_monitor_size()

            controller.set_ui_hooks(
                on_show=self._on_ui_show,
                on_hide=self._on_ui_hide,
                on_navigate=self._on_ui_navigate,
                on_visibility_changed=self._on_visibility_changed,
                on_geometry_mode_changed=self._on_geometry_mode_changed,
                on_prefs_changed=self._sync_prefs_user_script,
            )
            self._register_dbus()

            # Preload Unified Chat immediately in background so first toggle is <30ms;
            # if Gateway is still binding :22085 during mypai.target restart, retry cleanly.
            if not self._load_authenticated_url("chat", load_fallback=False):
                self._schedule_preload_retry("chat")
            if start_visible:
                controller.show("chat")
            else:
                window.set_visible(False)

        def do_shutdown(self) -> None:
            self._cancel_preload_retry()
            if self._dbus_conn is not None and self._dbus_reg_id:
                with contextlib.suppress(Exception):
                    self._dbus_conn.unregister_object(self._dbus_reg_id)
                self._dbus_reg_id = 0
            if self._bus_owner_id:
                with contextlib.suppress(Exception):
                    Gio.bus_unown_name(self._bus_owner_id)
                self._bus_owner_id = 0
            controller.close()
            Gtk.Application.do_shutdown(self)

    app = _DropdownApp()
    return int(app.run([]))


def build_arg_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for ``mypai-console``."""
    raw_ratio = os.environ.get("MYPAI_DROPDOWN_HEIGHT_RATIO", "").strip()
    try:
        default_ratio = (
            clamp_height_ratio(float(raw_ratio)) if raw_ratio else DEFAULT_DROPDOWN_HEIGHT_RATIO
        )
    except ValueError:
        default_ratio = DEFAULT_DROPDOWN_HEIGHT_RATIO

    parser = argparse.ArgumentParser(
        description=(
            "Preloaded GNOME 51 Console WebView daemon & D-Bus controller (org.mypai.Console)"
        )
    )
    parser.add_argument(
        "--gateway-url",
        default=os.environ.get("PRINCIPAL_GATEWAY_URL", DEFAULT_GATEWAY_URL),
        help=f"Loopback Principal Gateway base URL (default: {DEFAULT_GATEWAY_URL})",
    )
    parser.add_argument(
        "--height-ratio",
        type=float,
        default=default_ratio,
        help=f"Monitor height fraction 0.40..1.00 (default: {DEFAULT_DROPDOWN_HEIGHT_RATIO})",
    )
    parser.add_argument(
        "--geometry-mode",
        choices=("half", "full"),
        default=None,
        help=f"Override initial daemon geometry mode: half (50%%) or full (100%%) (default: saved prefs or {DEFAULT_DROPDOWN_GEOMETRY_MODE})",
    )
    parser.add_argument(
        "--start-visible",
        action="store_true",
        default=False,
        help="Show dropdown immediately when starting daemon (default: preloaded hidden)",
    )
    cmd_group = parser.add_mutually_exclusive_group()
    cmd_group.add_argument(
        "--daemon",
        action="store_true",
        help="Run persistent preloaded GTK4 + WebKitGTK 6.0 daemon (default when no action flag given)",
    )
    cmd_group.add_argument(
        "--toggle",
        action="store_true",
        help="Send org.mypai.Console.Toggle() over session D-Bus",
    )
    cmd_group.add_argument(
        "--toggle-mode",
        action="store_true",
        help="Send org.mypai.Console.ToggleHalfFull() over session D-Bus",
    )
    cmd_group.add_argument(
        "--mode",
        choices=("half", "full"),
        default=None,
        help="Send org.mypai.Console.SetGeometryMode(MODE) over session D-Bus",
    )
    cmd_group.add_argument(
        "--show",
        nargs="?",
        const="chat",
        default=None,
        metavar="TARGET",
        help="Send org.mypai.Console.Show(TARGET) over session D-Bus (chat|inbox|wish|voice_live|host)",
    )
    cmd_group.add_argument(
        "--hide",
        action="store_true",
        help="Send org.mypai.Console.Hide() over session D-Bus",
    )
    cmd_group.add_argument(
        "--wish",
        action="store_true",
        help="Send org.mypai.Console.ShowWishModal() over session D-Bus",
    )
    cmd_group.add_argument(
        "--voice-live",
        action="store_true",
        help="Send org.mypai.Console.ShowVoiceLive() over session D-Bus",
    )
    cmd_group.add_argument(
        "--open-browser",
        nargs="?",
        const="/ui",
        default=None,
        metavar="NEXT_PATH",
        help="Open Control Plane WebUI in host browser via single-use ticket (default: /ui)",
    )
    parser.add_argument("--log-level", default="INFO")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    try:
        ensure_host_dropdown_environment()
    except DropdownSandboxForbiddenError as exc:
        print(f"forbidden: {exc}", file=sys.stderr)
        return 3

    if args.toggle:
        ok, detail = asyncio.run(send_dbus_command("Toggle"))
        if not ok:
            print(f"error: {detail}", file=sys.stderr)
            return 1
        return 0
    if args.toggle_mode:
        ok, detail = asyncio.run(send_dbus_command("ToggleHalfFull"))
        if not ok:
            print(f"error: {detail}", file=sys.stderr)
            return 1
        return 0
    if args.mode is not None:
        ok, detail = asyncio.run(send_dbus_command("SetGeometryMode", geometry_mode=str(args.mode)))
        if not ok:
            print(f"error: {detail}", file=sys.stderr)
            return 1
        return 0
    if args.show is not None:
        ok, detail = asyncio.run(send_dbus_command("Show", focus_target=str(args.show)))
        if not ok:
            print(f"error: {detail}", file=sys.stderr)
            return 1
        return 0
    if args.hide:
        ok, detail = asyncio.run(send_dbus_command("Hide"))
        if not ok:
            print(f"error: {detail}", file=sys.stderr)
            return 1
        return 0
    if args.wish:
        ok, detail = asyncio.run(send_dbus_command("ShowWishModal"))
        if not ok:
            print(f"error: {detail}", file=sys.stderr)
            return 1
        return 0
    if args.voice_live:
        ok, detail = asyncio.run(send_dbus_command("ShowVoiceLive"))
        if not ok:
            print(f"error: {detail}", file=sys.stderr)
            return 1
        return 0
    if args.open_browser is not None:
        ok = open_browser_ui(
            str(args.open_browser or "/ui"),
            gateway_url=str(args.gateway_url),
        )
        return 0 if ok else 1

    token = resolve_dropdown_token(allow_kpxc_fallback=True)
    prefs_path = default_console_prefs_path()
    saved_prefs = load_console_prefs(prefs_path)
    env_mode = (os.environ.get("MYPAI_CONSOLE_MODE") or "").strip().lower()
    initial_mode = (
        normalize_geometry_mode(args.geometry_mode)
        if args.geometry_mode is not None
        else (
            normalize_geometry_mode(env_mode)
            if env_mode in VALID_GEOMETRY_MODES
            else saved_prefs.console_mode
        )
    )
    controller = DropdownController(
        gateway_url=str(args.gateway_url),
        token=token,
        height_ratio=float(args.height_ratio),
        geometry_mode=initial_mode,
        prefs_path=prefs_path,
        initial_prefs=saved_prefs,
    )
    return run_dropdown_daemon(controller, start_visible=bool(args.start_visible))


if __name__ == "__main__":
    raise SystemExit(main())
