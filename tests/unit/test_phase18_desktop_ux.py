"""Phase 18 Wave 1 Track T4 unit & regression tests: GNOME formatting, SNI tray, GlobalShortcuts, QWERTZ hotkeys, Dictation & GTK4 Attention."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from dbus_fast import MessageFlag, MessageType, Variant
from dbus_fast._private.marshaller import Marshaller

from mypai.desktop import attention_gui as ag_mod
from mypai.desktop import dictation as dict_mod
from mypai.desktop import hotkey_setup as hs_mod
from mypai.desktop.attention_gui import (
    AttentionController,
    AttentionError,
    extract_item_ui_surface,
    format_routing_pill_label,
    item_symbolic_icon,
)
from mypai.desktop.dictation import (
    EVDEV_KEY_LEFTCTRL,
    EVDEV_KEY_V,
    FALLBACK_COPY_NOTIFICATION_BODY,
    KEY_STATE_PRESSED,
    KEY_STATE_RELEASED,
    MPRIS_OBJECT_PATH,
    MPRIS_PLAYER_INTERFACE,
    PORTAL_REMOTE_DESKTOP_INTERFACE,
    PORTAL_REQUEST_INTERFACE,
    PORTAL_SESSION_INTERFACE,
    PROPERTIES_INTERFACE,
    REMOTE_DESKTOP_DEVICE_KEYBOARD,
    REMOTE_DESKTOP_PERSIST_UNTIL_REVOKED,
    DictationController,
    DictationTranscriptionClient,
    MediaMuteController,
    PipeWireAudioRecorder,
    SandboxForbiddenError,
    WaylandPasteController,
    parse_wpctl_muted,
)
from mypai.desktop.hotkey_setup import (
    DEFAULT_BINDING,
    DEFAULT_BIOFEEDBACK_BINDING,
    DEFAULT_BOARD_BINDING,
    DEFAULT_CAPTURE_BINDING,
    DEFAULT_CHAT_BINDING,
    DEFAULT_SESSIONS_BINDING,
    check_hotkeys,
    default_hotkey_specs,
    install_hotkeys,
    remove_hotkeys,
)
from mypai.desktop.shortcuts import (
    LOCKED_SHORTCUTS,
    PORTAL_GLOBAL_SHORTCUTS_INTERFACE,
    SHORTCUT_ID_ATTENTION,
    SHORTCUT_ID_BIOFEEDBACK,
    SHORTCUT_ID_BOARD,
    SHORTCUT_ID_CAPTURE,
    SHORTCUT_ID_CHAT,
    SHORTCUT_ID_DICTATION,
    SHORTCUT_ID_SESSIONS,
    GlobalShortcutsManager,
)
from mypai.desktop.tray import (
    DBUS_INTERFACE,
    DBUSMENU_OBJECT_PATH,
    MENU_ID_ATTENTION,
    MENU_ID_BOARD,
    MENU_ID_CAPTURE,
    MENU_ID_CHAT,
    MENU_ID_DICTATE,
    MENU_ID_ROOT,
    MENU_ID_ROUTING_AUTO,
    MENU_ID_ROUTING_DESKTOP,
    MENU_ID_ROUTING_DND,
    MENU_ID_ROUTING_MOBILE,
    MENU_ID_WEBUI,
    SNI_OBJECT_PATH,
    SNI_WATCHER_BUS_NAME,
    SNI_WATCHER_INTERFACE,
    TRAY_STATE_ICONS,
    StatusNotifierTray,
    TrayCallbacks,
    TrayState,
    build_menu_items,
    format_tooltip_subtitle,
    resolve_visual_state,
)
from mypai.gateway.formatting import (
    format_for_desktop,
    format_structured_card,
    resolve_desktop_icon,
    strip_desktop_inference_lines,
)
from mypai.gateway.schemas import AttentionItemResponse


def test_formatting_strips_inference_model_label_from_gnome_notifications() -> None:
    """Base GNOME notifications strip all Inference: <model> lines while preserving symbolic icons."""
    title, body = format_for_desktop(
        title="Build succeeded",
        body="All unit tests passed.\nInference: qwen3-35b-a3b\n• Inference model: llama.cpp/chat\nDuration: 4.2s",
        fields={
            "Branch": "main",
            "Inference": "qwen3-35b-a3b",
            "Inference Model": "local/tiny",
        },
        footer="dagu · Inference: local/chat",
        kind="inform",
    )
    assert title == "Build succeeded"
    assert "Inference" not in body
    assert "qwen3-35b-a3b" not in body
    assert "llama.cpp/chat" not in body
    assert "local/tiny" not in body
    assert "All unit tests passed." in body
    assert "Branch: main" in body
    assert "Duration: 4.2s" in body
    assert "dagu" in body

    # Pure inference footer produces zero leftover bullet
    _t2, b2 = format_for_desktop(
        title="Deploy ready",
        body="Checks green",
        footer="Inference: qwen3-35b-a3b",
    )
    assert "Inference" not in b2
    assert b2 == "Checks green"

    assert strip_desktop_inference_lines("Summary\nInference: gpt-oss\nNext step") == (
        "Summary\nNext step"
    )
    assert resolve_desktop_icon(kind="approval").endswith("-symbolic")
    assert resolve_desktop_icon(kind="ask").endswith("-symbolic")
    assert resolve_desktop_icon(kind="inform").endswith("-symbolic")
    assert resolve_desktop_icon(high_risk=True) == "dialog-error-symbolic"

    # Signal card formatting stays untouched
    sig = format_structured_card(title="Note", fields={"Status": "OK"}, footer="mypai")
    assert "**Note**" in sig


class _FakeTrayBus:
    def __init__(self, *, watcher_present: bool = True) -> None:
        self.watcher_present = watcher_present
        self.exported: dict[str, Any] = {}
        self.requested_names: list[str] = []
        self.released_names: list[str] = []
        self.calls: list[Any] = []
        self.handlers: list[Any] = []

    def export(self, path: str, iface: Any) -> None:
        self.exported[path] = iface

    def unexport(self, path: str, iface: Any = None) -> None:
        del iface
        self.exported.pop(path, None)

    async def request_name(self, name: str) -> int:
        self.requested_names.append(name)
        return 1

    async def release_name(self, name: str) -> int:
        self.released_names.append(name)
        return 1

    def add_message_handler(self, handler: Any) -> None:
        self.handlers.append(handler)

    def remove_message_handler(self, handler: Any) -> None:
        if handler in self.handlers:
            self.handlers.remove(handler)

    async def call(self, msg: Any) -> Any:
        self.calls.append(msg)
        if (
            msg.destination == SNI_WATCHER_BUS_NAME
            and msg.interface == SNI_WATCHER_INTERFACE
            and msg.member == "RegisterStatusNotifierItem"
        ):
            if self.watcher_present:
                return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[])
            return SimpleNamespace(
                message_type=MessageType.ERROR,
                error_name="org.freedesktop.DBus.Error.ServiceUnknown",
                body=["StatusNotifierWatcher not running"],
            )
        return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[])


@pytest.mark.asyncio
async def test_sni_tray_states_menu_marshalling_actions_and_graceful_watcher_absence() -> None:
    # 1. All 5 symbolic icon states end in -symbolic and follow priority order
    assert set(TRAY_STATE_ICONS.keys()) == {
        "idle",
        "attention_pending",
        "urgent",
        "dnd",
        "recording",
    }
    for icon in TRAY_STATE_ICONS.values():
        assert icon.endswith("-symbolic")

    assert resolve_visual_state(TrayState()) == "idle"
    assert resolve_visual_state(TrayState(attention_count=2)) == "attention_pending"
    assert resolve_visual_state(TrayState(attention_count=2, routing_mode="dnd")) == "dnd"
    assert resolve_visual_state(TrayState(attention_count=2, desktop_dnd=True)) == "dnd"
    assert (
        resolve_visual_state(TrayState(attention_count=3, urgent_count=1, routing_mode="dnd"))
        == "urgent"
    )
    assert (
        resolve_visual_state(TrayState(attention_count=3, urgent_count=1, recording=True))
        == "recording"
    )

    # 2. Menu structure matches wireframe 06 with strictly non-PII counts
    state = TrayState(
        attention_count=3,
        urgent_count=1,
        routing_mode="auto",
        preferred_channel="desktop",
        recording=False,
    )
    items = build_menu_items(state)
    by_id = dict(items)
    assert by_id[MENU_ID_ATTENTION]["label"] == "Attention Queue (3)"
    assert by_id[MENU_ID_BOARD]["label"] == "Work Board"
    assert by_id[MENU_ID_CHAT]["label"] == "Principal Chat"
    assert by_id[MENU_ID_CAPTURE]["label"] == "Screen Capture"
    assert by_id[MENU_ID_ROUTING_AUTO]["toggle-type"] == "radio"
    assert by_id[MENU_ID_ROUTING_AUTO]["toggle-state"] == 1
    assert by_id[MENU_ID_ROUTING_DESKTOP]["toggle-state"] == 0
    assert by_id[MENU_ID_ROUTING_MOBILE]["toggle-state"] == 0
    assert by_id[MENU_ID_ROUTING_DND]["toggle-state"] == 0
    assert by_id[MENU_ID_WEBUI]["label"] == "Open WebUI"
    assert by_id[MENU_ID_DICTATE]["label"] == "Dictate (Ctrl+Alt+Space)"
    assert "3 open (1 urgent)" in format_tooltip_subtitle(state)

    # 3. Real dbus-fast ServiceInterface export, introspection, wire marshaling & menu dispatch
    events: list[tuple[str, Any]] = []
    callbacks = TrayCallbacks(
        on_open_attention=lambda: _record(events, ("attention", None)),
        on_open_webui=lambda p: _record(events, ("webui", p)),
        on_capture_screen=lambda: _record(events, ("capture", None)),
        on_set_routing_mode=lambda m: _record(events, ("routing", m)),
        on_toggle_dictation=lambda: _record(events, ("dictate", None)),
    )
    tray = StatusNotifierTray(callbacks=callbacks, bus_name="org.kde.StatusNotifierItem-test-1")
    tray.update_state(
        attention_count=3, urgent_count=1, routing_mode="auto", preferred_channel="desktop"
    )
    bus = _FakeTrayBus(watcher_present=True)
    ok = await tray.start(bus=bus)
    assert ok is True
    assert tray.registered is True
    assert SNI_OBJECT_PATH in bus.exported
    assert DBUSMENU_OBJECT_PATH in bus.exported
    assert all(m.flags == MessageFlag.NO_AUTOSTART for m in bus.calls)

    # Verify dbus-fast marshals GetLayout u(ia{sv}av) cleanly
    layout = tray.get_menu_layout(parent_id=MENU_ID_ROOT, recursion_depth=-1, property_names=[])
    assert len(Marshaller("u(ia{sv}av)", layout).marshall()) > 0

    # Click every menu item
    for item_id in (
        MENU_ID_ATTENTION,
        MENU_ID_BOARD,
        MENU_ID_CHAT,
        MENU_ID_CAPTURE,
        MENU_ID_ROUTING_MOBILE,
        MENU_ID_ROUTING_DND,
        MENU_ID_WEBUI,
        MENU_ID_DICTATE,
    ):
        assert await tray.handle_menu_click(item_id) is True

    assert events == [
        ("attention", None),
        ("webui", "/ui#/board"),
        ("webui", "/ui#/chat"),
        ("capture", None),
        ("routing", "mobile"),
        ("routing", "dnd"),
        ("webui", "/ui"),
        ("dictate", None),
    ]
    await tray.stop()
    assert SNI_OBJECT_PATH not in bus.exported

    # 4. Graceful degradation when StatusNotifierWatcher (AppIndicator extension) is absent
    bus_absent = _FakeTrayBus(watcher_present=False)
    tray2 = StatusNotifierTray(bus_name="org.kde.StatusNotifierItem-test-2")
    assert await tray2.start(bus=bus_absent) is False
    assert tray2.registered is False
    assert tray2.exported is True

    # Re-registers automatically when watcher later appears via NameOwnerChanged
    bus_absent.watcher_present = True
    bus_absent.handlers[0](
        SimpleNamespace(
            message_type=MessageType.SIGNAL,
            interface=DBUS_INTERFACE,
            member="NameOwnerChanged",
            path="/org/freedesktop/DBus",
            body=[SNI_WATCHER_BUS_NAME, "", ":1.99"],
        )
    )
    await asyncio.sleep(0.02)
    assert tray2.registered is True
    await tray2.stop()


async def _record(target: list[tuple[str, Any]], item: tuple[str, Any]) -> None:
    target.append(item)


class _FakePortalBus:
    """In-memory mock for XDG GlobalShortcuts & RemoteDesktop portal D-Bus flows."""

    def __init__(
        self,
        *,
        existing_shortcuts: list[Any] | None = None,
        bind_code: int = 0,
        portal_available: bool = True,
        rd_start_code: int = 0,
        rd_devices: int = REMOTE_DESKTOP_DEVICE_KEYBOARD,
        rd_restore_token: str | None = "opaque-restore-tok-2",
    ) -> None:
        self.unique_name = ":1.42"
        self.existing_shortcuts = existing_shortcuts or []
        self.bind_code = bind_code
        self.portal_available = portal_available
        self.rd_start_code = rd_start_code
        self.rd_devices = rd_devices
        self.rd_restore_token = rd_restore_token
        self.handlers: list[Any] = []
        self.calls: list[Any] = []
        self.key_events: list[tuple[int, int]] = []
        self.closed_sessions: list[str] = []

    def add_message_handler(self, handler: Any) -> None:
        self.handlers.append(handler)

    def remove_message_handler(self, handler: Any) -> None:
        if handler in self.handlers:
            self.handlers.remove(handler)

    def _emit_response(self, req_path: str, code: int, results: dict[str, Any]) -> None:
        msg = SimpleNamespace(
            message_type=MessageType.SIGNAL,
            interface=PORTAL_REQUEST_INTERFACE,
            member="Response",
            path=req_path,
            body=[code, results],
        )
        for h in list(self.handlers):
            h(msg)

    async def call(self, msg: Any) -> Any:
        self.calls.append(msg)
        if not self.portal_available:
            return SimpleNamespace(
                message_type=MessageType.ERROR,
                error_name="org.freedesktop.DBus.Error.ServiceUnknown",
                body=["portal unavailable"],
            )

        if msg.interface == PORTAL_SESSION_INTERFACE and msg.member == "Close":
            self.closed_sessions.append(str(msg.path))
            return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[])

        if msg.interface == PORTAL_GLOBAL_SHORTCUTS_INTERFACE:
            if msg.member == "CreateSession":
                tok = msg.body[0]["handle_token"].value
                req_path = f"/org/freedesktop/portal/desktop/request/1_42/{tok}"
                asyncio.get_running_loop().call_soon(
                    self._emit_response,
                    req_path,
                    0,
                    {
                        "session_handle": Variant(
                            "s", "/org/freedesktop/portal/desktop/session/1_42/gs1"
                        )
                    },
                )
                return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[req_path])

            if msg.member == "ListShortcuts":
                tok = msg.body[1]["handle_token"].value
                req_path = f"/org/freedesktop/portal/desktop/request/1_42/{tok}"
                asyncio.get_running_loop().call_soon(
                    self._emit_response,
                    req_path,
                    0,
                    {"shortcuts": Variant("a(sa{sv})", self.existing_shortcuts)},
                )
                return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[req_path])

            if msg.member == "BindShortcuts":
                tok = msg.body[3]["handle_token"].value
                req_path = f"/org/freedesktop/portal/desktop/request/1_42/{tok}"
                bound = [
                    [
                        sid,
                        {
                            "description": opts["description"],
                            "trigger_description": opts["preferred_trigger"],
                        },
                    ]
                    for sid, opts in msg.body[1]
                ]
                asyncio.get_running_loop().call_soon(
                    self._emit_response,
                    req_path,
                    self.bind_code,
                    {"shortcuts": Variant("a(sa{sv})", bound if self.bind_code == 0 else [])},
                )
                return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[req_path])

        if msg.interface == PORTAL_REMOTE_DESKTOP_INTERFACE:
            if msg.member == "CreateSession":
                tok = msg.body[0]["handle_token"].value
                req_path = f"/org/freedesktop/portal/desktop/request/1_42/{tok}"
                asyncio.get_running_loop().call_soon(
                    self._emit_response,
                    req_path,
                    0,
                    {
                        "session_handle": Variant(
                            "s", "/org/freedesktop/portal/desktop/session/1_42/rd1"
                        )
                    },
                )
                return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[req_path])

            if msg.member == "SelectDevices":
                tok = msg.body[1]["handle_token"].value
                req_path = f"/org/freedesktop/portal/desktop/request/1_42/{tok}"
                asyncio.get_running_loop().call_soon(self._emit_response, req_path, 0, {})
                return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[req_path])

            if msg.member == "Start":
                tok = msg.body[2]["handle_token"].value
                req_path = f"/org/freedesktop/portal/desktop/request/1_42/{tok}"
                res: dict[str, Any] = {"devices": Variant("u", self.rd_devices)}
                if self.rd_restore_token is not None:
                    res["restore_token"] = Variant("s", self.rd_restore_token)
                asyncio.get_running_loop().call_soon(
                    self._emit_response, req_path, self.rd_start_code, res
                )
                return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[req_path])

            if msg.member == "NotifyKeyboardKeycode":
                self.key_events.append((int(msg.body[2]), int(msg.body[3])))
                return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[])

        return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[])


@pytest.mark.asyncio
async def test_global_shortcuts_locked_qwertz_map_bind_dispatch_and_teardown() -> None:
    # 1. Verify exact locked QWERTZ shortcut map (zero Q risk; Super+Shift+Y promoted for Bio-Feedback)
    by_id = {s.shortcut_id: s for s in LOCKED_SHORTCUTS}
    assert set(by_id.keys()) == {
        SHORTCUT_ID_ATTENTION,
        SHORTCUT_ID_CAPTURE,
        SHORTCUT_ID_BOARD,
        SHORTCUT_ID_CHAT,
        SHORTCUT_ID_SESSIONS,
        SHORTCUT_ID_BIOFEEDBACK,
        SHORTCUT_ID_DICTATION,
    }
    assert by_id[SHORTCUT_ID_ATTENTION].preferred_trigger == "LOGO+SHIFT+a"
    assert by_id[SHORTCUT_ID_CAPTURE].preferred_trigger == "LOGO+SHIFT+s"
    assert by_id[SHORTCUT_ID_BOARD].preferred_trigger == "LOGO+SHIFT+w"
    assert by_id[SHORTCUT_ID_CHAT].preferred_trigger == "LOGO+SHIFT+d"
    assert by_id[SHORTCUT_ID_SESSIONS].preferred_trigger == "LOGO+SHIFT+x"
    assert by_id[SHORTCUT_ID_BIOFEEDBACK].preferred_trigger == "LOGO+SHIFT+y"
    assert by_id[SHORTCUT_ID_DICTATION].preferred_trigger == "CTRL+ALT+space"

    triggers_lower = {s.preferred_trigger.lower() for s in LOCKED_SHORTCUTS}
    assert not any(t.endswith("+q") for t in triggers_lower)

    # 2. Bind + Activated signal dispatch + clean Session.Close()
    activated: list[str] = []
    bus = _FakePortalBus()
    mgr = GlobalShortcutsManager(
        on_activated=lambda sid: _append_async(activated, sid),
        timeout=2.0,
        bind_timeout=2.0,
    )
    assert await mgr.start(bus=bus) is True
    assert mgr.active is True
    assert set(mgr.bound_shortcuts.keys()) == set(by_id.keys())

    # Emit Activated for dictation & board
    for sid in (SHORTCUT_ID_DICTATION, SHORTCUT_ID_BOARD):
        bus.handlers[0](
            SimpleNamespace(
                message_type=MessageType.SIGNAL,
                interface=PORTAL_GLOBAL_SHORTCUTS_INTERFACE,
                member="Activated",
                path="/org/freedesktop/portal/desktop",
                body=[mgr.session_handle, sid, 12345, {}],
            )
        )
    await asyncio.sleep(0.02)
    assert activated == [SHORTCUT_ID_DICTATION, SHORTCUT_ID_BOARD]

    await mgr.stop()
    assert bus.closed_sessions == ["/org/freedesktop/portal/desktop/session/1_42/gs1"]
    assert mgr.active is False

    # 3. Graceful failure when portal is absent
    bus_down = _FakePortalBus(portal_available=False)
    mgr2 = GlobalShortcutsManager(timeout=1.0, bind_timeout=1.0)
    assert await mgr2.start(bus=bus_down) is False
    await mgr2.stop()


async def _append_async(target: list[str], value: str) -> None:
    target.append(value)


def test_hotkey_setup_left_hand_qwertz_specs_and_no_mood_remnants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    specs = default_hotkey_specs()
    assert [(s.slot, s.binding) for s in specs] == [
        ("attention", DEFAULT_BINDING),
        ("capture", DEFAULT_CAPTURE_BINDING),
        ("board", DEFAULT_BOARD_BINDING),
        ("chat", DEFAULT_CHAT_BINDING),
        ("sessions", DEFAULT_SESSIONS_BINDING),
        ("biofeedback", DEFAULT_BIOFEEDBACK_BINDING),
    ]
    assert not any("mood" in s.slot.lower() or "mood" in s.entry_path.lower() for s in specs)
    assert not any(s.binding.lower().endswith("q") for s in specs)
    assert not hasattr(hs_mod, "DEFAULT_MOOD_BINDING")
    assert not hasattr(hs_mod, "DEFAULT_MOOD_ENTRY_PATH")

    # End-to-end atomic install -> check -> remove using in-memory gsettings store
    entries: dict[str, dict[str, str]] = {}
    paths: list[str] = []

    def _fake_gsettings(cmd: list[str], **_kw: Any) -> SimpleNamespace:
        nonlocal paths
        op, schema, key = cmd[1], cmd[2], cmd[3]
        if op == "get":
            if schema == hs_mod.MEDIA_KEYS_SCHEMA:
                return SimpleNamespace(
                    returncode=0, stdout=hs_mod.format_gvariant_str_list(paths), stderr=""
                )
            p = schema.split(":", 1)[1]
            return SimpleNamespace(
                returncode=0,
                stdout=hs_mod.format_gvariant_str(entries.get(p, {}).get(key, "")),
                stderr="",
            )
        if op == "set":
            if schema == hs_mod.MEDIA_KEYS_SCHEMA:
                paths = hs_mod.parse_gvariant_str_list(cmd[4])
            else:
                p = schema.split(":", 1)[1]
                entries.setdefault(p, {})[key] = hs_mod.parse_gvariant_str(cmd[4])
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if op == "reset":
            p = schema.split(":", 1)[1]
            entries.get(p, {}).pop(key, None)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="err")

    which_fn = lambda n: "/usr/bin/gsettings" if n == "gsettings" else None  # noqa: E731
    res_inst = install_hotkeys(specs, runner=_fake_gsettings, which=which_fn)
    assert all(r.ok and r.installed for r in res_inst)
    assert len(paths) == 6

    res_chk = check_hotkeys(specs, runner=_fake_gsettings, which=which_fn)
    assert all(r.ok and r.installed for r in res_chk)

    res_rem = remove_hotkeys(specs, runner=_fake_gsettings, which=which_fn)
    assert all(r.ok and not r.installed for r in res_rem)
    assert paths == []


@pytest.mark.asyncio
async def test_media_mute_controller_pauses_only_playing_mpris_and_restores_pipewire() -> None:
    assert parse_wpctl_muted("Volume: 0.72") is False
    assert parse_wpctl_muted("Volume: 0.72 [MUTED]") is True

    mpris_calls: list[tuple[str, str]] = []
    wpctl_calls: list[list[str]] = []

    class _FakeMprisBus:
        async def call(self, msg: Any) -> Any:
            if msg.member == "ListNames":
                return SimpleNamespace(
                    message_type=MessageType.METHOD_RETURN,
                    body=[
                        [
                            "org.freedesktop.DBus",
                            "org.mpris.MediaPlayer2.spotify",
                            "org.mpris.MediaPlayer2.firefox.instance1",
                        ]
                    ],
                )
            if msg.interface == PROPERTIES_INTERFACE and msg.member == "Get":
                status = "Playing" if msg.destination.endswith("spotify") else "Paused"
                return SimpleNamespace(
                    message_type=MessageType.METHOD_RETURN,
                    body=[Variant("s", status)],
                )
            if msg.interface == MPRIS_PLAYER_INTERFACE and msg.path == MPRIS_OBJECT_PATH:
                mpris_calls.append((str(msg.destination), str(msg.member)))
                return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[])
            return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[])

    sink_state = {"muted": False}

    async def _fake_wpctl(cmd: list[str], _timeout: float) -> tuple[int, str, str]:
        wpctl_calls.append(cmd)
        if cmd[1] == "get-volume":
            return 0, ("Volume: 0.55 [MUTED]\n" if sink_state["muted"] else "Volume: 0.55\n"), ""
        if cmd[1] == "set-mute":
            sink_state["muted"] = cmd[3] == "1"
            return 0, "", ""
        return 1, "", "unknown"

    bus = _FakeMprisBus()
    ctrl = MediaMuteController(
        bus_getter=lambda: bus,
        command_runner=_fake_wpctl,
        which=lambda n: "/usr/bin/wpctl" if n == "wpctl" else None,
    )

    # Case 1: Sink was unmuted -> mutes sink, pauses ONLY spotify (not paused firefox)
    snap = await ctrl.mute_and_pause()
    assert snap.sink_was_muted is False
    assert snap.sink_muted_by_us is True
    assert snap.paused_players == ["org.mpris.MediaPlayer2.spotify"]
    assert sink_state["muted"] is True
    assert mpris_calls == [("org.mpris.MediaPlayer2.spotify", "Pause")]

    # Restore unmutes sink and resumes ONLY spotify (idempotent on second call)
    await ctrl.restore()
    await ctrl.restore()
    assert sink_state["muted"] is False
    assert mpris_calls == [
        ("org.mpris.MediaPlayer2.spotify", "Pause"),
        ("org.mpris.MediaPlayer2.spotify", "Play"),
    ]

    # Case 2: Sink was ALREADY muted -> restore MUST keep it muted
    sink_state["muted"] = True
    wpctl_calls.clear()
    snap2 = await ctrl.mute_and_pause()
    assert snap2.sink_was_muted is True
    assert snap2.sink_muted_by_us is False
    await ctrl.restore()
    assert sink_state["muted"] is True
    assert not any(c[1] == "set-mute" for c in wpctl_calls)


@pytest.mark.asyncio
async def test_dictation_end_to_end_paste_cleanup_error_safety_cap_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SANDBOX", raising=False)
    monkeypatch.delenv("SANDBOX_NAME", raising=False)

    # Sandbox enforcement
    monkeypatch.setenv("SANDBOX", "antigravity")
    with pytest.raises(SandboxForbiddenError):
        dict_mod.ensure_host_dictation_environment()
    monkeypatch.delenv("SANDBOX", raising=False)

    # 1. Happy path: 0700 runtime dir, 0600 WAV, pw-record args, immediate media restore,
    #    /v1/audio/dictations upload, WAV unlinked in finally, wl-copy + single Ctrl+V via RemoteDesktop,
    #    0600 restore_token persisted!
    runtime_dir = tmp_path / "runtime-dictation"
    token_path = tmp_path / "state" / "remote-desktop-token"
    spawned_cmds: list[list[str]] = []
    copied_texts: list[str] = []
    recording_states: list[bool] = []
    notices: list[tuple[str, str]] = []
    mute_events: list[str] = []

    class _FakeProc:
        def __init__(self, wav_path: Path) -> None:
            self.returncode: int | None = None
            self._wav_path = wav_path

        def send_signal(self, _sig: int) -> None:
            self._wav_path.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
            self.returncode = 0

        def terminate(self) -> None:
            self.returncode = 0

        def kill(self) -> None:
            self.returncode = -9

        async def wait(self) -> int:
            return self.returncode or 0

    async def _fake_spawn(*cmd: str, **_kw: Any) -> _FakeProc:
        cmd_list = list(cmd)
        spawned_cmds.append(cmd_list)
        return _FakeProc(Path(cmd_list[-1]))

    class _RecordingMediaMute(MediaMuteController):
        async def mute_and_pause(self) -> Any:
            mute_events.append("mute")
            return await super().mute_and_pause()

        async def restore(self) -> Any:
            mute_events.append("restore")
            return await super().restore()

    dictation_requests: list[tuple[str, str]] = []

    def _router_handler(req: httpx.Request) -> httpx.Response:
        dictation_requests.append((req.url.path, req.headers.get("x-client-id", "")))
        return httpx.Response(
            200,
            json={
                "text": "Hello Wayland world.",
                "raw_text": "uh hello wayland world",
                "duration_s": 1.4,
            },
        )

    router_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_router_handler),
        base_url="http://127.0.0.1:21080",
    )
    portal_bus = _FakePortalBus(rd_restore_token="opaque-token-v2")

    recorder = PipeWireAudioRecorder(
        runtime_dir=runtime_dir,
        which=lambda n: "/usr/bin/pw-record" if n == "pw-record" else None,
        process_spawner=_fake_spawn,
    )
    transcriber = DictationTranscriptionClient(
        router_base_url="http://127.0.0.1:21080/v1",
        http_client=router_client,
    )
    paster = WaylandPasteController(
        bus_getter=lambda: portal_bus,
        token_path=token_path,
        wl_copy_runner=lambda t: _copy_ok(copied_texts, t),
    )
    ctrl = DictationController(
        media_mute=_RecordingMediaMute(which=lambda _n: None),
        recorder=recorder,
        transcriber=transcriber,
        paster=paster,
        max_duration_seconds=180.0,
        on_state_changed=recording_states.append,
        on_notify=lambda t, b: _append_notice(notices, t, b),
    )

    # Press 1 -> start recording
    r_start = await ctrl.toggle()
    assert r_start.ok is True
    assert ctrl.recording is True
    assert recording_states == [True]
    assert mute_events == ["mute"]
    assert stat.S_IMODE(os.stat(runtime_dir).st_mode) == 0o700
    wav_path = recorder.wav_path
    assert wav_path is not None and wav_path.parent == runtime_dir
    assert stat.S_IMODE(os.stat(wav_path).st_mode) == 0o600
    assert spawned_cmds[-1][:7] == [
        "/usr/bin/pw-record",
        "--rate",
        "16000",
        "--channels",
        "1",
        "--format",
        "s16",
    ]

    # Press 2 -> stop, restore media, transcribe, unlink WAV, wl-copy + single Ctrl+V
    r_stop = await ctrl.toggle()
    assert r_stop.ok is True
    assert r_stop.text == "Hello Wayland world."
    assert r_stop.copied is True
    assert r_stop.pasted is True
    assert r_stop.fallback_notified is False
    assert ctrl.recording is False
    assert recording_states == [True, False]
    assert mute_events == ["mute", "restore"]
    assert not wav_path.exists(), "Temp WAV must be unlinked immediately in finally:"
    assert dictation_requests == [("/v1/audio/dictations", "mypai-desktop-bridge")]
    assert copied_texts == ["Hello Wayland world."]

    # Strictly 4 evdev events: LeftCtrl down, V down, V up, LeftCtrl up (NEVER arbitrary typing!)
    assert portal_bus.key_events == [
        (EVDEV_KEY_LEFTCTRL, KEY_STATE_PRESSED),
        (EVDEV_KEY_V, KEY_STATE_PRESSED),
        (EVDEV_KEY_V, KEY_STATE_RELEASED),
        (EVDEV_KEY_LEFTCTRL, KEY_STATE_RELEASED),
    ]
    # SelectDevices requested KEYBOARD ONLY + persist_mode=2
    sel_call = next(c for c in portal_bus.calls if c.member == "SelectDevices")
    assert sel_call.body[1]["types"].value == REMOTE_DESKTOP_DEVICE_KEYBOARD
    assert sel_call.body[1]["persist_mode"].value == REMOTE_DESKTOP_PERSIST_UNTIL_REVOKED
    assert portal_bus.closed_sessions == ["/org/freedesktop/portal/desktop/session/1_42/rd1"]

    # Opaque restore_token saved with strict 0600 permissions
    assert token_path.read_text(encoding="utf-8").strip() == "opaque-token-v2"
    assert stat.S_IMODE(os.stat(token_path).st_mode) == 0o600

    # 2. RemoteDesktop declined -> seamless clipboard-only + subtle desktop notification
    portal_declined = _FakePortalBus(rd_start_code=1)
    paster_fb = WaylandPasteController(
        bus_getter=lambda: portal_declined,
        token_path=token_path,
        wl_copy_runner=lambda t: _copy_ok(copied_texts, t),
    )
    ctrl_fb = DictationController(
        media_mute=_RecordingMediaMute(which=lambda _n: None),
        recorder=PipeWireAudioRecorder(
            runtime_dir=runtime_dir,
            which=lambda n: "/usr/bin/pw-record" if n == "pw-record" else None,
            process_spawner=_fake_spawn,
        ),
        transcriber=transcriber,
        paster=paster_fb,
        on_notify=lambda t, b: _append_notice(notices, t, b),
    )
    await ctrl_fb.start()
    r_fb = await ctrl_fb.stop()
    assert r_fb.ok is True
    assert r_fb.copied is True
    assert r_fb.pasted is False
    assert r_fb.fallback_notified is True
    assert notices[-1][1] == FALLBACK_COPY_NOTIFICATION_BODY

    # 3. Transcription failure still unlinks temp WAV and restores media
    err_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(503, text="stt offline")),
        base_url="http://127.0.0.1:21080",
    )
    rec_err = PipeWireAudioRecorder(
        runtime_dir=runtime_dir,
        which=lambda n: "/usr/bin/pw-record" if n == "pw-record" else None,
        process_spawner=_fake_spawn,
    )
    ctrl_err = DictationController(
        media_mute=_RecordingMediaMute(which=lambda _n: None),
        recorder=rec_err,
        transcriber=DictationTranscriptionClient(
            router_base_url="http://127.0.0.1:21080/v1",
            http_client=err_client,
        ),
        paster=paster_fb,
    )
    await ctrl_err.start()
    err_wav = rec_err.wav_path
    assert err_wav is not None and err_wav.exists()
    r_err = await ctrl_err.stop()
    assert r_err.ok is False
    assert not err_wav.exists(), "Temp WAV must be unlinked even when transcription errors"

    # 4. Shutdown while recording restores media and unlinks WAV cleanly
    mute_events.clear()
    rec_sd = PipeWireAudioRecorder(
        runtime_dir=runtime_dir,
        which=lambda n: "/usr/bin/pw-record" if n == "pw-record" else None,
        process_spawner=_fake_spawn,
    )
    ctrl_sd = DictationController(
        media_mute=_RecordingMediaMute(which=lambda _n: None),
        recorder=rec_sd,
        transcriber=transcriber,
        paster=paster_fb,
    )
    await ctrl_sd.start()
    sd_wav = rec_sd.wav_path
    assert sd_wav is not None and sd_wav.exists()
    await ctrl_sd.shutdown()
    assert ctrl_sd.recording is False
    assert mute_events == ["mute", "restore"]
    assert not sd_wav.exists()

    await router_client.aclose()
    await err_client.aclose()


async def _copy_ok(bucket: list[str], text: str) -> bool:
    bucket.append(text)
    return True


async def _append_notice(bucket: list[tuple[str, str]], title: str, body: str) -> None:
    bucket.append((title, body))


@pytest.mark.asyncio
async def test_dictation_cancellation_cleanup_during_stop_wait_and_start_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancellation during pw-record wait() or start()/mute_and_pause() never leaks WAV or mute state."""
    monkeypatch.delenv("SANDBOX", raising=False)
    monkeypatch.delenv("SANDBOX_NAME", raising=False)

    runtime_dir = tmp_path / "runtime-cancel"

    # 1. Cancellation during PipeWireAudioRecorder.stop() await proc.wait() unlinks WAV & kills proc
    wait_started = asyncio.Event()
    killed = False

    class _HangingProc:
        def __init__(self, wav_path: Path) -> None:
            self.returncode: int | None = None
            self._wav_path = wav_path

        def send_signal(self, _sig: int) -> None:
            self._wav_path.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")

        def terminate(self) -> None:
            return None

        def kill(self) -> None:
            nonlocal killed
            killed = True
            self.returncode = -9

        async def wait(self) -> int:
            wait_started.set()
            await asyncio.sleep(30.0)
            return 0

    async def _spawn_hanging(*cmd: str, **_kw: Any) -> _HangingProc:
        return _HangingProc(Path(cmd[-1]))

    mute_events: list[str] = []

    class _TrackMute(MediaMuteController):
        async def mute_and_pause(self) -> Any:
            mute_events.append("mute")
            return await super().mute_and_pause()

        async def restore(self) -> Any:
            mute_events.append("restore")
            return await super().restore()

    rec = PipeWireAudioRecorder(
        runtime_dir=runtime_dir,
        which=lambda n: "/usr/bin/pw-record" if n == "pw-record" else None,
        process_spawner=_spawn_hanging,
    )
    ctrl = DictationController(
        media_mute=_TrackMute(which=lambda _n: None),
        recorder=rec,
    )
    res = await ctrl.start()
    assert res.ok is True
    wav_path = rec.wav_path
    assert wav_path is not None and wav_path.exists()

    stop_task = asyncio.create_task(ctrl.stop())
    await wait_started.wait()
    stop_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stop_task

    assert killed is True
    assert not wav_path.exists(), "Temp WAV must be unlinked on cancellation during proc.wait()"
    assert rec.wav_path is None
    assert ctrl.recording is False
    assert mute_events == ["mute", "restore"]

    # 2. Cancellation during mute_and_pause() in start() rolls back media mute cleanly
    mute_started = asyncio.Event()
    rollback_events: list[str] = []

    class _CancelDuringMute(MediaMuteController):
        async def mute_and_pause(self) -> Any:
            rollback_events.append("mute_begin")
            self._snapshot = dict_mod.MediaMuteSnapshot(
                sink_was_muted=False,
                sink_muted_by_us=True,
                paused_players=["org.mpris.MediaPlayer2.spotify"],
            )
            mute_started.set()
            await asyncio.sleep(30.0)
            return self._snapshot

        async def restore(self) -> Any:
            rollback_events.append("restore")
            return await super().restore()

    ctrl_cancel_mute = DictationController(
        media_mute=_CancelDuringMute(which=lambda _n: None),
        recorder=PipeWireAudioRecorder(
            runtime_dir=runtime_dir,
            which=lambda n: "/usr/bin/pw-record" if n == "pw-record" else None,
            process_spawner=_spawn_hanging,
        ),
    )
    t_mute = asyncio.create_task(ctrl_cancel_mute.start())
    await mute_started.wait()
    t_mute.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_mute

    assert ctrl_cancel_mute.recording is False
    assert rollback_events == ["mute_begin", "restore"]

    # 3. Cancellation during recorder.start() in start() rolls back media mute & unlinks WAV
    spawn_started = asyncio.Event()
    spawn_rollback_events: list[str] = []

    class _TrackMute2(MediaMuteController):
        async def mute_and_pause(self) -> Any:
            spawn_rollback_events.append("mute")
            return await super().mute_and_pause()

        async def restore(self) -> Any:
            spawn_rollback_events.append("restore")
            return await super().restore()

    async def _hanging_spawn(*_cmd: str, **_kw: Any) -> Any:
        spawn_started.set()
        await asyncio.sleep(30.0)

    ctrl_cancel_spawn = DictationController(
        media_mute=_TrackMute2(which=lambda _n: None),
        recorder=PipeWireAudioRecorder(
            runtime_dir=runtime_dir,
            which=lambda n: "/usr/bin/pw-record" if n == "pw-record" else None,
            process_spawner=_hanging_spawn,
        ),
    )
    t_spawn = asyncio.create_task(ctrl_cancel_spawn.start())
    await spawn_started.wait()
    t_spawn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_spawn

    assert ctrl_cancel_spawn.recording is False
    assert spawn_rollback_events == ["mute", "restore"]
    assert list(runtime_dir.glob("*.wav")) == []


