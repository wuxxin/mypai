"""Read-only GSConnect D-Bus collector for mypai-desktop-bridge.

Queries ``org.gnome.Shell.Extensions.GSConnect`` over the host session D-Bus
(without auto-starting the service and without touching ``org.freedesktop.secrets``)
to report paired/reachable mobile devices and battery telemetry for Principal
Gateway ``GET /v1/devices`` and ``GET /v1/overview`` (``host.mobile_devices``).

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
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

log = logging.getLogger("mypai.desktop.gsconnect")

GSCONNECT_BUS_NAME = "org.gnome.Shell.Extensions.GSConnect"
GSCONNECT_OBJECT_PATH = "/org/gnome/Shell/Extensions/GSConnect"
GSCONNECT_DEVICE_INTERFACE = "org.gnome.Shell.Extensions.GSConnect.Device"
OBJECT_MANAGER_INTERFACE = "org.freedesktop.DBus.ObjectManager"
GTK_ACTIONS_INTERFACE = "org.gtk.Actions"
GSCONNECT_EXTENSION_UUID = "gsconnect@andyholmes.github.io"
DEFAULT_GSCONNECT_TIMEOUT_SECONDS = 2.0

_SERVICE_ABSENT_ERRORS: frozenset[str] = frozenset(
    {
        "org.freedesktop.DBus.Error.ServiceUnknown",
        "org.freedesktop.DBus.Error.NameHasNoOwner",
        "org.freedesktop.DBus.Error.UnknownObject",
        "org.freedesktop.DBus.Error.UnknownMethod",
    }
)

__all__ = [
    "DEFAULT_GSCONNECT_TIMEOUT_SECONDS",
    "GSCONNECT_BUS_NAME",
    "GSCONNECT_DEVICE_INTERFACE",
    "GSCONNECT_EXTENSION_UUID",
    "GSCONNECT_OBJECT_PATH",
    "GTK_ACTIONS_INTERFACE",
    "MobileDeviceInfo",
    "OBJECT_MANAGER_INTERFACE",
    "check_gsconnect_setup",
    "collect_gsconnect_devices",
    "main",
    "parse_battery_action_state",
    "parse_managed_device",
]


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _unwrap_variant(value: Any) -> Any:
    """Recursively unwrap ``dbus_fast.Variant`` objects while tolerating plain Python values."""
    while hasattr(value, "signature") and hasattr(value, "value"):
        value = value.value
    return value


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


def parse_battery_action_state(description: Any) -> tuple[int | None, bool | None]:
    """Parse GSConnect ``org.gtk.Actions.Describe('battery')`` result ``(bgav)``.

    GSConnect's battery plugin exports action state as a GLib variant ``(bsii)``:
    ``(charging: bool, icon_name: str, level: int, time_remaining_s: int)``,
    using ``level == -1`` when the remote battery state is unknown or missing.
    """
    unwrapped = _unwrap_variant(description)
    if not isinstance(unwrapped, (list, tuple)) or len(unwrapped) < 3:
        return None, None

    enabled = bool(_unwrap_variant(unwrapped[0]))
    if not enabled:
        return None, None

    raw_states = _unwrap_variant(unwrapped[2])
    if not isinstance(raw_states, (list, tuple)) or not raw_states:
        return None, None

    state_tuple = _unwrap_variant(raw_states[0])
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
) -> dict[str, Any]:
    """Query GSConnect over host session D-Bus and return read-only mobile device metadata.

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

        raw_entries: list[tuple[str, dict[str, Any], MobileDeviceInfo]] = []
        for obj_path, interfaces in managed.items():
            if not isinstance(obj_path, str) or not isinstance(interfaces, dict):
                continue
            parsed = parse_managed_device(obj_path, interfaces)
            if parsed is not None:
                raw_entries.append((obj_path, interfaces, parsed))

        battery_coros: list[Awaitable[tuple[int | None, bool | None]]] = []
        connected_indices: list[int] = []
        for idx, (obj_path, _interfaces, dev) in enumerate(raw_entries):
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

        devices: list[MobileDeviceInfo] = []
        for idx, (_obj_path, _interfaces, dev) in enumerate(raw_entries):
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
            devices.append(dev)

        devices.sort(key=lambda d: (not d.connected, not d.paired, d.name.lower(), d.id))
        serialized = [d.to_dict() for d in devices]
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
