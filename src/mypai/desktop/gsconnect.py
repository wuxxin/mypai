"""Read-only & event-driven GSConnect D-Bus collector and device/battery monitor for mypai-desktop-bridge.

Queries and monitors ``org.gnome.Shell.Extensions.GSConnect`` over the host
session D-Bus (strictly ``NO_AUTOSTART``, zero ``org.freedesktop.secrets`` access)
strictly for paired/reachable mobile devices, battery telemetry, and allowlisted
Quick Actions. Phone-call detection (``phone_call_active``) is owned exclusively
by the GNOME Shell 51 ``mypai@mypai`` extension via ``Main.messageTray`` and
ingested via ``report_shell_call_state()``.

Also provides a standalone declarative setup verification helper runnable via:
``python3 -m mypai.desktop.gsconnect --check``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from mypai.defaults import default_attachments_dir, default_syncthing_inbox_dir

log = logging.getLogger("mypai.desktop.gsconnect")

GSCONNECT_BUS_NAME = "org.gnome.Shell.Extensions.GSConnect"
GSCONNECT_OBJECT_PATH = "/org/gnome/Shell/Extensions/GSConnect"
GSCONNECT_DEVICE_INTERFACE = "org.gnome.Shell.Extensions.GSConnect.Device"
OBJECT_MANAGER_INTERFACE = "org.freedesktop.DBus.ObjectManager"
PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"
GTK_ACTIONS_INTERFACE = "org.gtk.Actions"
DBUS_BUS_NAME = "org.freedesktop.DBus"
DBUS_OBJECT_PATH = "/org/freedesktop/DBus"
DBUS_INTERFACE = "org.freedesktop.DBus"
GSCONNECT_EXTENSION_UUID = "gsconnect@andyholmes.github.io"
MPRIS_GSCONNECT_PREFIX = "org.mpris.MediaPlayer2.GSConnect."
MPRIS_OBJECT_PATH = "/org/mpris/MediaPlayer2"
MPRIS_PLAYER_INTERFACE = "org.mpris.MediaPlayer2.Player"
DEFAULT_GSCONNECT_TIMEOUT_SECONDS = 2.0
DEFAULT_GSCONNECT_FALLBACK_POLL_SECONDS = 30.0
MAX_SHARE_TEXT_CHARS = 4096

ALLOWED_GSCONNECT_ACTIONS: frozenset[str] = frozenset(
    {"ping", "ring", "share_url", "share_text", "share_file", "media_pause"}
)
_SAFE_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

CallState = Literal["idle", "ringing", "talking"]

GSCONNECT_MATCH_RULES: tuple[str, ...] = (
    f"type='signal',sender='{GSCONNECT_BUS_NAME}',interface='{PROPERTIES_INTERFACE}',member='PropertiesChanged'",
    f"type='signal',sender='{GSCONNECT_BUS_NAME}',interface='{OBJECT_MANAGER_INTERFACE}'",
    f"type='signal',sender='{GSCONNECT_BUS_NAME}',interface='{GTK_ACTIONS_INTERFACE}',member='Changed'",
    f"type='signal',sender='{DBUS_BUS_NAME}',interface='{DBUS_INTERFACE}',member='NameOwnerChanged',arg0='{GSCONNECT_BUS_NAME}'",
)

_SERVICE_ABSENT_ERRORS: frozenset[str] = frozenset(
    {
        "org.freedesktop.DBus.Error.ServiceUnknown",
        "org.freedesktop.DBus.Error.NameHasNoOwner",
        "org.freedesktop.DBus.Error.UnknownObject",
        "org.freedesktop.DBus.Error.UnknownMethod",
    }
)

__all__ = [
    "ALLOWED_GSCONNECT_ACTIONS",
    "CallState",
    "DEFAULT_GSCONNECT_FALLBACK_POLL_SECONDS",
    "DEFAULT_GSCONNECT_TIMEOUT_SECONDS",
    "GSCONNECT_BUS_NAME",
    "GSCONNECT_DEVICE_INTERFACE",
    "GSCONNECT_EXTENSION_UUID",
    "GSCONNECT_MATCH_RULES",
    "GSCONNECT_OBJECT_PATH",
    "GSConnectActionError",
    "GSConnectMonitor",
    "GTK_ACTIONS_INTERFACE",
    "MAX_SHARE_TEXT_CHARS",
    "MPRIS_GSCONNECT_PREFIX",
    "MPRIS_OBJECT_PATH",
    "MPRIS_PLAYER_INTERFACE",
    "MobileDeviceInfo",
    "MobilePresenceSnapshot",
    "OBJECT_MANAGER_INTERFACE",
    "PROPERTIES_INTERFACE",
    "activate_gsconnect_action",
    "check_gsconnect_setup",
    "collect_gsconnect_devices",
    "default_allowed_share_roots",
    "main",
    "parse_battery_action_state",
    "parse_managed_device",
    "resolve_allowed_share_file",
    "summarize_mobile_presence",
]


class GSConnectActionError(RuntimeError):
    """Structured error raised when a GSConnect Quick Action fails validation or execution."""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def default_allowed_share_roots(extra_roots: Sequence[Path] | None = None) -> tuple[Path, ...]:
    """Return canonical allowed root directories for GSConnect ``share_file`` actions."""
    roots: list[Path] = [
        (Path.home() / "agent-shared").expanduser().resolve(),
        default_attachments_dir().expanduser().resolve(),
        default_syncthing_inbox_dir().expanduser().resolve(),
        (Path.home() / "device" / "inbox").expanduser().resolve(),
    ]
    if extra_roots:
        for root in extra_roots:
            roots.append(Path(root).expanduser().resolve())
    deduped: list[Path] = []
    for r in roots:
        if r not in deduped:
            deduped.append(r)
    return tuple(deduped)


def resolve_allowed_share_file(
    raw_path: str,
    *,
    allowed_roots: Sequence[Path] | None = None,
) -> Path:
    """Resolve a ``share_file`` path strictly inside allowed roots (rejects traversal/symlinks)."""
    cleaned = (raw_path or "").strip()
    if not cleaned or "\x00" in cleaned:
        raise GSConnectActionError("share_file requires a valid file_path", status_code=400)
    roots = tuple(
        Path(r).expanduser().resolve()
        for r in (allowed_roots if allowed_roots is not None else default_allowed_share_roots())
    )
    try:
        candidate = Path(cleaned).expanduser().resolve(strict=True)
    except OSError as exc:
        raise GSConnectActionError(
            f"share_file path not found: {cleaned}", status_code=404
        ) from exc
    if not candidate.is_file():
        raise GSConnectActionError(
            f"share_file target is not a regular file: {cleaned}", status_code=400
        )
    if not any(candidate.is_relative_to(root) for root in roots):
        raise GSConnectActionError(
            "share_file path is outside allowed share roots",
            status_code=403,
        )
    return candidate


def _validate_share_url(raw_url: str | None) -> str:
    cleaned = (raw_url or "").strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise GSConnectActionError(
            "share_url requires a valid http:// or https:// URL",
            status_code=400,
        )
    return cleaned


def _validate_share_text(raw_text: str | None) -> str:
    cleaned = (raw_text or "").strip()
    if not cleaned:
        raise GSConnectActionError("share_text requires non-empty text", status_code=400)
    if len(cleaned) > MAX_SHARE_TEXT_CHARS:
        raise GSConnectActionError(
            f"share_text exceeds maximum length of {MAX_SHARE_TEXT_CHARS} characters",
            status_code=400,
        )
    return cleaned


async def _activate_media_pause(
    bus: Any,
    *,
    device_name: str | None,
    timeout: float,
) -> dict[str, Any]:
    """Pause active GSConnect MPRIS phone media players over host session D-Bus."""
    from dbus_fast import Message, MessageFlag, MessageType

    list_msg = Message(
        destination=DBUS_BUS_NAME,
        path=DBUS_OBJECT_PATH,
        interface=DBUS_INTERFACE,
        member="ListNames",
        flags=MessageFlag.NO_AUTOSTART,
    )
    reply = await asyncio.wait_for(bus.call(list_msg), timeout=timeout)
    if getattr(reply, "message_type", None) != MessageType.METHOD_RETURN:
        err_name, detail = _reply_error_detail(reply)
        raise GSConnectActionError(
            f"D-Bus ListNames failed ({err_name or detail})",
            status_code=503,
        )

    body = getattr(reply, "body", None) or []
    raw_names = body[0] if body and isinstance(body[0], (list, tuple)) else []
    gs_players = [
        str(name)
        for name in raw_names
        if isinstance(name, str) and name.startswith(MPRIS_GSCONNECT_PREFIX)
    ]

    if device_name:
        norm_prefix = re.sub(r"\W+", "", device_name).lower()
        if norm_prefix:
            filtered = [
                n
                for n in gs_players
                if n[len(MPRIS_GSCONNECT_PREFIX) :].lower().startswith(norm_prefix)
            ]
            if filtered:
                gs_players = filtered

    paused: list[str] = []
    for player_bus in gs_players:
        pause_msg = Message(
            destination=player_bus,
            path=MPRIS_OBJECT_PATH,
            interface=MPRIS_PLAYER_INTERFACE,
            member="Pause",
            flags=MessageFlag.NO_AUTOSTART,
        )
        p_reply = await asyncio.wait_for(bus.call(pause_msg), timeout=timeout)
        if getattr(p_reply, "message_type", None) == MessageType.METHOD_RETURN:
            paused.append(player_bus)

    if not gs_players:
        return {"ok": True, "paused_count": 0, "detail": "No active GSConnect media players"}
    return {
        "ok": True,
        "paused_count": len(paused),
        "detail": f"Paused {len(paused)}/{len(gs_players)} GSConnect media player(s)",
    }


async def activate_gsconnect_action(
    device_id: str,
    *,
    action: str,
    url: str | None = None,
    text: str | None = None,
    file_path: str | None = None,
    allowed_share_roots: Sequence[Path] | None = None,
    bus: Any | None = None,
    bus_factory: Callable[[], Awaitable[Any]] | None = None,
    timeout: float = DEFAULT_GSCONNECT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Execute a strictly allowlisted GSConnect Quick Action via ``org.gtk.Actions.Activate``.

    Allowlist: ``ping``, ``ring``, ``share_url``, ``share_text``, ``share_file``, ``media_pause``.
    Rejects arbitrary D-Bus action names, non-HTTP(S) URLs, oversized text, path traversal,
    and files outside allowed share roots.
    """
    clean_action = (action or "").strip().lower()
    if clean_action not in ALLOWED_GSCONNECT_ACTIONS:
        raise GSConnectActionError(
            f"Action {action!r} is not in the GSConnect allowlist",
            status_code=400,
        )

    clean_dev_id = (device_id or "").strip()
    is_broadcast_pause = clean_action == "media_pause" and clean_dev_id in ("all", "*")
    if not is_broadcast_pause and not _SAFE_DEVICE_ID_RE.fullmatch(clean_dev_id):
        raise GSConnectActionError(f"Invalid device_id: {device_id!r}", status_code=400)

    # Validate payload strictly BEFORE touching D-Bus
    validated_url: str | None = None
    validated_text: str | None = None
    validated_file: Path | None = None
    if clean_action == "share_url":
        validated_url = _validate_share_url(url)
    elif clean_action == "share_text":
        validated_text = _validate_share_text(text)
    elif clean_action == "share_file":
        validated_file = resolve_allowed_share_file(
            file_path or "",
            allowed_roots=allowed_share_roots,
        )

    try:
        from dbus_fast import Message, MessageFlag, MessageType, Variant
    except Exception as exc:
        raise GSConnectActionError(f"dbus_fast unavailable: {exc}", status_code=503) from exc

    eff_timeout = max(0.2, float(timeout))
    active_bus = bus
    owns_bus = False
    try:
        if active_bus is None:
            factory = bus_factory or _connect_session_bus
            active_bus = await asyncio.wait_for(factory(), timeout=eff_timeout)
            owns_bus = True

        if is_broadcast_pause:
            pause_res = await _activate_media_pause(
                active_bus, device_name=None, timeout=eff_timeout
            )
            return {
                "ok": True,
                "device_id": clean_dev_id,
                "action": clean_action,
                "detail": pause_res["detail"],
            }

        # Verify target device exists in GSConnect ManagedObjects (and obtain exact object path)
        devices_res = await collect_gsconnect_devices(
            bus=active_bus,
            timeout=eff_timeout,
            include_object_paths=True,
        )
        if not devices_res.get("available"):
            raise GSConnectActionError(
                str(devices_res.get("error") or "GSConnect service unavailable"),
                status_code=503,
            )

        matched: dict[str, Any] | None = None
        for dev in devices_res.get("devices") or []:
            if isinstance(dev, dict) and str(dev.get("id") or "") == clean_dev_id:
                matched = dev
                break
        if matched is None:
            raise GSConnectActionError(
                f"GSConnect device not found: {clean_dev_id}",
                status_code=404,
            )

        if clean_action == "media_pause":
            pause_res = await _activate_media_pause(
                active_bus,
                device_name=str(matched.get("name") or "") or None,
                timeout=eff_timeout,
            )
            return {
                "ok": True,
                "device_id": clean_dev_id,
                "action": clean_action,
                "detail": pause_res["detail"],
            }

        if not bool(matched.get("connected")):
            raise GSConnectActionError(
                f"GSConnect device {clean_dev_id} is not connected",
                status_code=409,
            )

        obj_path = str(
            matched.get("object_path") or f"{GSCONNECT_OBJECT_PATH}/Device/{clean_dev_id}"
        )
        if not obj_path.startswith(f"{GSCONNECT_OBJECT_PATH}/Device/"):
            raise GSConnectActionError("Invalid GSConnect device object path", status_code=400)

        # Map allowlisted verb strictly to GSConnect org.gtk.Actions name + GLib Variant parameter
        gtk_action: str
        params: list[Any]
        if clean_action == "ping":
            gtk_action = "ping"
            params = [Variant("s", "")]
        elif clean_action == "ring":
            gtk_action = "ring"
            params = []
        elif clean_action == "share_url":
            assert validated_url is not None
            gtk_action = "shareUri"
            params = [Variant("s", validated_url)]
        elif clean_action == "share_text":
            assert validated_text is not None
            gtk_action = "shareText"
            params = [Variant("s", validated_text)]
        else:
            # clean_action == "share_file"
            assert validated_file is not None
            gtk_action = "shareFile"
            params = [Variant("(sb)", [validated_file.as_uri(), False])]

        activate_msg = Message(
            destination=GSCONNECT_BUS_NAME,
            path=obj_path,
            interface=GTK_ACTIONS_INTERFACE,
            member="Activate",
            signature="sava{sv}",
            body=[gtk_action, params, {}],
            flags=MessageFlag.NO_AUTOSTART,
        )
        reply = await asyncio.wait_for(active_bus.call(activate_msg), timeout=eff_timeout)
        if getattr(reply, "message_type", None) != MessageType.METHOD_RETURN:
            err_name, detail = _reply_error_detail(reply)
            status = 503 if err_name in _SERVICE_ABSENT_ERRORS else 502
            raise GSConnectActionError(
                f"GSConnect action '{clean_action}' failed ({err_name or detail})",
                status_code=status,
            )

        return {
            "ok": True,
            "device_id": clean_dev_id,
            "action": clean_action,
            "detail": f"Dispatched {clean_action} to {matched.get('name') or clean_dev_id}",
        }
    except GSConnectActionError:
        raise
    except TimeoutError as exc:
        raise GSConnectActionError(
            f"GSConnect action '{clean_action}' timed out after {eff_timeout:.1f}s",
            status_code=504,
        ) from exc
    except Exception as exc:
        raise GSConnectActionError(
            f"GSConnect action '{clean_action}' failed: {exc}",
            status_code=503,
        ) from exc
    finally:
        if owns_bus and active_bus is not None:
            with contextlib.suppress(Exception):
                active_bus.disconnect()


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _unwrap_variant(value: Any) -> Any:
    """Recursively unwrap ``dbus_fast.Variant`` objects while tolerating plain Python values."""
    while hasattr(value, "signature") and hasattr(value, "value"):
        value = value.value
    return value


