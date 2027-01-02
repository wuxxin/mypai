"""Event-driven D-Bus backend for mypai-desktop-bridge (GNOME Shell 51.1).

Maintains a single persistent ``dbus_fast`` session bus connection so GNOME Shell
unicasts ``ActionInvoked`` and ``NotificationClosed`` reliably, while monitoring
desktop presence purely via D-Bus signals (zero polling loops, zero ``gsettings``
subprocesses):

- ``org.gnome.ScreenSaver``: ``ActiveChanged(bool)`` + initial ``GetActive()``
- ``org.gnome.Mutter.IdleMonitor``: ``AddIdleWatch(afk_ms)`` / ``AddUserActiveWatch()``
  + ``WatchFired(uint32)``
- ``org.gnome.desktop.notifications`` ``show-banners`` (DND): ``Gio.Settings`` in-process
  read + ``ca.desrt.dconf.Writer`` ``Notify`` D-Bus signal
- ``org.freedesktop.Notifications``: ``Notify`` (with ``image-path``, ``urgency``,
  ``resident``, ``replaces_id``, ``expire_timeout``), ``CloseNotification``,
  ``ActionInvoked``, ``NotificationClosed``

Never touches ``org.freedesktop.secrets`` or ``org.gnome.keyring``.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from mypai.defaults import DEFAULT_DESKTOP_IDLE_AFK_SECONDS

log = logging.getLogger("mypai.desktop.dbus_backend")

DCONF_WRITER_PATH = "/ca/desrt/dconf/Writer/user"
DCONF_WRITER_INTERFACE = "ca.desrt.dconf.Writer"
DCONF_SHOW_BANNERS_KEY = "/org/gnome/desktop/notifications/show-banners"
DCONF_NOTIFY_MATCH_RULE = (
    f"type='signal',interface='{DCONF_WRITER_INTERFACE}',member='Notify',path='{DCONF_WRITER_PATH}'"
)


@dataclass
class DesktopPresenceSnapshot:
    """Host GNOME desktop presence reading."""

    active: bool = False
    idle_ms: int = 0
    locked: bool = False
    dnd: bool = False
    connected: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "idle_ms": self.idle_ms,
            "locked": self.locked,
            "dnd": self.dnd,
            "connected": self.connected,
        }


def dconf_notify_affects_key(
    prefix: str,
    changes: list[str],
    target_key: str = DCONF_SHOW_BANNERS_KEY,
) -> bool:
    """Return True if a ``ca.desrt.dconf.Writer.Notify(prefix, changes, tag)`` touches ``target_key``."""
    if not prefix:
        prefix = "/"
    if not changes:
        return prefix == target_key or (prefix.endswith("/") and target_key.startswith(prefix))
    for change in changes:
        full = f"{prefix}{change}"
        if full == target_key:
            return True
        if full.endswith("/") and target_key.startswith(full):
            return True
    return False


def read_gnome_dnd() -> bool:
    """Read GNOME Do-Not-Disturb (``show-banners == false``) in-process via ``Gio.Settings``."""
    try:
        gi: Any = importlib.import_module("gi")
        gi.require_version("Gio", "2.0")
        Gio: Any = importlib.import_module("gi.repository.Gio")
        source = Gio.SettingsSchemaSource.get_default()
        if source is None:
            return False
        if source.lookup("org.gnome.desktop.notifications", True) is None:
            return False
        settings = Gio.Settings.new("org.gnome.desktop.notifications")
        return not bool(settings.get_boolean("show-banners"))
    except Exception:
        log.debug(
            "Could not read org.gnome.desktop.notifications show-banners via Gio", exc_info=True
        )
        return False


class DesktopDbusBackend:
    """Persistent single-connection, event-driven D-Bus client for GNOME Shell.

    Uses ONLY:
      - ``org.gnome.Mutter.IdleMonitor`` (``/org/gnome/Mutter/IdleMonitor/Core``)
      - ``org.gnome.ScreenSaver`` (``/org/gnome/ScreenSaver``)
      - ``org.freedesktop.Notifications`` (``/org/freedesktop/Notifications``)
      - ``ca.desrt.dconf.Writer`` (``/ca/desrt/dconf/Writer/user``) + ``Gio.Settings`` (DND)
    Never touches ``org.freedesktop.secrets`` or ``org.gnome.keyring``.
    """

    def __init__(
        self,
        *,
        afk_threshold_ms: int = DEFAULT_DESKTOP_IDLE_AFK_SECONDS * 1000,
        on_action: Callable[[int, str], Coroutine[Any, Any, None]] | None = None,
        on_closed: Callable[[int, int], Coroutine[Any, Any, None]] | None = None,
        on_lock_changed: Callable[[bool], Coroutine[Any, Any, None]] | None = None,
        on_presence_changed: Callable[[DesktopPresenceSnapshot], Coroutine[Any, Any, None]]
        | None = None,
        dnd_reader: Callable[[], bool] | None = None,
    ) -> None:
        self._afk_threshold_ms = max(1_000, int(afk_threshold_ms))
        self._on_action = on_action
        self._on_closed = on_closed
        self._on_lock_changed = on_lock_changed
        self._on_presence_changed = on_presence_changed
        self._dnd_reader = dnd_reader or read_gnome_dnd

        self._bus: Any = None
        self._dbus_iface: Any = None
        self._notif_iface: Any = None
        self._idle_iface: Any = None
        self._screensaver_iface: Any = None
        self._connected: bool = False

        self._locked: bool = False
        self._dnd: bool = False
        self._is_afk: bool = False
        self._idle_ms: int = 0
        self._idle_watch_id: int | None = None
        self._active_watch_id: int | None = None
        self._dconf_match_added: bool = False
        self._message_handler_added: bool = False
        self._last_emitted: tuple[bool, bool, bool, bool] | None = None
        self._watch_lock = asyncio.Lock()
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def set_callbacks(
        self,
        *,
        on_action: Callable[[int, str], Coroutine[Any, Any, None]] | None = None,
        on_closed: Callable[[int, int], Coroutine[Any, Any, None]] | None = None,
        on_lock_changed: Callable[[bool], Coroutine[Any, Any, None]] | None = None,
        on_presence_changed: Callable[[DesktopPresenceSnapshot], Coroutine[Any, Any, None]]
        | None = None,
    ) -> None:
        """Attach missing event callbacks (preserves callbacks already provided at construction)."""
        if self._on_action is None and on_action is not None:
            self._on_action = on_action
        if self._on_closed is None and on_closed is not None:
            self._on_closed = on_closed
        if self._on_lock_changed is None and on_lock_changed is not None:
            self._on_lock_changed = on_lock_changed
        if self._on_presence_changed is None and on_presence_changed is not None:
            self._on_presence_changed = on_presence_changed

    @property
    def connected(self) -> bool:
        if not self._connected:
            return False
        if self._bus is not None and not bool(getattr(self._bus, "connected", True)):
            self._connected = False
            return False
        return True

    @property
    def bus(self) -> Any:
        return self._bus

    @property
    def dbus_iface(self) -> Any:
        return self._dbus_iface

    async def add_match(self, rule: str) -> bool:
        """Register an additional D-Bus signal match rule on the persistent session bus."""
        if self._dbus_iface is None:
            return False
        try:
            await self._dbus_iface.call_add_match(rule)
            return True
        except Exception as exc:
            log.debug("D-Bus AddMatch failed for %s: %s", rule, exc)
            return False

    async def remove_match(self, rule: str) -> None:
        """Remove a previously registered D-Bus signal match rule."""
        if self._dbus_iface is None:
            return
        with contextlib.suppress(Exception):
            await self._dbus_iface.call_remove_match(rule)

    def add_message_handler(self, handler: Callable[[Any], Any]) -> bool:
        """Attach a low-level message handler to the persistent session bus."""
        if self._bus is None or not hasattr(self._bus, "add_message_handler"):
            return False
        self._bus.add_message_handler(handler)
        return True

    def remove_message_handler(self, handler: Callable[[Any], Any]) -> None:
        """Detach a low-level message handler from the persistent session bus."""
        if self._bus is None or not hasattr(self._bus, "remove_message_handler"):
            return
        with contextlib.suppress(Exception):
            self._bus.remove_message_handler(handler)

    @property
    def idle_watch_id(self) -> int | None:
        return self._idle_watch_id

    @property
    def active_watch_id(self) -> int | None:
        return self._active_watch_id

    def presence_snapshot(self) -> DesktopPresenceSnapshot:
        """Build the current presence snapshot from event-driven internal state."""
        connected = self.connected
        if not connected:
            return DesktopPresenceSnapshot(
                active=False,
                idle_ms=0,
                locked=False,
                dnd=False,
                connected=False,
            )
        active = (not self._locked) and (not self._dnd) and (not self._is_afk)
        return DesktopPresenceSnapshot(
            active=active,
            idle_ms=self._idle_ms,
            locked=self._locked,
            dnd=self._dnd,
            connected=True,
        )

    def _spawn_task(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _mark_disconnected_if_broken(self, exc: Exception) -> None:
        if self._bus is not None and not bool(getattr(self._bus, "connected", True)):
            self._connected = False
        elif isinstance(exc, (OSError, EOFError, ConnectionError)):
            self._connected = False

    async def _create_message_bus(self) -> Any:
        from dbus_fast.aio import MessageBus

        return await MessageBus().connect()

    async def connect(self) -> bool:
        """Connect to the host session D-Bus, read initial state, and subscribe to GNOME signals."""
        try:
            bus = await self._create_message_bus()
        except Exception as exc:
            log.warning("Failed to connect to host session D-Bus: %s", exc)
            self._connected = False
            return False

        try:
            self._bus = bus

            # Notifications (persistent connection for unicast ActionInvoked/NotificationClosed)
            n_intro = await bus.introspect(
                "org.freedesktop.Notifications", "/org/freedesktop/Notifications"
            )
            n_proxy = bus.get_proxy_object(
                "org.freedesktop.Notifications", "/org/freedesktop/Notifications", n_intro
            )
            self._notif_iface = n_proxy.get_interface("org.freedesktop.Notifications")
            self._notif_iface.on_action_invoked(self._handle_action_invoked)
            self._notif_iface.on_notification_closed(self._handle_notification_closed)

            # GNOME ScreenSaver (lock state)
            try:
                s_intro = await bus.introspect("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver")
                s_proxy = bus.get_proxy_object(
                    "org.gnome.ScreenSaver", "/org/gnome/ScreenSaver", s_intro
                )
                self._screensaver_iface = s_proxy.get_interface("org.gnome.ScreenSaver")
                self._screensaver_iface.on_active_changed(self._handle_lock_changed)
            except Exception as exc:
                log.warning("GNOME ScreenSaver unavailable: %s", exc)
                self._screensaver_iface = None

            # dconf Notify D-Bus signal for show-banners (DND) changes
            try:
                d_intro = await bus.introspect("org.freedesktop.DBus", "/org/freedesktop/DBus")
                d_proxy = bus.get_proxy_object(
                    "org.freedesktop.DBus", "/org/freedesktop/DBus", d_intro
                )
                self._dbus_iface = d_proxy.get_interface("org.freedesktop.DBus")
                await self._dbus_iface.call_add_match(DCONF_NOTIFY_MATCH_RULE)
                self._dconf_match_added = True
                bus.add_message_handler(self._handle_dbus_message)
                self._message_handler_added = True
            except Exception as exc:
                log.warning("dconf D-Bus DND monitor unavailable: %s", exc)
                self._dbus_iface = None
                self._dconf_match_added = False
                self._message_handler_added = False

            # GNOME Mutter IdleMonitor (event-driven idle & user-active watches)
            try:
                i_intro = await bus.introspect(
                    "org.gnome.Mutter.IdleMonitor", "/org/gnome/Mutter/IdleMonitor/Core"
                )
                i_proxy = bus.get_proxy_object(
                    "org.gnome.Mutter.IdleMonitor", "/org/gnome/Mutter/IdleMonitor/Core", i_intro
                )
                self._idle_iface = i_proxy.get_interface("org.gnome.Mutter.IdleMonitor")
                self._idle_iface.on_watch_fired(self._handle_watch_fired)
            except Exception as exc:
                log.warning("GNOME Mutter IdleMonitor unavailable: %s", exc)
                self._idle_iface = None

            self._connected = True
            await self._initialize_presence_state()
            log.info("Connected to host GNOME session D-Bus (event-driven)")
            return True
        except Exception as exc:
            log.warning("Failed to initialize host session D-Bus interfaces: %s", exc)
            await self.disconnect()
            return False

    async def _initialize_presence_state(self) -> None:
        """Read initial lock/DND/idle values once and arm the initial Mutter idle watch."""
        self._locked = await self.is_locked()
        self._dnd = await self.is_dnd()
        self._idle_ms = await self.get_idle_ms()
        self._is_afk = self._idle_ms >= self._afk_threshold_ms

        async with self._watch_lock:
            await self._clear_watches_locked()
            if self._idle_iface is not None:
                if self._is_afk:
                    self._active_watch_id = await self._add_user_active_watch_locked()
                else:
                    self._idle_watch_id = await self._add_idle_watch_locked(self._afk_threshold_ms)

        snap = self.presence_snapshot()
        self._last_emitted = (snap.active, snap.locked, snap.dnd, snap.connected)

    async def refresh_presence(self) -> DesktopPresenceSnapshot:
        """Return current presence snapshot (reading initial values if not yet synced)."""
        if not self.connected:
            return self.presence_snapshot()
        if self._last_emitted is None:
            self._locked = await self.is_locked()
            self._dnd = await self.is_dnd()
            self._idle_ms = await self.get_idle_ms()
            self._is_afk = self._idle_ms >= self._afk_threshold_ms
        return self.presence_snapshot()

    async def _add_idle_watch_locked(self, interval_ms: int) -> int | None:
        if self._idle_iface is None:
            return None
        try:
            return int(await self._idle_iface.call_add_idle_watch(int(interval_ms)))
        except Exception as exc:
            self._mark_disconnected_if_broken(exc)
            log.warning("IdleMonitor.AddIdleWatch(%s) failed: %s", interval_ms, exc)
            return None

    async def _add_user_active_watch_locked(self) -> int | None:
        if self._idle_iface is None:
            return None
        try:
            return int(await self._idle_iface.call_add_user_active_watch())
        except Exception as exc:
            self._mark_disconnected_if_broken(exc)
            log.warning("IdleMonitor.AddUserActiveWatch() failed: %s", exc)
            return None

    async def _remove_watch_locked(self, watch_id: int | None) -> None:
        if watch_id is None or self._idle_iface is None:
            return
        with contextlib.suppress(Exception):
            await self._idle_iface.call_remove_watch(int(watch_id))

    async def _clear_watches_locked(self) -> None:
        idle_id = self._idle_watch_id
        active_id = self._active_watch_id
        self._idle_watch_id = None
        self._active_watch_id = None
        await self._remove_watch_locked(idle_id)
        await self._remove_watch_locked(active_id)

    async def disconnect(self) -> None:
        """Tear down idle watches, D-Bus match rules, background tasks, and disconnect."""
        self._connected = False
        async with self._watch_lock:
            await self._clear_watches_locked()

        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        if self._bg_tasks:
            with contextlib.suppress(Exception):
                await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        self._bg_tasks.clear()

        if self._bus is not None:
            if self._message_handler_added:
                with contextlib.suppress(Exception):
                    self._bus.remove_message_handler(self._handle_dbus_message)
                self._message_handler_added = False
            if self._dconf_match_added and self._dbus_iface is not None:
                with contextlib.suppress(Exception):
                    await self._dbus_iface.call_remove_match(DCONF_NOTIFY_MATCH_RULE)
                self._dconf_match_added = False
            with contextlib.suppress(Exception):
                self._bus.disconnect()

        self._bus = None
        self._dbus_iface = None
        self._notif_iface = None
        self._idle_iface = None
        self._screensaver_iface = None
        self._last_emitted = None

    async def _emit_presence_if_changed(self, *, force: bool = False) -> None:
        snap = self.presence_snapshot()
        state_key = (snap.active, snap.locked, snap.dnd, snap.connected)
        if not force and state_key == self._last_emitted:
            return
        self._last_emitted = state_key
        if self._on_presence_changed is not None:
            await self._on_presence_changed(snap)

    def _handle_action_invoked(self, nid: int, action_key: str) -> None:
        if self._on_action is not None:
            self._spawn_task(self._on_action(int(nid), str(action_key)))

    def _handle_notification_closed(self, nid: int, reason: int) -> None:
        if self._on_closed is not None:
            self._spawn_task(self._on_closed(int(nid), int(reason)))

    def _handle_lock_changed(self, active: bool) -> None:
        self._spawn_task(self._process_lock_changed(bool(active)))

    async def _process_lock_changed(self, locked: bool) -> None:
        self._locked = bool(locked)
        if self._on_lock_changed is not None:
            await self._on_lock_changed(self._locked)
        await self._emit_presence_if_changed()

    def _handle_watch_fired(self, watch_id: int) -> None:
        self._spawn_task(self._process_watch_fired(int(watch_id)))

    async def _process_watch_fired(self, watch_id: int) -> None:
        handled = False
        async with self._watch_lock:
            if self._idle_watch_id is not None and watch_id == self._idle_watch_id:
                old_id = self._idle_watch_id
                self._idle_watch_id = None
                await self._remove_watch_locked(old_id)
                self._is_afk = True
                self._idle_ms = self._afk_threshold_ms
                if self._active_watch_id is None:
                    self._active_watch_id = await self._add_user_active_watch_locked()
                handled = True
            elif self._active_watch_id is not None and watch_id == self._active_watch_id:
                self._active_watch_id = None
                self._is_afk = False
                self._idle_ms = 0
                if self._idle_watch_id is None:
                    self._idle_watch_id = await self._add_idle_watch_locked(self._afk_threshold_ms)
                handled = True

        if handled:
            await self._emit_presence_if_changed()

    def _handle_dbus_message(self, msg: Any) -> bool | None:
        """Low-level ``dbus_fast`` message handler capturing ``ca.desrt.dconf.Writer.Notify``."""
        try:
            from dbus_fast import MessageType

            if getattr(msg, "message_type", None) != MessageType.SIGNAL:
                return None
            if getattr(msg, "interface", None) != DCONF_WRITER_INTERFACE:
                return None
            if getattr(msg, "member", None) != "Notify":
                return None
            body = getattr(msg, "body", None) or []
            if len(body) < 2:
                return None
            prefix = str(body[0])
            raw_changes = body[1]
            changes = (
                [str(c) for c in raw_changes] if isinstance(raw_changes, (list, tuple)) else []
            )
            tag = str(body[2]) if len(body) > 2 else ""
            self._handle_dconf_notify(prefix, changes, tag)
        except Exception:
            log.debug("Failed to process D-Bus dconf Notify signal", exc_info=True)
        return None

    def _handle_dconf_notify(self, prefix: str, changes: list[str], tag: str = "") -> None:
        del tag
        if dconf_notify_affects_key(prefix, changes, DCONF_SHOW_BANNERS_KEY):
            self._spawn_task(self._process_dnd_changed())

    async def _process_dnd_changed(self) -> None:
        self._dnd = await self.is_dnd()
        await self._emit_presence_if_changed()

    async def get_idle_ms(self) -> int:
        if self._idle_iface is None:
            return 0
        try:
            val = await self._idle_iface.call_get_idletime()
            return max(0, int(val))
        except Exception as exc:
            self._mark_disconnected_if_broken(exc)
            log.debug("GetIdletime failed: %s", exc)
            return 0

    async def is_locked(self) -> bool:
        if self._screensaver_iface is None:
            return False
        try:
            val = await self._screensaver_iface.call_get_active()
            return bool(val)
        except Exception as exc:
            self._mark_disconnected_if_broken(exc)
            log.debug("ScreenSaver.GetActive failed: %s", exc)
            return False

    async def is_dnd(self) -> bool:
        """Read GNOME Do-Not-Disturb (``show-banners == false``) via ``Gio.Settings``."""
        try:
            return bool(self._dnd_reader())
        except Exception:
            return False

    async def notify(
        self,
        *,
        title: str,
        body: str,
        urgency: str = "normal",
        app_icon: str = "dialog-information",
        actions: list[tuple[str, str]] | None = None,
        replaces_id: int = 0,
        image_path: str | None = None,
        resident: bool = False,
        expire_timeout: int | None = None,
    ) -> int:
        if self._notif_iface is None:
            raise RuntimeError("D-Bus Notifications interface not connected")
        from dbus_fast import Variant

        flat_actions: list[str] = []
        for aid, label in actions or []:
            flat_actions.extend([str(aid), str(label)])

        norm_urgency = str(urgency or "normal").strip().lower()
        urg_byte = 2 if norm_urgency == "critical" else (0 if norm_urgency == "low" else 1)
        eff_resident = bool(resident) or norm_urgency == "critical"

        hints: dict[str, Any] = {
            "urgency": Variant("y", urg_byte),
            "desktop-entry": Variant("s", "mypai"),
        }
        if eff_resident:
            hints["resident"] = Variant("b", True)
        if image_path:
            hints["image-path"] = Variant("s", str(image_path))

        eff_timeout = (
            int(expire_timeout)
            if expire_timeout is not None
            else (0 if (norm_urgency == "critical" or eff_resident) else 5000)
        )
        eff_replaces = max(0, int(replaces_id or 0))
        try:
            nid = await self._notif_iface.call_notify(
                "MyPAI",
                eff_replaces,
                app_icon or "dialog-information",
                title,
                body,
                flat_actions,
                hints,
                eff_timeout,
            )
        except Exception as exc:
            self._mark_disconnected_if_broken(exc)
            raise
        return int(nid)

    async def close_notification(self, notification_id: int) -> None:
        if self._notif_iface is None:
            return
        with contextlib.suppress(Exception):
            await self._notif_iface.call_close_notification(int(notification_id))

    async def show_banner(
        self,
        text: str,
        *,
        title: str = "",
        level: str = "info",
        duration_ms: int = 4500,
        source: str = "gateway",
    ) -> dict[str, Any]:
        """Forward a Bauchbinde lower-third banner trigger to GNOME ``mypai@mypai`` over D-Bus.

        Gracefully returns ``displayed=False`` when GNOME Shell or ``mypai@mypai`` is unavailable
        (e.g. headless environments or extension disabled).
        """
        if self._bus is None or not hasattr(self._bus, "call"):
            return {
                "ok": True,
                "displayed": False,
                "reason": "gnome_extension_unavailable",
            }
        try:
            from dbus_fast import Message, MessageFlag, MessageType

            msg = Message(
                destination="org.gnome.Shell",
                path="/org/mypai/Shell",
                interface="org.mypai.Shell",
                member="ShowBanner",
                signature="sssus",
                body=[
                    str(text),
                    str(title),
                    str(level),
                    max(1000, min(60000, int(duration_ms))),
                    str(source),
                ],
                flags=MessageFlag.NO_AUTOSTART,
            )
            reply = await asyncio.wait_for(self._bus.call(msg), timeout=2.0)
            if getattr(reply, "message_type", None) == MessageType.METHOD_RETURN:
                body = getattr(reply, "body", None) or []
                displayed = bool(body[0]) if body else True
                return {
                    "ok": True,
                    "displayed": displayed,
                    "reason": "shown" if displayed else "paused_or_disabled",
                }
            err_name = str(getattr(reply, "error_name", "") or "dbus_error")
            return {
                "ok": True,
                "displayed": False,
                "reason": "gnome_extension_unavailable",
                "detail": err_name,
            }
        except Exception as exc:
            log.debug("GNOME Shell ShowBanner D-Bus call unavailable: %s", exc)
            return {
                "ok": True,
                "displayed": False,
                "reason": "gnome_extension_unavailable",
            }
