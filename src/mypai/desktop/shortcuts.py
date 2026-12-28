"""Wayland XDG GlobalShortcuts portal manager for mypai-desktop-bridge.

Registers MyPAI's locked left-hand German QWERTZ global shortcuts via
``org.freedesktop.portal.GlobalShortcuts`` over the host session D-Bus
(persisted across logins by the GNOME portal store, visible in GNOME Settings):

- ``Super+Shift+Y`` (``mypai-chat-dropdown``) -> Toggle GNOME Quake Unified Chat Dropdown
- ``Super+Shift+A`` (``mypai-inbox-dropdown``) -> Open Quake Dropdown focused on Approvals/Inbox
- ``Super+Shift+D`` (``mypai-chat-browser``) -> Open/focus full-browser Unified Chat (``#/chat``)
- ``Super+Shift+W`` (``mypai-board``) -> Open Work Board (``#/board``)
- ``Super+Shift+S`` (``mypai-capture``) -> Interactive Screen Capture (``mypai-capture``)
- ``Super+Shift+X`` (``mypai-sessions``) -> Open Sessions & Telemetry (``#/sessions``)
- ``Ctrl+Alt+Space`` (``mypai-dictation``) -> Voice Mode 1: Dictate, Clean & Paste
- ``Super+Shift+E`` (``mypai-voice-note``) -> Voice Mode 2: Inbound Voice Note (auto-pops Quake on ``chat``)
- ``Super+Shift+C`` (``mypai-voice-live``) -> Voice Mode 3: Live Voice Chat / Coaching (Quake Audio Dock)

``Q`` is never bound (zero accidental window-close risk).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("mypai.desktop.shortcuts")

PORTAL_BUS_NAME = "org.freedesktop.portal.Desktop"
PORTAL_OBJECT_PATH = "/org/freedesktop/portal/desktop"
PORTAL_GLOBAL_SHORTCUTS_INTERFACE = "org.freedesktop.portal.GlobalShortcuts"
PORTAL_REQUEST_INTERFACE = "org.freedesktop.portal.Request"
PORTAL_SESSION_INTERFACE = "org.freedesktop.portal.Session"

PORTAL_REQUEST_MATCH_RULE = (
    f"type='signal',sender='{PORTAL_BUS_NAME}',"
    f"interface='{PORTAL_REQUEST_INTERFACE}',member='Response'"
)
PORTAL_SHORTCUTS_ACTIVATED_MATCH_RULE = (
    f"type='signal',sender='{PORTAL_BUS_NAME}',"
    f"interface='{PORTAL_GLOBAL_SHORTCUTS_INTERFACE}',member='Activated'"
)
PORTAL_SHORTCUTS_CHANGED_MATCH_RULE = (
    f"type='signal',sender='{PORTAL_BUS_NAME}',"
    f"interface='{PORTAL_GLOBAL_SHORTCUTS_INTERFACE}',member='ShortcutsChanged'"
)

SHORTCUT_MATCH_RULES: tuple[str, ...] = (
    PORTAL_REQUEST_MATCH_RULE,
    PORTAL_SHORTCUTS_ACTIVATED_MATCH_RULE,
    PORTAL_SHORTCUTS_CHANGED_MATCH_RULE,
)

SHORTCUT_ID_CHAT_DROPDOWN = "mypai-chat-dropdown"
SHORTCUT_ID_INBOX_DROPDOWN = "mypai-inbox-dropdown"
SHORTCUT_ID_CHAT_BROWSER = "mypai-chat-browser"
SHORTCUT_ID_BOARD = "mypai-board"
SHORTCUT_ID_CAPTURE = "mypai-capture"
SHORTCUT_ID_SESSIONS = "mypai-sessions"
SHORTCUT_ID_DICTATION = "mypai-dictation"
SHORTCUT_ID_VOICE_NOTE = "mypai-voice-note"
SHORTCUT_ID_VOICE_LIVE = "mypai-voice-live"


@dataclass(frozen=True)
class PortalShortcutSpec:
    """Declarative XDG GlobalShortcuts specification for one MyPAI desktop action."""

    shortcut_id: str
    description: str
    preferred_trigger: str
    gsettings_binding: str
    human_label: str


LOCKED_SHORTCUTS: tuple[PortalShortcutSpec, ...] = (
    PortalShortcutSpec(
        shortcut_id=SHORTCUT_ID_CHAT_DROPDOWN,
        description="MyPAI Toggle Quake Unified Chat",
        preferred_trigger="LOGO+SHIFT+y",
        gsettings_binding="<Super><Shift>y",
        human_label="Super+Shift+Y",
    ),
    PortalShortcutSpec(
        shortcut_id=SHORTCUT_ID_INBOX_DROPDOWN,
        description="MyPAI Approvals & Actionable Inbox",
        preferred_trigger="LOGO+SHIFT+a",
        gsettings_binding="<Super><Shift>a",
        human_label="Super+Shift+A",
    ),
    PortalShortcutSpec(
        shortcut_id=SHORTCUT_ID_CHAT_BROWSER,
        description="MyPAI Unified Chat (Browser)",
        preferred_trigger="LOGO+SHIFT+d",
        gsettings_binding="<Super><Shift>d",
        human_label="Super+Shift+D",
    ),
    PortalShortcutSpec(
        shortcut_id=SHORTCUT_ID_BOARD,
        description="MyPAI Work Board",
        preferred_trigger="LOGO+SHIFT+w",
        gsettings_binding="<Super><Shift>w",
        human_label="Super+Shift+W",
    ),
    PortalShortcutSpec(
        shortcut_id=SHORTCUT_ID_CAPTURE,
        description="MyPAI Screen Capture",
        preferred_trigger="LOGO+SHIFT+s",
        gsettings_binding="<Super><Shift>s",
        human_label="Super+Shift+S",
    ),
    PortalShortcutSpec(
        shortcut_id=SHORTCUT_ID_SESSIONS,
        description="MyPAI Sessions & Telemetry",
        preferred_trigger="LOGO+SHIFT+x",
        gsettings_binding="<Super><Shift>x",
        human_label="Super+Shift+X",
    ),
    PortalShortcutSpec(
        shortcut_id=SHORTCUT_ID_DICTATION,
        description="MyPAI Dictate, Clean & Paste",
        preferred_trigger="CTRL+ALT+space",
        gsettings_binding="<Control><Alt>space",
        human_label="Ctrl+Alt+Space",
    ),
    PortalShortcutSpec(
        shortcut_id=SHORTCUT_ID_VOICE_NOTE,
        description="MyPAI Inbound Voice Note",
        preferred_trigger="LOGO+SHIFT+e",
        gsettings_binding="<Super><Shift>e",
        human_label="Super+Shift+E",
    ),
    PortalShortcutSpec(
        shortcut_id=SHORTCUT_ID_VOICE_LIVE,
        description="MyPAI Live Voice Chat & Coaching",
        preferred_trigger="LOGO+SHIFT+c",
        gsettings_binding="<Super><Shift>c",
        human_label="Super+Shift+C",
    ),
)

__all__ = [
    "GlobalShortcutsManager",
    "LOCKED_SHORTCUTS",
    "PORTAL_BUS_NAME",
    "PORTAL_GLOBAL_SHORTCUTS_INTERFACE",
    "PORTAL_OBJECT_PATH",
    "PORTAL_REQUEST_INTERFACE",
    "PORTAL_SESSION_INTERFACE",
    "PortalShortcutSpec",
    "SHORTCUT_ID_BOARD",
    "SHORTCUT_ID_CAPTURE",
    "SHORTCUT_ID_CHAT_BROWSER",
    "SHORTCUT_ID_CHAT_DROPDOWN",
    "SHORTCUT_ID_DICTATION",
    "SHORTCUT_ID_INBOX_DROPDOWN",
    "SHORTCUT_ID_SESSIONS",
    "SHORTCUT_ID_VOICE_LIVE",
    "SHORTCUT_ID_VOICE_NOTE",
    "SHORTCUT_MATCH_RULES",
    "build_bind_shortcuts_payload",
]


def _unwrap_variant(value: Any) -> Any:
    while hasattr(value, "signature") and hasattr(value, "value"):
        value = value.value
    return value


def build_bind_shortcuts_payload(
    shortcuts: Sequence[PortalShortcutSpec] = LOCKED_SHORTCUTS,
) -> list[list[Any]]:
    """Build ``a(sa{sv})`` payload for ``org.freedesktop.portal.GlobalShortcuts.BindShortcuts``."""
    from dbus_fast import Variant

    return [
        [
            spec.shortcut_id,
            {
                "description": Variant("s", spec.description),
                "preferred_trigger": Variant("s", spec.preferred_trigger),
            },
        ]
        for spec in shortcuts
    ]


class GlobalShortcutsManager:
    """Manages an XDG ``org.freedesktop.portal.GlobalShortcuts`` session inside desktop-bridge."""

    def __init__(
        self,
        *,
        shortcuts: Sequence[PortalShortcutSpec] = LOCKED_SHORTCUTS,
        on_activated: Callable[[str], Awaitable[Any]] | None = None,
        timeout: float = 5.0,
        bind_timeout: float = 30.0,
    ) -> None:
        self._shortcuts: tuple[PortalShortcutSpec, ...] = tuple(shortcuts)
        self._on_activated = on_activated
        self._timeout = max(0.2, float(timeout))
        self._bind_timeout = max(0.5, float(bind_timeout))

        self._bus: Any = None
        self._match_adder: Callable[[str], Awaitable[bool]] | None = None
        self._match_remover: Callable[[str], Awaitable[None]] | None = None
        self._added_matches: list[str] = []
        self._handler_attached: bool = False
        self._session_handle: str | None = None
        self._bound_shortcuts: dict[str, dict[str, str]] = {}
        self._pending_requests: dict[str, asyncio.Future[tuple[int, dict[str, Any]]]] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._warned_unavailable: bool = False

    @property
    def shortcuts(self) -> tuple[PortalShortcutSpec, ...]:
        return self._shortcuts

    @property
    def session_handle(self) -> str | None:
        return self._session_handle

    @property
    def bound_shortcuts(self) -> dict[str, dict[str, str]]:
        return dict(self._bound_shortcuts)

    @property
    def active(self) -> bool:
        return self._session_handle is not None

    def set_callback(self, on_activated: Callable[[str], Awaitable[Any]] | None) -> None:
        self._on_activated = on_activated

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
                log.warning("GlobalShortcuts activation callback failed", exc_info=True)

        task = loop.create_task(_runner())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _expected_request_path(self, handle_token: str) -> str | None:
        unique_name = str(getattr(self._bus, "unique_name", "") or "").strip()
        if not unique_name:
            return None
        sender = unique_name.lstrip(":").replace(".", "_")
        return f"/org/freedesktop/portal/desktop/request/{sender}/{handle_token}"

    async def _call_portal_request(
        self,
        *,
        member: str,
        signature: str,
        body: list[Any],
        handle_token: str,
        response_timeout: float,
    ) -> tuple[int, dict[str, Any]]:
        from dbus_fast import Message, MessageFlag, MessageType

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[tuple[int, dict[str, Any]]] = loop.create_future()
        predicted_path = self._expected_request_path(handle_token)
        registered_paths: list[str] = []
        if predicted_path:
            self._pending_requests[predicted_path] = fut
            registered_paths.append(predicted_path)

        msg = Message(
            destination=PORTAL_BUS_NAME,
            path=PORTAL_OBJECT_PATH,
            interface=PORTAL_GLOBAL_SHORTCUTS_INTERFACE,
            member=member,
            signature=signature,
            body=body,
            flags=MessageFlag.NO_AUTOSTART,
        )
        try:
            reply = await asyncio.wait_for(self._bus.call(msg), timeout=self._timeout)
            if getattr(reply, "message_type", None) != MessageType.METHOD_RETURN:
                err_name = str(getattr(reply, "error_name", "") or "D-Bus error")
                raise RuntimeError(f"GlobalShortcuts.{member} failed ({err_name})")
            rep_body = getattr(reply, "body", None) or []
            req_path = str(rep_body[0]) if rep_body else ""
            if req_path and req_path not in self._pending_requests and not fut.done():
                self._pending_requests[req_path] = fut
                registered_paths.append(req_path)
            return await asyncio.wait_for(fut, timeout=response_timeout)
        finally:
            for p in registered_paths:
                self._pending_requests.pop(p, None)

    def _parse_bound_shortcuts(self, raw_list: Any) -> dict[str, dict[str, str]]:
        unwrapped = _unwrap_variant(raw_list)
        parsed: dict[str, dict[str, str]] = {}
        if not isinstance(unwrapped, (list, tuple)):
            return parsed
        for entry in unwrapped:
            item = _unwrap_variant(entry)
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            sid = str(_unwrap_variant(item[0]) or "").strip()
            props_raw = _unwrap_variant(item[1])
            if not sid or not isinstance(props_raw, dict):
                continue
            parsed[sid] = {
                "description": str(_unwrap_variant(props_raw.get("description", "")) or ""),
                "trigger_description": str(
                    _unwrap_variant(props_raw.get("trigger_description", "")) or ""
                ),
            }
        return parsed

    async def start(
        self,
        *,
        bus: Any | None = None,
        match_adder: Callable[[str], Awaitable[bool]] | None = None,
        match_remover: Callable[[str], Awaitable[None]] | None = None,
        force_bind: bool = False,
    ) -> bool:
        """Create a GlobalShortcuts portal session and bind locked shortcuts if needed."""
        if bus is None or not hasattr(bus, "call"):
            return False
        self._bus = bus
        self._match_adder = match_adder
        self._match_remover = match_remover

        try:
            from dbus_fast import Variant

            if match_adder is not None:
                for rule in SHORTCUT_MATCH_RULES:
                    if await match_adder(rule):
                        self._added_matches.append(rule)
            if hasattr(bus, "add_message_handler"):
                bus.add_message_handler(self._handle_dbus_message)
                self._handler_attached = True

            # 1. CreateSession
            create_tok = f"mypai_gs_req_{secrets.token_hex(6)}"
            sess_tok = f"mypai_gs_sess_{secrets.token_hex(6)}"
            code, results = await self._call_portal_request(
                member="CreateSession",
                signature="a{sv}",
                body=[
                    {
                        "handle_token": Variant("s", create_tok),
                        "session_handle_token": Variant("s", sess_tok),
                    }
                ],
                handle_token=create_tok,
                response_timeout=self._timeout,
            )
            if code != 0:
                raise RuntimeError(f"GlobalShortcuts.CreateSession rejected (code={code})")
            raw_handle = _unwrap_variant(results.get("session_handle"))
            if not raw_handle:
                raise RuntimeError("GlobalShortcuts.CreateSession returned no session_handle")
            self._session_handle = str(raw_handle)

            # 2. Check already-bound persisted shortcuts via ListShortcuts
            existing: dict[str, dict[str, str]] = {}
            if not force_bind:
                with contextlib.suppress(Exception):
                    list_tok = f"mypai_gs_list_{secrets.token_hex(6)}"
                    l_code, l_results = await self._call_portal_request(
                        member="ListShortcuts",
                        signature="oa{sv}",
                        body=[
                            self._session_handle,
                            {"handle_token": Variant("s", list_tok)},
                        ],
                        handle_token=list_tok,
                        response_timeout=self._timeout,
                    )
                    if l_code == 0:
                        existing = self._parse_bound_shortcuts(l_results.get("shortcuts"))

            expected_ids = {spec.shortcut_id for spec in self._shortcuts}
            if existing and expected_ids.issubset(existing.keys()):
                self._bound_shortcuts = existing
                log.info(
                    "Restored %d persisted XDG GlobalShortcuts in session %s",
                    len(existing),
                    self._session_handle,
                )
                return True

            # 3. BindShortcuts for the full locked map
            bind_tok = f"mypai_gs_bind_{secrets.token_hex(6)}"
            b_code, b_results = await self._call_portal_request(
                member="BindShortcuts",
                signature="oa(sa{sv})sa{sv}",
                body=[
                    self._session_handle,
                    build_bind_shortcuts_payload(self._shortcuts),
                    "",
                    {"handle_token": Variant("s", bind_tok)},
                ],
                handle_token=bind_tok,
                response_timeout=self._bind_timeout,
            )
            if b_code == 0:
                self._bound_shortcuts = self._parse_bound_shortcuts(b_results.get("shortcuts"))
                log.info(
                    "Bound %d XDG GlobalShortcuts in session %s",
                    len(self._bound_shortcuts),
                    self._session_handle,
                )
                return True

            log.info(
                "XDG GlobalShortcuts BindShortcuts dismissed/declined (code=%s); fallback gsettings helper remains available",
                b_code,
            )
            return False
        except Exception as exc:
            if not self._warned_unavailable:
                log.info(
                    "XDG GlobalShortcuts portal unavailable (%s); continuing without portal shortcuts",
                    exc,
                )
                self._warned_unavailable = True
            return False

    def _handle_dbus_message(self, msg: Any) -> bool | None:
        try:
            from dbus_fast import MessageType

            if getattr(msg, "message_type", None) != MessageType.SIGNAL:
                return None

            iface = str(getattr(msg, "interface", "") or "")
            member = str(getattr(msg, "member", "") or "")
            path = str(getattr(msg, "path", "") or "")
            body = getattr(msg, "body", None) or []

            if iface == PORTAL_REQUEST_INTERFACE and member == "Response":
                fut = self._pending_requests.get(path)
                if fut is not None and not fut.done() and len(body) >= 2:
                    resp_code = int(_unwrap_variant(body[0]))
                    raw_res = _unwrap_variant(body[1])
                    res_dict = raw_res if isinstance(raw_res, dict) else {}
                    fut.set_result((resp_code, res_dict))
                return None

            if iface == PORTAL_GLOBAL_SHORTCUTS_INTERFACE and member == "Activated":
                if len(body) < 2:
                    return None
                sess = str(_unwrap_variant(body[0]) or "")
                shortcut_id = str(_unwrap_variant(body[1]) or "").strip()
                if self._session_handle and sess and sess != self._session_handle:
                    return None
                if shortcut_id and self._on_activated is not None:
                    self._spawn_task(self._on_activated(shortcut_id))
                return None

            if iface == PORTAL_GLOBAL_SHORTCUTS_INTERFACE and member == "ShortcutsChanged":
                if len(body) >= 2:
                    sess = str(_unwrap_variant(body[0]) or "")
                    if not self._session_handle or sess == self._session_handle:
                        self._bound_shortcuts = self._parse_bound_shortcuts(body[1])
                return None
        except Exception:
            log.debug("GlobalShortcuts D-Bus signal handler error", exc_info=True)
        return None

    async def stop(self) -> None:
        """Close the XDG GlobalShortcuts portal session and clean up listeners."""
        for fut in list(self._pending_requests.values()):
            if not fut.done():
                fut.cancel()
        self._pending_requests.clear()

        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        if self._bg_tasks:
            with contextlib.suppress(Exception):
                await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        self._bg_tasks.clear()

        if self._bus is not None:
            if self._session_handle and hasattr(self._bus, "call"):
                with contextlib.suppress(Exception):
                    from dbus_fast import Message, MessageFlag

                    close_msg = Message(
                        destination=PORTAL_BUS_NAME,
                        path=self._session_handle,
                        interface=PORTAL_SESSION_INTERFACE,
                        member="Close",
                        flags=MessageFlag.NO_AUTOSTART,
                    )
                    await asyncio.wait_for(self._bus.call(close_msg), timeout=1.0)

            if self._handler_attached and hasattr(self._bus, "remove_message_handler"):
                with contextlib.suppress(Exception):
                    self._bus.remove_message_handler(self._handle_dbus_message)
                self._handler_attached = False

            for rule in list(self._added_matches):
                if self._match_remover is not None:
                    with contextlib.suppress(Exception):
                        await self._match_remover(rule)
            self._added_matches.clear()

        self._session_handle = None
        self._bus = None
