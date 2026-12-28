"""Native Freedesktop StatusNotifierItem (SNI) symbolic tray icon and DBusMenu for mypai-desktop-bridge.

Exposes ``org.kde.StatusNotifierItem`` (at ``/StatusNotifierItem``) and
``com.canonical.dbusmenu`` (at ``/MenuBar``) directly over the existing host
``dbus-fast`` session bus connection — zero new daemon and zero GTK3 dependency.

Fails gracefully (logs once, never crashes the bridge) if the GNOME Shell
AppIndicator / KStatusNotifierItem extension (``org.kde.StatusNotifierWatcher``)
is absent, and automatically re-registers if the watcher appears later.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

log = logging.getLogger("mypai.desktop.tray")

SNI_OBJECT_PATH = "/StatusNotifierItem"
SNI_INTERFACE = "org.kde.StatusNotifierItem"
SNI_WATCHER_BUS_NAME = "org.kde.StatusNotifierWatcher"
SNI_WATCHER_OBJECT_PATH = "/StatusNotifierWatcher"
SNI_WATCHER_INTERFACE = "org.kde.StatusNotifierWatcher"

DBUSMENU_OBJECT_PATH = "/MenuBar"
DBUSMENU_INTERFACE = "com.canonical.dbusmenu"

DBUS_BUS_NAME = "org.freedesktop.DBus"
DBUS_OBJECT_PATH = "/org/freedesktop/DBus"
DBUS_INTERFACE = "org.freedesktop.DBus"

SNI_WATCHER_MATCH_RULE = (
    f"type='signal',sender='{DBUS_BUS_NAME}',interface='{DBUS_INTERFACE}',"
    f"member='NameOwnerChanged',arg0='{SNI_WATCHER_BUS_NAME}'"
)

TrayVisualState = Literal["idle", "attention_pending", "urgent", "dnd", "recording"]
RoutingMode = Literal["auto", "desktop", "mobile", "dnd"]

# Monochrome Freedesktop/Adwaita -symbolic icon names (mypai-symbolic installed to hicolor)
TRAY_STATE_ICONS: dict[TrayVisualState, str] = {
    "idle": "mypai-symbolic",
    "attention_pending": "mail-unread-symbolic",
    "urgent": "dialog-warning-symbolic",
    "dnd": "notifications-disabled-symbolic",
    "recording": "media-record-symbolic",
}

# Stable DBusMenu item IDs pointing cleanly to mypai-dropdown / WebUI (zero legacy attention GUI)
MENU_ID_ROOT = 0
MENU_ID_DROPDOWN = 1
MENU_ID_INBOX = 2
MENU_ID_BOARD = 3
MENU_ID_CAPTURE = 4
MENU_ID_SEP_1 = 5
MENU_ID_CAPTURE_WISH = 6
MENU_ID_ROUTING_AUTO = 10
MENU_ID_ROUTING_DESKTOP = 11
MENU_ID_ROUTING_MOBILE = 12
MENU_ID_ROUTING_DND = 13
MENU_ID_SEP_2 = 14
MENU_ID_WEBUI = 20
MENU_ID_DICTATE = 21
MENU_ID_VOICE_NOTE = 22
MENU_ID_VOICE_LIVE = 23

ROUTING_MENU_ID_TO_MODE: dict[int, RoutingMode] = {
    MENU_ID_ROUTING_AUTO: "auto",
    MENU_ID_ROUTING_DESKTOP: "desktop",
    MENU_ID_ROUTING_MOBILE: "mobile",
    MENU_ID_ROUTING_DND: "dnd",
}

_WATCHER_ABSENT_ERRORS: frozenset[str] = frozenset(
    {
        "org.freedesktop.DBus.Error.ServiceUnknown",
        "org.freedesktop.DBus.Error.NameHasNoOwner",
        "org.freedesktop.DBus.Error.UnknownObject",
        "org.freedesktop.DBus.Error.UnknownMethod",
    }
)

__all__ = [
    "DBUSMENU_INTERFACE",
    "DBUSMENU_OBJECT_PATH",
    "MENU_ID_BOARD",
    "MENU_ID_CAPTURE",
    "MENU_ID_CAPTURE_WISH",
    "MENU_ID_DICTATE",
    "MENU_ID_DROPDOWN",
    "MENU_ID_INBOX",
    "MENU_ID_ROOT",
    "MENU_ID_ROUTING_AUTO",
    "MENU_ID_ROUTING_DESKTOP",
    "MENU_ID_ROUTING_DND",
    "MENU_ID_ROUTING_MOBILE",
    "MENU_ID_SEP_1",
    "MENU_ID_SEP_2",
    "MENU_ID_VOICE_LIVE",
    "MENU_ID_VOICE_NOTE",
    "MENU_ID_WEBUI",
    "ROUTING_MENU_ID_TO_MODE",
    "SNI_INTERFACE",
    "SNI_OBJECT_PATH",
    "SNI_WATCHER_BUS_NAME",
    "SNI_WATCHER_INTERFACE",
    "SNI_WATCHER_MATCH_RULE",
    "SNI_WATCHER_OBJECT_PATH",
    "StatusNotifierTray",
    "TRAY_STATE_ICONS",
    "TrayCallbacks",
    "TrayState",
    "TrayVisualState",
    "build_menu_items",
    "format_routing_summary",
    "format_tooltip_subtitle",
    "resolve_visual_state",
]


@dataclass(frozen=True)
class TrayState:
    """Strictly non-PII tray state used to render symbolic icons, tooltip, and DBusMenu."""

    attention_count: int = 0
    urgent_count: int = 0
    ap_count: int = 0
    ak_count: int = 0
    in_count: int = 0
    routing_mode: RoutingMode = "auto"
    preferred_channel: str = "desktop"
    desktop_dnd: bool = False
    recording: bool = False
    voice_note_recording: bool = False
    working: bool = False

    def visual_state(self) -> TrayVisualState:
        return resolve_visual_state(self)

    def icon_name(self) -> str:
        return TRAY_STATE_ICONS[self.visual_state()]


@dataclass
class TrayCallbacks:
    """Async action callbacks invoked when the user activates the SNI icon or DBusMenu items."""

    on_toggle_dropdown: Callable[[], Awaitable[Any]] | None = None
    on_open_inbox_dropdown: Callable[[], Awaitable[Any]] | None = None
    on_open_voice_live: Callable[[], Awaitable[Any]] | None = None
    on_open_webui: Callable[[str], Awaitable[Any]] | None = None
    on_capture_screen: Callable[[], Awaitable[Any]] | None = None
    on_capture_wish: Callable[[], Awaitable[Any]] | None = None
    on_set_routing_mode: Callable[[RoutingMode], Awaitable[Any]] | None = None
    on_toggle_dictation: Callable[[], Awaitable[Any]] | None = None
    on_toggle_voice_note: Callable[[], Awaitable[Any]] | None = None
    on_refresh_state: Callable[[], Awaitable[Any]] | None = None


def resolve_visual_state(state: TrayState) -> TrayVisualState:
    """Compute symbolic tray icon state with priority: recording > urgent > dnd > attention > idle."""
    if state.recording or state.voice_note_recording:
        return "recording"
    if state.urgent_count > 0:
        return "urgent"
    if state.routing_mode == "dnd" or state.desktop_dnd:
        return "dnd"
    if state.attention_count > 0:
        return "attention_pending"
    return "idle"


def format_routing_summary(routing_mode: RoutingMode, preferred_channel: str = "desktop") -> str:
    """Return a concise non-PII label describing the active routing mode."""
    eff_chan = (
        "Mobile"
        if str(preferred_channel).strip().lower() in ("messenger", "mobile", "signal")
        else "Desktop"
    )
    if routing_mode == "auto":
        return f"Auto ({eff_chan})"
    if routing_mode == "desktop":
        return "Desktop"
    if routing_mode == "mobile":
        return "Mobile"
    return "DND"


def format_tooltip_subtitle(state: TrayState) -> str:
    """Build strictly non-PII tooltip text containing counts and routing/recording state only."""
    routing_lbl = format_routing_summary(state.routing_mode, state.preferred_channel)
    if state.voice_note_recording:
        return f"Voice note recording · Routing: {routing_lbl}"
    if state.recording:
        return f"Dictation recording · Routing: {routing_lbl}"
    if state.urgent_count > 0:
        return (
            f"{state.attention_count} open ({state.urgent_count} urgent) · Routing: {routing_lbl}"
        )
    if state.routing_mode == "dnd" or state.desktop_dnd:
        if state.attention_count > 0:
            return f"Do Not Disturb ({state.attention_count} open)"
        return "Do Not Disturb"
    if state.attention_count > 0:
        return f"{state.attention_count} open · Routing: {routing_lbl}"
    return f"Idle · Routing: {routing_lbl}"


def build_menu_items(state: TrayState) -> list[tuple[int, dict[str, Any]]]:
    """Build ordered ``com.canonical.dbusmenu`` entries (plain Python values, strictly non-PII)."""
    eff_chan = (
        "Mobile"
        if str(state.preferred_channel).strip().lower() in ("messenger", "mobile", "signal")
        else "Desktop"
    )
    dictate_label = (
        "Stop Dictation (Ctrl+Alt+Space)" if state.recording else "Dictate (Ctrl+Alt+Space)"
    )
    voice_note_label = (
        "Stop Voice Note (Super+Shift+E)"
        if state.voice_note_recording
        else "Record Voice Note (Super+Shift+E)"
    )
    open_count = max(0, int(state.attention_count))
    inbox_label = f"Approvals & Inbox ({open_count})" if open_count > 0 else "Approvals & Inbox"
    items: list[tuple[int, dict[str, Any]]] = [
        (
            MENU_ID_DROPDOWN,
            {
                "label": "Unified Chat (Super+Shift+Y)",
                "enabled": True,
                "visible": True,
                "icon-name": "dialog-warning-symbolic"
                if state.urgent_count > 0
                else ("mail-unread-symbolic" if state.attention_count > 0 else "mypai-symbolic"),
            },
        ),
        (
            MENU_ID_INBOX,
            {
                "label": inbox_label,
                "enabled": True,
                "visible": True,
                "icon-name": "mail-unread-symbolic" if open_count > 0 else "mypai-symbolic",
            },
        ),
        (
            MENU_ID_BOARD,
            {
                "label": "Work Board",
                "enabled": True,
                "visible": True,
            },
        ),
        (
            MENU_ID_CAPTURE,
            {
                "label": "Screen Capture",
                "enabled": True,
                "visible": True,
            },
        ),
        (
            MENU_ID_CAPTURE_WISH,
            {
                "label": "Capture UI Wish",
                "enabled": True,
                "visible": True,
                "icon-name": "document-edit-symbolic",
            },
        ),
        (
            MENU_ID_SEP_1,
            {
                "type": "separator",
                "visible": True,
            },
        ),
        (
            MENU_ID_ROUTING_AUTO,
            {
                "label": f"Routing: Auto ({eff_chan})",
                "enabled": True,
                "visible": True,
                "toggle-type": "radio",
                "toggle-state": 1 if state.routing_mode == "auto" else 0,
            },
        ),
        (
            MENU_ID_ROUTING_DESKTOP,
            {
                "label": "Routing: Desktop",
                "enabled": True,
                "visible": True,
                "toggle-type": "radio",
                "toggle-state": 1 if state.routing_mode == "desktop" else 0,
            },
        ),
        (
            MENU_ID_ROUTING_MOBILE,
            {
                "label": "Routing: Mobile",
                "enabled": True,
                "visible": True,
                "toggle-type": "radio",
                "toggle-state": 1 if state.routing_mode == "mobile" else 0,
            },
        ),
        (
            MENU_ID_ROUTING_DND,
            {
                "label": "Routing: DND",
                "enabled": True,
                "visible": True,
                "toggle-type": "radio",
                "toggle-state": 1 if state.routing_mode == "dnd" else 0,
            },
        ),
        (
            MENU_ID_SEP_2,
            {
                "type": "separator",
                "visible": True,
            },
        ),
        (
            MENU_ID_WEBUI,
            {
                "label": "Open Full Browser",
                "enabled": True,
                "visible": True,
            },
        ),
        (
            MENU_ID_DICTATE,
            {
                "label": dictate_label,
                "enabled": True,
                "visible": True,
                "icon-name": "media-record-symbolic"
                if state.recording
                else "microphone-sensitivity-high-symbolic",
            },
        ),
        (
            MENU_ID_VOICE_NOTE,
            {
                "label": voice_note_label,
                "enabled": True,
                "visible": True,
                "icon-name": "media-record-symbolic"
                if state.voice_note_recording
                else "audio-input-microphone-symbolic",
            },
        ),
        (
            MENU_ID_VOICE_LIVE,
            {
                "label": "Live Voice Chat (Super+Shift+C)",
                "enabled": True,
                "visible": True,
                "icon-name": "audio-headset-symbolic",
            },
        ),
    ]
    return items


def _to_dbus_variant_props(props: dict[str, Any]) -> dict[str, Any]:
    from dbus_fast import Variant

    out: dict[str, Any] = {}
    for key, val in props.items():
        if isinstance(val, bool):
            out[key] = Variant("b", val)
        elif isinstance(val, int):
            out[key] = Variant("i", val)
        else:
            out[key] = Variant("s", str(val))
    return out


def _filter_props(props: dict[str, Any], names: list[str] | tuple[str, ...]) -> dict[str, Any]:
    if not names:
        return dict(props)
    wanted = set(names)
    return {k: v for k, v in props.items() if k in wanted}


def _dbus_sig(ret: str | None = None, **params: str) -> Callable[[Any], Any]:
    """Attach D-Bus signature strings to ``__annotations__`` cleanly for ``dbus-fast``."""

    def _wrap(fn: Any) -> Any:
        ann = dict(params)
        if ret is not None:
            ann["return"] = ret
        fn.__annotations__ = ann
        return fn

    return _wrap


def _create_dbus_interfaces(tray: StatusNotifierTray) -> tuple[Any, Any]:
    """Build ``dbus_fast`` ``ServiceInterface`` objects for SNI and DBusMenu lazily."""
    from dbus_fast import Variant
    from dbus_fast.service import PropertyAccess, ServiceInterface, dbus_property, method, signal

    class _StatusNotifierItemInterface(ServiceInterface):
        def __init__(self) -> None:
            super().__init__(SNI_INTERFACE)

        @dbus_property(access=PropertyAccess.READ)
        @_dbus_sig("s")
        def Category(self) -> str:
            return "ApplicationStatus"

        @dbus_property(access=PropertyAccess.READ)
        @_dbus_sig("s")
        def Id(self) -> str:
            return "mypai"

        @dbus_property(access=PropertyAccess.READ)
        @_dbus_sig("s")
        def Title(self) -> str:
            return "MyPAI"

        @dbus_property(access=PropertyAccess.READ)
        @_dbus_sig("s")
        def Status(self) -> str:
            vis = tray.state.visual_state()
            return "NeedsAttention" if vis in ("urgent", "recording") else "Active"

        @dbus_property(access=PropertyAccess.READ)
        @_dbus_sig("u")
        def WindowId(self) -> int:
            return 0

        @dbus_property(access=PropertyAccess.READ)
        @_dbus_sig("s")
        def IconName(self) -> str:
            return tray.state.icon_name()

        @dbus_property(access=PropertyAccess.READ)
        @_dbus_sig("a(iiay)")
        def IconPixmap(self) -> list[Any]:
            return []

        @dbus_property(access=PropertyAccess.READ)
        @_dbus_sig("s")
        def OverlayIconName(self) -> str:
            return ""

        @dbus_property(access=PropertyAccess.READ)
        @_dbus_sig("a(iiay)")
        def OverlayIconPixmap(self) -> list[Any]:
            return []

        @dbus_property(access=PropertyAccess.READ)
        @_dbus_sig("s")
        def AttentionIconName(self) -> str:
            return TRAY_STATE_ICONS["urgent"]

        @dbus_property(access=PropertyAccess.READ)
        @_dbus_sig("a(iiay)")
        def AttentionIconPixmap(self) -> list[Any]:
            return []

        @dbus_property(access=PropertyAccess.READ)
        @_dbus_sig("s")
        def AttentionMovieName(self) -> str:
            return ""

        @dbus_property(access=PropertyAccess.READ)
        @_dbus_sig("(sa(iiay)ss)")
        def ToolTip(self) -> list[Any]:
            return [tray.state.icon_name(), [], "MyPAI", format_tooltip_subtitle(tray.state)]

        @dbus_property(access=PropertyAccess.READ)
        @_dbus_sig("b")
        def ItemIsMenu(self) -> bool:
            return False

        @dbus_property(access=PropertyAccess.READ)
        @_dbus_sig("o")
        def Menu(self) -> str:
            return DBUSMENU_OBJECT_PATH

        @dbus_property(access=PropertyAccess.READ)
        @_dbus_sig("s")
        def IconThemePath(self) -> str:
            return ""

        @method()
        @_dbus_sig(x="i", y="i")
        def Activate(self, x: int, y: int) -> None:
            del x, y
            tray.dispatch_menu_click(MENU_ID_DROPDOWN)

        @method()
        @_dbus_sig(x="i", y="i")
        def SecondaryActivate(self, x: int, y: int) -> None:
            del x, y
            tray.dispatch_menu_click(MENU_ID_WEBUI)

        @method()
        @_dbus_sig(x="i", y="i")
        def ContextMenu(self, x: int, y: int) -> None:
            del x, y

        @method()
        @_dbus_sig(delta="i", orientation="s")
        def Scroll(self, delta: int, orientation: str) -> None:
            del delta, orientation

        @signal()
        @_dbus_sig()
        def NewIcon(self) -> None:
            return None

        @signal()
        @_dbus_sig()
        def NewAttentionIcon(self) -> None:
            return None

        @signal()
        @_dbus_sig("s", status="s")
        def NewStatus(self, status: str) -> str:
            return status

        @signal()
        @_dbus_sig()
        def NewToolTip(self) -> None:
            return None

        @signal()
        @_dbus_sig()
        def NewTitle(self) -> None:
            return None

    class _DBusMenuInterface(ServiceInterface):
        def __init__(self) -> None:
            super().__init__(DBUSMENU_INTERFACE)

        @dbus_property(access=PropertyAccess.READ)
        @_dbus_sig("u")
        def Version(self) -> int:
            return 3

        @dbus_property(access=PropertyAccess.READ)
        @_dbus_sig("s")
        def TextDirection(self) -> str:
            return "ltr"

        @dbus_property(access=PropertyAccess.READ)
        @_dbus_sig("s")
        def Status(self) -> str:
            return "normal"

        @dbus_property(access=PropertyAccess.READ)
        @_dbus_sig("as")
        def IconThemePath(self) -> list[str]:
            return []

        @method()
        @_dbus_sig("u(ia{sv}av)", parentId="i", recursionDepth="i", propertyNames="as")
        def GetLayout(
            self,
            parentId: int,
            recursionDepth: int,
            propertyNames: list[str],
        ) -> list[Any]:
            return tray.get_menu_layout(
                parent_id=int(parentId),
                recursion_depth=int(recursionDepth),
                property_names=list(propertyNames),
            )

        @method()
        @_dbus_sig("a(ia{sv})", ids="ai", propertyNames="as")
        def GetGroupProperties(
            self,
            ids: list[int],
            propertyNames: list[str],
        ) -> list[list[Any]]:
            return tray.get_group_properties(
                ids=[int(x) for x in ids],
                property_names=list(propertyNames),
            )

        @method()
        @_dbus_sig("v", id="i", name="s")
        def GetProperty(self, id: int, name: str) -> Any:
            props = tray.get_item_properties(int(id))
            if name in props:
                return _to_dbus_variant_props({name: props[name]})[name]
            return Variant("s", "")

        @method()
        @_dbus_sig(id="i", eventId="s", data="v", timestamp="u")
        def Event(self, id: int, eventId: str, data: Any, timestamp: int) -> None:
            del data, timestamp
            if str(eventId) == "clicked":
                tray.dispatch_menu_click(int(id))

        @method()
        @_dbus_sig("ai", events="a(isvu)")
        def EventGroup(self, events: list[Any]) -> list[int]:
            for item_id, event_id, _data, _ts in events:
                if str(event_id) == "clicked":
                    tray.dispatch_menu_click(int(item_id))
            return []

        @method()
        @_dbus_sig("b", id="i")
        def AboutToShow(self, id: int) -> bool:
            if int(id) == MENU_ID_ROOT:
                tray.trigger_refresh()
            return False

        @method()
        @_dbus_sig("aiai", ids="ai")
        def AboutToShowGroup(self, ids: list[int]) -> list[list[int]]:
            if MENU_ID_ROOT in [int(x) for x in ids]:
                tray.trigger_refresh()
            return [[], []]

        @signal()
        @_dbus_sig("ui", revision="u", parent="i")
        def LayoutUpdated(self, revision: int, parent: int) -> list[int]:
            return [revision, parent]

        @signal()
        @_dbus_sig("a(ia{sv})a(ias)", updatedProps="a(ia{sv})", removedProps="a(ias)")
        def ItemsPropertiesUpdated(
            self,
            updatedProps: list[Any],
            removedProps: list[Any],
        ) -> list[Any]:
            return [updatedProps, removedProps]

        @signal()
        @_dbus_sig("iu", id="i", timestamp="u")
        def ItemActivationRequested(self, id: int, timestamp: int) -> list[int]:
            return [id, timestamp]

    return _StatusNotifierItemInterface(), _DBusMenuInterface()


class StatusNotifierTray:
    """Native Freedesktop SNI + DBusMenu controller hosted inside ``mypai-desktop-bridge``."""

    def __init__(
        self,
        *,
        callbacks: TrayCallbacks | None = None,
        bus_name: str | None = None,
        timeout: float = 2.0,
    ) -> None:
        self._callbacks = callbacks or TrayCallbacks()
        self._bus_name = bus_name or f"org.kde.StatusNotifierItem-{os.getpid()}-1"
        self._timeout = max(0.2, float(timeout))
        self._state = TrayState()
        self._revision: int = 1

        self._bus: Any = None
        self._match_adder: Callable[[str], Awaitable[bool]] | None = None
        self._match_remover: Callable[[str], Awaitable[None]] | None = None
        self._sni_iface: Any = None
        self._menu_iface: Any = None
        self._exported: bool = False
        self._name_requested: bool = False
        self._registered: bool = False
        self._watcher_match_added: bool = False
        self._handler_attached: bool = False
        self._warned_watcher_missing: bool = False
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    @property
    def state(self) -> TrayState:
        return self._state

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def bus_name(self) -> str:
        return self._bus_name

    @property
    def registered(self) -> bool:
        return self._registered

    @property
    def exported(self) -> bool:
        return self._exported

    def set_callbacks(self, callbacks: TrayCallbacks) -> None:
        self._callbacks = callbacks

    def _spawn_task(self, coro: Awaitable[Any]) -> asyncio.Task[Any] | None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None

        async def _runner() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("SNI tray background action failed", exc_info=True)

        task = loop.create_task(_runner())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def get_item_properties(self, item_id: int) -> dict[str, Any]:
        if item_id == MENU_ID_ROOT:
            return {"children-display": "submenu"}
        for mid, props in build_menu_items(self._state):
            if mid == item_id:
                return dict(props)
        return {}

    def get_group_properties(
        self,
        *,
        ids: list[int],
        property_names: list[str] | None = None,
    ) -> list[list[Any]]:
        names = list(property_names or [])
        all_items = dict(build_menu_items(self._state))
        all_items[MENU_ID_ROOT] = {"children-display": "submenu"}
        target_ids = ids if ids else list(all_items.keys())
        out: list[list[Any]] = []
        for mid in target_ids:
            if mid in all_items:
                filtered = _filter_props(all_items[mid], names)
                out.append([mid, _to_dbus_variant_props(filtered)])
        return out

    def get_menu_layout(
        self,
        *,
        parent_id: int = MENU_ID_ROOT,
        recursion_depth: int = -1,
        property_names: list[str] | None = None,
    ) -> list[Any]:
        """Return ``[revision, [id, props, children_variants]]`` matching ``u(ia{sv}av)``."""
        from dbus_fast import Variant

        names = list(property_names or [])
        if parent_id != MENU_ID_ROOT:
            props = _filter_props(self.get_item_properties(parent_id), names)
            return [self._revision, [parent_id, _to_dbus_variant_props(props), []]]

        root_props = _filter_props({"children-display": "submenu"}, names)
        children: list[Any] = []
        if recursion_depth != 0:
            for mid, raw_props in build_menu_items(self._state):
                filtered = _filter_props(raw_props, names)
                children.append(Variant("(ia{sv}av)", [mid, _to_dbus_variant_props(filtered), []]))
        return [self._revision, [MENU_ID_ROOT, _to_dbus_variant_props(root_props), children]]

    def trigger_refresh(self) -> None:
        if self._callbacks.on_refresh_state is not None:
            self._spawn_task(self._callbacks.on_refresh_state())

    def dispatch_menu_click(self, item_id: int) -> None:
        """Schedule the configured async bridge callback for a DBusMenu item ID."""
        self._spawn_task(self.handle_menu_click(item_id))

    async def handle_menu_click(self, item_id: int) -> bool:
        """Execute the bridge action mapped to *item_id*. Returns True if handled."""
        if item_id == MENU_ID_DROPDOWN:
            if self._callbacks.on_toggle_dropdown is not None:
                await self._callbacks.on_toggle_dropdown()
                return True
            return False
        if item_id == MENU_ID_INBOX:
            if self._callbacks.on_open_inbox_dropdown is not None:
                await self._callbacks.on_open_inbox_dropdown()
                return True
            return False
        if item_id == MENU_ID_BOARD:
            if self._callbacks.on_open_webui is not None:
                await self._callbacks.on_open_webui("/ui#/board")
                return True
            return False
        if item_id == MENU_ID_CAPTURE:
            if self._callbacks.on_capture_screen is not None:
                await self._callbacks.on_capture_screen()
                return True
            return False
        if item_id == MENU_ID_CAPTURE_WISH:
            if self._callbacks.on_capture_wish is not None:
                await self._callbacks.on_capture_wish()
                return True
            return False
        if item_id in ROUTING_MENU_ID_TO_MODE:
            mode = ROUTING_MENU_ID_TO_MODE[item_id]
            if self._callbacks.on_set_routing_mode is not None:
                await self._callbacks.on_set_routing_mode(mode)
                return True
            return False
        if item_id == MENU_ID_WEBUI:
            if self._callbacks.on_open_webui is not None:
                await self._callbacks.on_open_webui("/ui#/chat")
                return True
            return False
        if item_id == MENU_ID_DICTATE:
            if self._callbacks.on_toggle_dictation is not None:
                await self._callbacks.on_toggle_dictation()
                return True
            return False
        if item_id == MENU_ID_VOICE_NOTE:
            if self._callbacks.on_toggle_voice_note is not None:
                await self._callbacks.on_toggle_voice_note()
                return True
            return False
        if item_id == MENU_ID_VOICE_LIVE:
            if self._callbacks.on_open_voice_live is not None:
                await self._callbacks.on_open_voice_live()
                return True
            return False
        return False

    def update_state(
        self,
        *,
        attention_count: int | None = None,
        urgent_count: int | None = None,
        ap_count: int | None = None,
        ak_count: int | None = None,
        in_count: int | None = None,
        routing_mode: RoutingMode | None = None,
        preferred_channel: str | None = None,
        desktop_dnd: bool | None = None,
        recording: bool | None = None,
        voice_note_recording: bool | None = None,
        working: bool | None = None,
    ) -> TrayState:
        """Update non-PII tray state and emit SNI/DBusMenu D-Bus signals if changed."""
        prev = self._state
        nxt = TrayState(
            attention_count=max(0, int(attention_count))
            if attention_count is not None
            else prev.attention_count,
            urgent_count=max(0, int(urgent_count))
            if urgent_count is not None
            else prev.urgent_count,
            ap_count=max(0, int(ap_count)) if ap_count is not None else prev.ap_count,
            ak_count=max(0, int(ak_count)) if ak_count is not None else prev.ak_count,
            in_count=max(0, int(in_count)) if in_count is not None else prev.in_count,
            routing_mode=routing_mode if routing_mode is not None else prev.routing_mode,
            preferred_channel=preferred_channel
            if preferred_channel is not None
            else prev.preferred_channel,
            desktop_dnd=bool(desktop_dnd) if desktop_dnd is not None else prev.desktop_dnd,
            recording=bool(recording) if recording is not None else prev.recording,
            voice_note_recording=bool(voice_note_recording)
            if voice_note_recording is not None
            else prev.voice_note_recording,
            working=bool(working) if working is not None else prev.working,
        )
        if nxt == prev:
            return self._state

        self._state = nxt
        self._revision += 1

        if self._exported and self._sni_iface is not None and self._menu_iface is not None:
            with contextlib.suppress(Exception):
                if nxt.icon_name() != prev.icon_name():
                    self._sni_iface.NewIcon()
                prev_status = (
                    "NeedsAttention" if prev.visual_state() in ("urgent", "recording") else "Active"
                )
                new_status = (
                    "NeedsAttention" if nxt.visual_state() in ("urgent", "recording") else "Active"
                )
                if new_status != prev_status:
                    self._sni_iface.NewStatus(new_status)
                self._sni_iface.NewToolTip()
                self._menu_iface.LayoutUpdated(self._revision, MENU_ID_ROOT)

        return self._state

    async def start(
        self,
        *,
        bus: Any | None = None,
        match_adder: Callable[[str], Awaitable[bool]] | None = None,
        match_remover: Callable[[str], Awaitable[None]] | None = None,
    ) -> bool:
        """Export SNI + DBusMenu interfaces and register with StatusNotifierWatcher if available."""
        if bus is None:
            return False
        self._bus = bus
        self._match_adder = match_adder
        self._match_remover = match_remover

        try:
            self._sni_iface, self._menu_iface = _create_dbus_interfaces(self)
            if hasattr(bus, "export"):
                bus.export(SNI_OBJECT_PATH, self._sni_iface)
                bus.export(DBUSMENU_OBJECT_PATH, self._menu_iface)
                self._exported = True
            if hasattr(bus, "request_name"):
                await asyncio.wait_for(bus.request_name(self._bus_name), timeout=self._timeout)
                self._name_requested = True
        except Exception as exc:
            if not self._warned_watcher_missing:
                log.warning("Failed to export SNI tray interfaces on session D-Bus: %s", exc)
                self._warned_watcher_missing = True
            return False

        # Subscribe to NameOwnerChanged so tray re-registers if AppIndicator restarts
        if hasattr(bus, "add_message_handler"):
            if match_adder is not None:
                self._watcher_match_added = await match_adder(SNI_WATCHER_MATCH_RULE)
            bus.add_message_handler(self._handle_dbus_message)
            self._handler_attached = True

        return await self.register_with_watcher()

    async def register_with_watcher(self) -> bool:
        """Call ``org.kde.StatusNotifierWatcher.RegisterStatusNotifierItem`` (fail-graceful)."""
        if self._bus is None or not hasattr(self._bus, "call"):
            self._registered = False
            return False

        try:
            from dbus_fast import Message, MessageFlag, MessageType

            msg = Message(
                destination=SNI_WATCHER_BUS_NAME,
                path=SNI_WATCHER_OBJECT_PATH,
                interface=SNI_WATCHER_INTERFACE,
                member="RegisterStatusNotifierItem",
                signature="s",
                body=[self._bus_name],
                flags=MessageFlag.NO_AUTOSTART,
            )
            reply = await asyncio.wait_for(self._bus.call(msg), timeout=self._timeout)
            if getattr(reply, "message_type", None) == MessageType.METHOD_RETURN:
                self._registered = True
                log.info(
                    "Registered native SNI tray item %s with StatusNotifierWatcher", self._bus_name
                )
                return True

            err_name = str(getattr(reply, "error_name", "") or "")
            self._registered = False
            if not self._warned_watcher_missing:
                if err_name in _WATCHER_ABSENT_ERRORS:
                    log.info(
                        "SNI StatusNotifierWatcher absent (%s); tray icon dormant until AppIndicator extension is enabled",
                        err_name,
                    )
                else:
                    log.warning("SNI watcher registration failed (%s)", err_name or "D-Bus error")
                self._warned_watcher_missing = True
            return False
        except Exception as exc:
            self._registered = False
            if not self._warned_watcher_missing:
                log.info("SNI StatusNotifierWatcher unavailable (%s); continuing without tray", exc)
                self._warned_watcher_missing = True
            return False

    def _handle_dbus_message(self, msg: Any) -> bool | None:
        try:
            from dbus_fast import MessageType

            if getattr(msg, "message_type", None) != MessageType.SIGNAL:
                return None
            if (
                getattr(msg, "interface", None) == DBUS_INTERFACE
                and getattr(msg, "member", None) == "NameOwnerChanged"
            ):
                body = getattr(msg, "body", None) or []
                if len(body) >= 3 and str(body[0]) == SNI_WATCHER_BUS_NAME:
                    new_owner = str(body[2] or "").strip()
                    if new_owner:
                        self._spawn_task(self.register_with_watcher())
                    else:
                        self._registered = False
        except Exception:
            log.debug("SNI tray D-Bus signal handler error", exc_info=True)
        return None

    async def stop(self) -> None:
        """Cancel background tasks and unexport SNI + DBusMenu interfaces cleanly."""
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
            if self._watcher_match_added and self._match_remover is not None:
                with contextlib.suppress(Exception):
                    await self._match_remover(SNI_WATCHER_MATCH_RULE)
                self._watcher_match_added = False
            if self._exported and hasattr(self._bus, "unexport"):
                with contextlib.suppress(Exception):
                    self._bus.unexport(SNI_OBJECT_PATH, self._sni_iface)
                with contextlib.suppress(Exception):
                    self._bus.unexport(DBUSMENU_OBJECT_PATH, self._menu_iface)
            if self._name_requested and hasattr(self._bus, "release_name"):
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self._bus.release_name(self._bus_name), timeout=1.0)

        self._exported = False
        self._name_requested = False
        self._registered = False
        self._sni_iface = None
        self._menu_iface = None
        self._bus = None