def _clean_optional_str(value: Any, *, max_len: int = 128) -> str | None:
    unwrapped = _unwrap_variant(value)
    if unwrapped is None or isinstance(unwrapped, bool):
        return None
    text = str(unwrapped).strip()
    return text[:max_len] if text else None


@dataclass(frozen=True)
class MobileDeviceInfo:
    """Read-only mobile device metadata reported by GSConnect."""

    id: str
    name: str
    type: str
    connected: bool
    reachable: bool
    paired: bool
    battery_level: int | None = None
    battery_charging: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "type": self.type,
            "connected": self.connected,
            "reachable": self.reachable,
            "paired": self.paired,
            "battery_level": self.battery_level,
            "battery_charging": self.battery_charging,
        }


@dataclass(frozen=True)
class MobilePresenceSnapshot:
    """Aggregated GSConnect mobile presence & telephony state matching MobilePresenceUpdateRequest."""

    available: bool = False
    connected_count: int = 0
    lan_reachable: bool = False
    device_id: str | None = None
    device_name: str | None = None
    battery_level: int | None = None
    battery_charging: bool | None = None
    phone_call_active: bool = False
    call_state: CallState = "idle"
    call_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "connected_count": self.connected_count,
            "lan_reachable": self.lan_reachable,
            "device_id": self.device_id,
            "device_name": self.device_name,
            "battery_level": self.battery_level,
            "battery_charging": self.battery_charging,
            "phone_call_active": self.phone_call_active,
            "call_state": self.call_state,
            "call_id": self.call_id,
        }

    def delta_key(self) -> tuple[Any, ...]:
        return (
            self.available,
            self.connected_count,
            self.lan_reachable,
            self.device_id,
            self.device_name,
            self.battery_level,
            self.battery_charging,
            self.phone_call_active,
            self.call_state,
            self.call_id,
        )