def test_attention_gui_routing_pill_inline_a2ui_and_zero_mood_artifacts() -> None:
    """Verify GTK4 AttentionController 4-mode routing, symbolic icons, inline A2UI, and zero Mood code."""
    recorded: list[tuple[str, str, dict[str, Any] | None]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8")) if req.content else None
        recorded.append((req.method, req.url.path, body))
        if req.url.path == "/v1/presence":
            return httpx.Response(
                200, json={"routing_mode": "auto", "preferred_channel": "desktop"}
            )
        if req.url.path == "/v1/presence/routing":
            return httpx.Response(
                200,
                json={
                    "routing_mode": (body or {}).get("mode", "auto"),
                    "preferred_channel": "messenger",
                },
            )
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client(transport=httpx.MockTransport(_handler), base_url="http://gateway")
    ctrl = AttentionController(gateway_url="http://gateway", token="cb-tok", http_client=client)

    pres = ctrl.fetch_presence()
    assert pres["routing_mode"] == "auto"

    res = ctrl.set_routing_mode("mobile")
    assert res["routing_mode"] == "mobile"
    assert ("POST", "/v1/presence/routing", {"mode": "mobile"}) in recorded

    with pytest.raises(AttentionError):
        ctrl.set_routing_mode(cast(Any, "invalid"))

    ctrl.answer_ask("AK-99", answer="ok", form_answers={"energy": "4", "slept_well": True})
    assert (
        "POST",
        "/v1/asks/AK-99/answer",
        {
            "selected_options": [],
            "answer": "ok",
            "resolved_by": "desktop",
            "form_answers": {"energy": "4", "slept_well": True},
        },
    ) in recorded

    # Routing pill formatting matches wireframe 06
    assert format_routing_pill_label("auto", "desktop") == "Auto · Desktop"
    assert format_routing_pill_label("auto", "messenger") == "Auto · Mobile"
    assert format_routing_pill_label("desktop") == "Desktop"
    assert format_routing_pill_label("mobile") == "Mobile"
    assert format_routing_pill_label("dnd") == "DND"

    # Symbolic icons + inline A2UI extraction (Phase 19 Bio-Feedback ready)
    item = AttentionItemResponse(
        id="AK-bio1",
        short_id="AK-bio1",
        kind="ask",
        urgency="normal",
        title="Morning Check-In",
        metadata={
            "ui_surface": {
                "version": "a2ui/0.8",
                "surface_id": "bio-morning-1",
                "components": [
                    {
                        "type": "choice_group",
                        "id": "energy",
                        "label": "Energy",
                        "options": ["low", "medium", "high"],
                        "default": "medium",
                    },
                    {"type": "toggle", "id": "rested", "label": "Well rested", "default": True},
                ],
                "actions": [{"id": "submit", "label": "Save", "style": "primary"}],
            }
        },
    )
    assert item_symbolic_icon(item) == "dialog-question-symbolic"
    surf = extract_item_ui_surface(item)
    assert surf is not None
    assert surf.surface_id == "bio-morning-1"

    # Zero leftover Mood tab or --mood CLI flag in attention_gui.py
    src = inspect.getsource(ag_mod)
    assert "--mood" not in src
    assert "MoodView" not in src
    assert "fetch_mood" not in src
    client.close()