def parse_battery_action_state(description: Any) -> tuple[int | None, bool | None]:
    """Parse GSConnect ``org.gtk.Actions.Describe('battery')`` result ``(bgav)``.

    GSConnect's battery plugin exports action state as a GLib variant ``(bsii)``:
    ``(charging: bool, icon_name: str, level: int, time_remaining_s: int)``,
    using ``level == -1`` when the remote battery state is unknown or missing.
    """
    unwrapped = _unwrap_variant(description)
    if not isinstance(unwrapped, (list, tuple)):
        return None, None

    # Support direct state tuple ``(charging, icon, level, time_s)`` as emitted in
    # ``org.gtk.Actions.Changed`` ``state_changes['battery']`` as well as full ``Describe`` ``(bgav)``.
    state_tuple: Any
    if (
        len(unwrapped) >= 3
        and isinstance(_unwrap_variant(unwrapped[0]), bool)
        and isinstance(_unwrap_variant(unwrapped[1]), str)
        and isinstance(_unwrap_variant(unwrapped[2]), (list, tuple))
    ):
        enabled = bool(_unwrap_variant(unwrapped[0]))
        if not enabled:
            return None, None
        raw_states = _unwrap_variant(unwrapped[2])
        if not isinstance(raw_states, (list, tuple)) or not raw_states:
            return None, None
        state_tuple = _unwrap_variant(raw_states[0])
    else:
        state_tuple = unwrapped

    if not isinstance(state_tuple, (list, tuple)) or len(state_tuple) < 3:
        return None, None

    raw_charging = _unwrap_variant(state_tuple[0])
    raw_level = _unwrap_variant(state_tuple[2])
    if isinstance(raw_level, bool) or not isinstance(raw_level, (int, float)):
        return None, None

    level = int(raw_level)
    if level < 0:
        return None, None
    level = min(100, level)
    charging = bool(raw_charging)
    return level, charging


def parse_managed_device(
    object_path: str,
    interfaces: dict[str, Any],
    *,
    battery_level: int | None = None,
    battery_charging: bool | None = None,
) -> MobileDeviceInfo | None:
    """Build a ``MobileDeviceInfo`` from a single ``GetManagedObjects`` entry."""
    raw_props = interfaces.get(GSCONNECT_DEVICE_INTERFACE)
    if not isinstance(raw_props, dict):
        return None

    fallback_id = object_path.rstrip("/").rsplit("/", 1)[-1]
    dev_id = str(_unwrap_variant(raw_props.get("Id", "")) or "").strip() or fallback_id
    name = str(_unwrap_variant(raw_props.get("Name", "")) or "").strip() or dev_id
    dev_type = str(_unwrap_variant(raw_props.get("Type", "")) or "").strip().lower() or "unknown"
    connected = bool(_unwrap_variant(raw_props.get("Connected", False)))
    reachable = (
        bool(_unwrap_variant(raw_props["Reachable"])) if "Reachable" in raw_props else connected
    )
    paired = bool(_unwrap_variant(raw_props.get("Paired", False)))

    return MobileDeviceInfo(
        id=dev_id,
        name=name,
        type=dev_type,
        connected=connected,
        reachable=reachable,
        paired=paired,
        battery_level=battery_level,
        battery_charging=battery_charging,
    )


def summarize_mobile_presence(
    devices_snapshot: dict[str, Any],
    *,
    shell_call_state: CallState = "idle",
) -> MobilePresenceSnapshot:
    """Aggregate collected GSConnect devices & battery into a presence payload.

    GSConnect is strictly devices + battery only; phone-call state comes solely from
    ``mypai@mypai`` ``Main.messageTray`` via *shell_call_state*.
    """
    available = bool(devices_snapshot.get("available"))
    raw_devices = devices_snapshot.get("devices")
    devices: list[dict[str, Any]] = (
        [d for d in raw_devices if isinstance(d, dict)] if isinstance(raw_devices, list) else []
    )
    norm_call: CallState = (
        shell_call_state if shell_call_state in ("ringing", "talking") else "idle"
    )
    call_active = norm_call in ("ringing", "talking")

    if not available:
        if call_active:
            return MobilePresenceSnapshot(
                available=True,
                phone_call_active=True,
                call_state=norm_call,
                call_id=None,
            )
        return MobilePresenceSnapshot(available=False)

    connected_count = sum(1 for d in devices if bool(d.get("connected")))
    lan_reachable = any(bool(d.get("connected")) or bool(d.get("reachable")) for d in devices)

    # Prioritize connected phone, then connected device, then reachable paired device, then paired/any.
    def _rank(dev: dict[str, Any]) -> tuple[int, int, int, int, str]:
        conn_rank = 0 if bool(dev.get("connected")) else 1
        phone_rank = 0 if str(dev.get("type") or "").lower() == "phone" else 1
        reach_rank = 0 if bool(dev.get("reachable")) else 1
        paired_rank = 0 if bool(dev.get("paired")) else 1
        name_key = str(dev.get("name") or dev.get("id") or "").lower()
        return (conn_rank, phone_rank, reach_rank, paired_rank, name_key)

    primary = min(devices, key=_rank) if devices else None
    if primary is None:
        return MobilePresenceSnapshot(
            available=True,
            connected_count=connected_count,
            lan_reachable=lan_reachable,
            phone_call_active=call_active,
            call_state=norm_call,
            call_id=None,
        )

    batt_raw = primary.get("battery_level")
    batt_level: int | None = None
    if isinstance(batt_raw, int) and not isinstance(batt_raw, bool) and 0 <= batt_raw <= 100:
        batt_level = batt_raw

    charging_raw = primary.get("battery_charging")
    batt_charging: bool | None = charging_raw if isinstance(charging_raw, bool) else None

    return MobilePresenceSnapshot(
        available=True,
        connected_count=connected_count,
        lan_reachable=lan_reachable,
        device_id=_clean_optional_str(primary.get("id"), max_len=128),
        device_name=_clean_optional_str(primary.get("name"), max_len=160),
        battery_level=batt_level,
        battery_charging=batt_charging,
        phone_call_active=call_active,
        call_state=norm_call,
        call_id=None,
    )


def _unavailable_payload(error: str) -> dict[str, Any]:
    return {
        "ok": False,
        "available": False,
        "collected_at": _iso_now(),
        "service": GSCONNECT_BUS_NAME,
        "count": 0,
        "connected_count": 0,
        "devices": [],
        "error": error,
    }


def _reply_error_detail(reply: Any) -> tuple[str, str]:
    err_name = str(getattr(reply, "error_name", "") or "")
    body = getattr(reply, "body", None) or []
    detail = str(body[0]) if body else err_name or "D-Bus error"
    return err_name, detail


async def _connect_session_bus() -> Any:
    from dbus_fast.aio import MessageBus

    return await MessageBus().connect()


async def _query_device_battery(
    bus: Any,
    object_path: str,
    *,
    timeout: float,
) -> tuple[int | None, bool | None]:
    """Query ``org.gtk.Actions.Describe('battery')`` for one connected GSConnect device."""
    from dbus_fast import Message, MessageFlag, MessageType

    msg = Message(
        destination=GSCONNECT_BUS_NAME,
        path=object_path,
        interface=GTK_ACTIONS_INTERFACE,
        member="Describe",
        signature="s",
        body=["battery"],
        flags=MessageFlag.NO_AUTOSTART,
    )
    try:
        reply = await asyncio.wait_for(bus.call(msg), timeout=timeout)
    except Exception:
        log.debug("GSConnect battery query failed for %s", object_path, exc_info=True)
        return None, None

    if getattr(reply, "message_type", None) != MessageType.METHOD_RETURN:
        return None, None

    body = getattr(reply, "body", None) or []
    if not body:
        return None, None
    return parse_battery_action_state(body[0])


async def collect_gsconnect_devices(
    *,
    bus: Any | None = None,
    bus_factory: Callable[[], Awaitable[Any]] | None = None,
    timeout: float = DEFAULT_GSCONNECT_TIMEOUT_SECONDS,
    include_object_paths: bool = False,
) -> dict[str, Any]:
    """Query GSConnect over host session D-Bus strictly for mobile devices + battery telemetry.

    Fail-safe: returns a clean structured envelope with ``available=False`` when
    GSConnect is disabled, absent, or unreachable instead of raising.
    """
    try:
        from dbus_fast import Message, MessageFlag, MessageType
    except Exception as exc:
        return _unavailable_payload(f"dbus_fast unavailable: {exc}")

    eff_timeout = max(0.2, float(timeout))
    active_bus = bus
    owns_bus = False
    try:
        if active_bus is None:
            factory = bus_factory or _connect_session_bus
            active_bus = await asyncio.wait_for(factory(), timeout=eff_timeout)
            owns_bus = True

        get_objects_msg = Message(
            destination=GSCONNECT_BUS_NAME,
            path=GSCONNECT_OBJECT_PATH,
            interface=OBJECT_MANAGER_INTERFACE,
            member="GetManagedObjects",
            flags=MessageFlag.NO_AUTOSTART,
        )
        reply = await asyncio.wait_for(active_bus.call(get_objects_msg), timeout=eff_timeout)
        if getattr(reply, "message_type", None) != MessageType.METHOD_RETURN:
            err_name, detail = _reply_error_detail(reply)
            if err_name in _SERVICE_ABSENT_ERRORS:
                return _unavailable_payload(
                    f"GSConnect service not running on session D-Bus ({err_name})"
                )
            return _unavailable_payload(f"GSConnect D-Bus query failed ({err_name or detail})")

        body = getattr(reply, "body", None) or []
        managed = body[0] if body and isinstance(body[0], dict) else {}

        raw_entries: list[tuple[str, MobileDeviceInfo]] = []
        for obj_path, interfaces in managed.items():
            if not isinstance(obj_path, str) or not isinstance(interfaces, dict):
                continue
            parsed = parse_managed_device(obj_path, interfaces)
            if parsed is not None:
                raw_entries.append((obj_path, parsed))

        battery_coros: list[Awaitable[tuple[int | None, bool | None]]] = []
        connected_indices: list[int] = []
        for idx, (obj_path, dev) in enumerate(raw_entries):
            if dev.connected:
                connected_indices.append(idx)
                battery_coros.append(
                    _query_device_battery(active_bus, obj_path, timeout=eff_timeout)
                )

        battery_by_idx: dict[int, tuple[int | None, bool | None]] = {}
        if battery_coros:
            results = await asyncio.gather(*battery_coros, return_exceptions=True)
            for idx, res in zip(connected_indices, results, strict=True):
                if isinstance(res, tuple) and len(res) == 2:
                    battery_by_idx[idx] = res

        devices: list[tuple[MobileDeviceInfo, str]] = []
        for idx, (obj_path, dev) in enumerate(raw_entries):
            level, charging = battery_by_idx.get(idx, (None, None))
            if level is not None or charging is not None:
                dev = MobileDeviceInfo(
                    id=dev.id,
                    name=dev.name,
                    type=dev.type,
                    connected=dev.connected,
                    reachable=dev.reachable,
                    paired=dev.paired,
                    battery_level=level,
                    battery_charging=charging,
                )
            devices.append((dev, obj_path))

        devices.sort(
            key=lambda item: (
                not item[0].connected,
                not item[0].paired,
                item[0].name.lower(),
                item[0].id,
            )
        )
        serialized: list[dict[str, Any]] = []
        for dev, obj_path in devices:
            entry = dev.to_dict()
            if include_object_paths:
                entry["object_path"] = obj_path
            serialized.append(entry)

        return {
            "ok": True,
            "available": True,
            "collected_at": _iso_now(),
            "service": GSCONNECT_BUS_NAME,
            "count": len(serialized),
            "connected_count": sum(1 for d in serialized if d["connected"]),
            "devices": serialized,
            "error": None,
        }
    except TimeoutError:
        return _unavailable_payload(f"GSConnect D-Bus query timed out after {eff_timeout:.1f}s")
    except Exception as exc:
        log.debug("GSConnect D-Bus collection failed: %s", exc, exc_info=True)
        return _unavailable_payload(f"GSConnect D-Bus unavailable: {exc}")
    finally:
        if owns_bus and active_bus is not None:
            with contextlib.suppress(Exception):
                active_bus.disconnect()


class GSConnectMonitor:
    """Event-driven GSConnect device & battery monitor over host session D-Bus.

    Subscribes to ``PropertiesChanged``, ``ObjectManager``, ``org.gtk.Actions.Changed``
    (battery only), and ``NameOwnerChanged`` signals using ``NO_AUTOSTART`` (zero
    ``org.freedesktop.secrets`` access). Phone-call state is ingested exclusively via
    ``report_shell_call_state()`` from GNOME Shell 51 ``mypai@mypai``.
    """

    def __init__(
        self,
        *,
        on_changed: Callable[[MobilePresenceSnapshot], Awaitable[None]] | None = None,
        bus_factory: Callable[[], Awaitable[Any]] | None = None,
        timeout: float = DEFAULT_GSCONNECT_TIMEOUT_SECONDS,
        poll_interval_seconds: float = DEFAULT_GSCONNECT_FALLBACK_POLL_SECONDS,
        enable_fallback_poll: bool = True,
    ) -> None:
        self._on_changed = on_changed
        self._bus_factory = bus_factory
        self._timeout = max(0.2, float(timeout))
        self._poll_interval_seconds = max(1.0, float(poll_interval_seconds))
        self._enable_fallback_poll = bool(enable_fallback_poll)

        self._bus: Any = None
        self._owns_bus: bool = False
        self._dbus_iface: Any = None
        self._match_adder: Callable[[str], Awaitable[bool]] | None = None
        self._match_remover: Callable[[str], Awaitable[None]] | None = None
        self._added_matches: list[str] = []
        self._handler_attached: bool = False
        self._signals_subscribed: bool = False

        self._available: bool = False
        self._devices_by_path: dict[str, dict[str, Any]] = {}
        self._shell_call_state: CallState = "idle"
        self._snapshot = MobilePresenceSnapshot()
        self._last_emitted_key: tuple[Any, ...] | None = None

        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._poll_task: asyncio.Task[None] | None = None
        self._refresh_lock = asyncio.Lock()
        self._started: bool = False

    @property
    def snapshot(self) -> MobilePresenceSnapshot:
        return self._snapshot

    @property
    def signals_subscribed(self) -> bool:
        return self._signals_subscribed

    def set_callback(
        self, on_changed: Callable[[MobilePresenceSnapshot], Awaitable[None]] | None
    ) -> None:
        self._on_changed = on_changed

    def _spawn_task(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        async def _runner() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("GSConnect monitor background task failed", exc_info=True)

        task = asyncio.create_task(_runner())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def _add_match_raw(self, rule: str) -> bool:
        if self._match_adder is not None:
            return await self._match_adder(rule)
        if self._dbus_iface is not None and hasattr(self._dbus_iface, "call_add_match"):
            try:
                await self._dbus_iface.call_add_match(rule)
                return True
            except Exception as exc:
                log.debug("GSConnect AddMatch failed for %s: %s", rule, exc)
                return False
        if self._bus is None or not hasattr(self._bus, "call"):
            return False
        try:
            from dbus_fast import Message, MessageFlag, MessageType

            msg = Message(
                destination=DBUS_BUS_NAME,
                path=DBUS_OBJECT_PATH,
                interface=DBUS_INTERFACE,
                member="AddMatch",
                signature="s",
                body=[rule],
                flags=MessageFlag.NO_AUTOSTART,
            )
            reply = await asyncio.wait_for(self._bus.call(msg), timeout=self._timeout)
            return getattr(reply, "message_type", None) == MessageType.METHOD_RETURN
        except Exception as exc:
            log.debug("GSConnect raw AddMatch failed for %s: %s", rule, exc)
            return False

    async def _remove_match_raw(self, rule: str) -> None:
        if self._match_remover is not None:
            with contextlib.suppress(Exception):
                await self._match_remover(rule)
            return
        if self._dbus_iface is not None and hasattr(self._dbus_iface, "call_remove_match"):
            with contextlib.suppress(Exception):
                await self._dbus_iface.call_remove_match(rule)
            return
        if self._bus is None or not hasattr(self._bus, "call"):
            return
        with contextlib.suppress(Exception):
            from dbus_fast import Message, MessageFlag

            msg = Message(
                destination=DBUS_BUS_NAME,
                path=DBUS_OBJECT_PATH,
                interface=DBUS_INTERFACE,
                member="RemoveMatch",
                signature="s",
                body=[rule],
                flags=MessageFlag.NO_AUTOSTART,
            )
            await asyncio.wait_for(self._bus.call(msg), timeout=self._timeout)

    async def start(
        self,
        *,
        bus: Any | None = None,
        dbus_iface: Any | None = None,
        match_adder: Callable[[str], Awaitable[bool]] | None = None,
        match_remover: Callable[[str], Awaitable[None]] | None = None,
        auto_connect: bool = False,
    ) -> bool:
        """Attach to session D-Bus, subscribe to GSConnect signals, and perform initial sync."""
        self._started = True
        self._dbus_iface = dbus_iface
        self._match_adder = match_adder
        self._match_remover = match_remover

        if bus is not None:
            self._bus = bus
            self._owns_bus = False
        elif self._bus_factory is not None:
            try:
                self._bus = await asyncio.wait_for(self._bus_factory(), timeout=self._timeout)
                self._owns_bus = True
            except Exception as exc:
                log.debug("GSConnectMonitor bus_factory failed: %s", exc)
                self._bus = None
        elif auto_connect:
            try:
                self._bus = await asyncio.wait_for(_connect_session_bus(), timeout=self._timeout)
                self._owns_bus = True
            except Exception as exc:
                log.debug("GSConnectMonitor session bus connection failed: %s", exc)
                self._bus = None

        self._signals_subscribed = False
        if self._bus is not None and hasattr(self._bus, "add_message_handler"):
            added_all = True
            for rule in GSCONNECT_MATCH_RULES:
                ok = await self._add_match_raw(rule)
                if ok:
                    self._added_matches.append(rule)
                else:
                    added_all = False
            if added_all and self._added_matches:
                self._bus.add_message_handler(self._handle_dbus_message)
                self._handler_attached = True
                self._signals_subscribed = True
            else:
                for rule in list(self._added_matches):
                    await self._remove_match_raw(rule)
                self._added_matches.clear()

        if self._bus is not None:
            await self.refresh(force_emit=False)

        if not self._signals_subscribed and self._enable_fallback_poll and self._bus is not None:
            self._poll_task = asyncio.create_task(
                self._fallback_poll_loop(), name="gsconnect-fallback-poll"
            )

        return self._signals_subscribed

    async def stop(self) -> None:
        """Tear down signal subscriptions, fallback poll loop, and owned D-Bus connection."""
        self._started = False
        if self._poll_task is not None:
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poll_task
            self._poll_task = None

        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        if self._bg_tasks:
            with contextlib.suppress(Exception):
                await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        self._bg_tasks.clear()

        if self._bus is not None:
            if self._handler_attached and hasattr(self._bus, "remove_message_handler"):
                with contextlib.suppress(Exception):
                    self._bus.remove_message_handler(self._handle_dbus_message)
                self._handler_attached = False
            for rule in list(self._added_matches):
                await self._remove_match_raw(rule)
            self._added_matches.clear()
            if self._owns_bus and hasattr(self._bus, "disconnect"):
                with contextlib.suppress(Exception):
                    self._bus.disconnect()

        self._bus = None
        self._owns_bus = False
        self._dbus_iface = None
        self._signals_subscribed = False

    async def _fallback_poll_loop(self) -> None:
        while self._started and not self._signals_subscribed:
            await asyncio.sleep(self._poll_interval_seconds)
            if not self._started:
                break
            await self.refresh(force_emit=False)

    async def report_shell_call_state(
        self,
        active: bool,
        call_state: str = "idle",
    ) -> MobilePresenceSnapshot:
        """Accept strictly non-PII boolean/enum call state from ``mypai@mypai`` ``Main.messageTray``.

        Never accepts caller names, phone numbers, or message text.
        """
        norm = str(call_state or "idle").strip().lower()
        if not bool(active):
            eff_state: CallState = "idle"
        elif norm == "talking":
            eff_state = "talking"
        else:
            eff_state = "ringing"
        self._shell_call_state = eff_state
        return await self._emit_if_changed(force=False)

    def _rebuild_snapshot(self) -> MobilePresenceSnapshot:
        devices = list(self._devices_by_path.values())
        devices_snapshot = {
            "available": self._available,
            "connected_count": sum(1 for d in devices if bool(d.get("connected"))),
            "devices": devices,
        }
        self._snapshot = summarize_mobile_presence(
            devices_snapshot,
            shell_call_state=self._shell_call_state,
        )
        return self._snapshot

    async def _emit_if_changed(self, *, force: bool = False) -> MobilePresenceSnapshot:
        snap = self._rebuild_snapshot()
        key = snap.delta_key()
        if not force and key == self._last_emitted_key:
            return snap
        self._last_emitted_key = key
        if self._on_changed is not None:
            await self._on_changed(snap)
        return snap

    async def refresh(self, *, force_emit: bool = False) -> MobilePresenceSnapshot:
        """Query GSConnect managed objects + battery and emit if state changed."""
        if self._bus is None and self._bus_factory is None:
            return await self._emit_if_changed(force=force_emit)

        async with self._refresh_lock:
            result = await collect_gsconnect_devices(
                bus=self._bus,
                bus_factory=self._bus_factory if self._bus is None else None,
                timeout=self._timeout,
                include_object_paths=True,
            )
            if not result.get("available"):
                self._available = False
                self._devices_by_path.clear()
                return await self._emit_if_changed(force=force_emit)

            self._available = True
            new_devices: dict[str, dict[str, Any]] = {}
            for raw in result.get("devices") or []:
                if not isinstance(raw, dict):
                    continue
                obj_path = str(
                    raw.get("object_path") or f"{GSCONNECT_OBJECT_PATH}/Device/{raw.get('id', '')}"
                )
                dev_clean = {
                    "id": str(raw.get("id") or ""),
                    "name": str(raw.get("name") or raw.get("id") or ""),
                    "type": str(raw.get("type") or "unknown"),
                    "connected": bool(raw.get("connected")),
                    "reachable": bool(raw.get("reachable")),
                    "paired": bool(raw.get("paired")),
                    "battery_level": raw.get("battery_level"),
                    "battery_charging": raw.get("battery_charging"),
                }
                new_devices[obj_path] = dev_clean

            self._devices_by_path = new_devices
            return await self._emit_if_changed(force=force_emit)

    async def _refresh_device_plugins(self, object_path: str) -> None:
        if self._bus is None:
            return
        level, charging = await _query_device_battery(self._bus, object_path, timeout=self._timeout)
        dev = self._devices_by_path.get(object_path)
        if dev is not None and (level is not None or charging is not None):
            dev["battery_level"] = level
            dev["battery_charging"] = charging
        await self._emit_if_changed(force=False)

    def _handle_dbus_message(self, msg: Any) -> bool | None:
        """Process GSConnect D-Bus signals without blocking the message bus loop."""
        try:
            from dbus_fast import MessageType

            if getattr(msg, "message_type", None) != MessageType.SIGNAL:
                return None

            iface = str(getattr(msg, "interface", "") or "")
            member = str(getattr(msg, "member", "") or "")
            path = str(getattr(msg, "path", "") or "")
            body = getattr(msg, "body", None) or []

            if iface == DBUS_INTERFACE and member == "NameOwnerChanged":
                if len(body) >= 3 and str(body[0]) == GSCONNECT_BUS_NAME:
                    new_owner = str(body[2] or "").strip()
                    if not new_owner:
                        self._available = False
                        self._devices_by_path.clear()
                        self._spawn_task(self._emit_if_changed(force=False))
                    else:
                        self._spawn_task(self.refresh(force_emit=False))
                return None

            if not path.startswith(GSCONNECT_OBJECT_PATH):
                return None

            if iface == OBJECT_MANAGER_INTERFACE and member in (
                "InterfacesAdded",
                "InterfacesRemoved",
            ):
                self._spawn_task(self.refresh(force_emit=False))
                return None

            if iface == PROPERTIES_INTERFACE and member == "PropertiesChanged":
                if len(body) < 2 or not isinstance(body[1], dict):
                    return None
                target_iface = str(body[0] or "")
                changed_props: dict[str, Any] = body[1]
                invalidated_props = (
                    [str(k) for k in body[2]]
                    if len(body) >= 3 and isinstance(body[2], (list, tuple))
                    else []
                )
                self._process_properties_changed(
                    path, target_iface, changed_props, invalidated_props=invalidated_props
                )
                return None

            if iface == GTK_ACTIONS_INTERFACE and member == "Changed":
                if len(body) >= 4:
                    self._process_actions_changed(path, body[0], body[1], body[2], body[3])
                return None
        except Exception:
            log.debug("Failed to process GSConnect D-Bus signal", exc_info=True)
        return None

    def _ensure_device_entry(self, path: str) -> dict[str, Any]:
        self._available = True
        dev = self._devices_by_path.get(path)
        if dev is None:
            dev_id = path.rstrip("/").rsplit("/", 1)[-1]
            dev = {
                "id": dev_id,
                "name": dev_id,
                "type": "phone",
                "connected": False,
                "reachable": False,
                "paired": True,
                "battery_level": None,
                "battery_charging": None,
            }
            self._devices_by_path[path] = dev
        return dev

    def _process_properties_changed(
        self,
        path: str,
        target_iface: str,
        changed_props: dict[str, Any],
        *,
        invalidated_props: Sequence[str] = (),
    ) -> None:
        del invalidated_props
        if target_iface != GSCONNECT_DEVICE_INTERFACE:
            return
        dev = self._ensure_device_entry(path)
        was_connected = bool(dev.get("connected"))
        if "Id" in changed_props:
            val = _clean_optional_str(changed_props["Id"])
            if val:
                dev["id"] = val
        if "Name" in changed_props:
            val = _clean_optional_str(changed_props["Name"], max_len=160)
            if val:
                dev["name"] = val
        if "Type" in changed_props:
            val = _clean_optional_str(changed_props["Type"])
            if val:
                dev["type"] = val.lower()
        if "Connected" in changed_props:
            conn = bool(_unwrap_variant(changed_props["Connected"]))
            dev["connected"] = conn
            if "Reachable" not in changed_props:
                dev["reachable"] = conn
            if not conn:
                dev["battery_level"] = None
                dev["battery_charging"] = None
        if "Reachable" in changed_props:
            dev["reachable"] = bool(_unwrap_variant(changed_props["Reachable"]))
        if "Paired" in changed_props:
            dev["paired"] = bool(_unwrap_variant(changed_props["Paired"]))

        self._spawn_task(self._emit_if_changed(force=False))
        if bool(dev.get("connected")) and not was_connected:
            self._spawn_task(self._refresh_device_plugins(path))

    def _process_actions_changed(
        self,
        path: str,
        removals: Any,
        enabled_changes: Any,
        state_changes: Any,
        additions: Any,
    ) -> None:
        dev = self._ensure_device_entry(path)
        changed = False

        removals_list = [str(r) for r in removals] if isinstance(removals, (list, tuple)) else []
        enabled_map = enabled_changes if isinstance(enabled_changes, dict) else {}
        state_map = state_changes if isinstance(state_changes, dict) else {}
        additions_map = additions if isinstance(additions, dict) else {}

        # Battery updates only (telephony/calls are owned exclusively by mypai@mypai)
        if "battery" in state_map:
            lvl, chg = parse_battery_action_state(state_map["battery"])
            dev["battery_level"] = lvl
            dev["battery_charging"] = chg
            changed = True
        elif "battery" in additions_map:
            lvl, chg = parse_battery_action_state(additions_map["battery"])
            dev["battery_level"] = lvl
            dev["battery_charging"] = chg
            changed = True
        elif "battery" in removals_list or enabled_map.get("battery") is False:
            dev["battery_level"] = None
            dev["battery_charging"] = None
            changed = True

        if changed:
            self._spawn_task(self._emit_if_changed(force=False))


async def _run_gnome_extensions_info(uuid: str) -> tuple[int, str, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            "gnome-extensions",
            "info",
            uuid,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        return (
            proc.returncode if proc.returncode is not None else 1,
            out_b.decode("utf-8", errors="replace"),
            err_b.decode("utf-8", errors="replace"),
        )
    except FileNotFoundError:
        return 127, "", "gnome-extensions CLI not found"
    except Exception as exc:
        return 1, "", str(exc)


def _parse_gnome_extensions_info(stdout: str) -> dict[str, Any]:
    """Parse ``gnome-extensions info`` output across English and localized GNOME locales."""
    state: str | None = None
    enabled: bool | None = None
    version: str | None = None
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line or ":" not in line:
            continue
        key, val = line.split(":", 1)
        norm_key = key.strip().lower()
        norm_val = val.strip()
        if norm_key in ("state", "status"):
            state = norm_val.upper()
        elif norm_key in ("enabled", "eingeschaltet"):
            enabled = norm_val.lower() in ("yes", "true", "ja", "1")
        elif norm_key == "version" and re.match(r"^[0-9A-Za-z._-]+$", norm_val):
            version = norm_val
    if enabled is None and state is not None:
        enabled = state in ("ENABLED", "ACTIVE")
    return {
        "state": state,
        "enabled": enabled,
        "version": version,
    }


async def check_gsconnect_setup(
    *,
    bus: Any | None = None,
    bus_factory: Callable[[], Awaitable[Any]] | None = None,
    extension_runner: Callable[[str], Awaitable[tuple[int, str, str]]] | None = None,
    timeout: float = DEFAULT_GSCONNECT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Verify host GSConnect extension enablement and D-Bus reachability (zero re-pairing)."""
    ext_fn = extension_runner or _run_gnome_extensions_info
    ext_result, dbus_result = await asyncio.gather(
        ext_fn(GSCONNECT_EXTENSION_UUID),
        collect_gsconnect_devices(bus=bus, bus_factory=bus_factory, timeout=timeout),
    )
    rc, stdout, stderr = ext_result
    ext_info: dict[str, Any] = {
        "uuid": GSCONNECT_EXTENSION_UUID,
        "checked": rc != 127,
        "enabled": None,
        "state": None,
        "version": None,
        "error": None,
    }
    if rc == 0:
        parsed = _parse_gnome_extensions_info(stdout)
        ext_info.update(parsed)
    elif rc == 127:
        ext_info["error"] = stderr.strip() or "gnome-extensions CLI not found"
    else:
        ext_info["enabled"] = False
        ext_info["error"] = stderr.strip() or f"gnome-extensions exited {rc}"

    raw_devices = dbus_result.get("devices")
    devices: list[Any] = raw_devices if isinstance(raw_devices, list) else []
    paired_count = sum(1 for d in devices if isinstance(d, dict) and d.get("paired"))
    connected_count = sum(1 for d in devices if isinstance(d, dict) and d.get("connected"))
    ext_ok = (ext_info["enabled"] is True) or (not ext_info["checked"])
    overall_ok = bool(dbus_result.get("available")) and ext_ok

    return {
        "ok": overall_ok,
        "extension": ext_info,
        "dbus": dbus_result,
        "paired_count": paired_count,
        "connected_count": connected_count,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only GSConnect D-Bus device inspector and setup verifier"
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify GNOME extension enablement and session D-Bus reachability (exit 0 if healthy)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit compact/pretty JSON output (default output format)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_GSCONNECT_TIMEOUT_SECONDS,
        help="D-Bus query timeout in seconds",
    )
    args = parser.parse_args(argv)

    if args.check:
        report = asyncio.run(check_gsconnect_setup(timeout=args.timeout))
        print(json.dumps(report, indent=2))
        return 0 if report.get("ok") else 1

    snapshot = asyncio.run(collect_gsconnect_devices(timeout=args.timeout))
    print(json.dumps(snapshot, indent=2))
    return 0 if snapshot.get("available") else 1


if __name__ == "__main__":
    raise SystemExit(main())
