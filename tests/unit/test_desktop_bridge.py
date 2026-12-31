"""Unit tests for Phase 8 mypai-desktop-bridge, event-driven D-Bus backend, attachments, and client."""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from dbus_fast import MessageType

from mypai.desktop import bridge as bridge_mod
from mypai.desktop import dbus_backend as dbus_mod
from mypai.desktop.bridge import (
    DesktopBridgeService,
    DesktopDbusBackend,
    create_bridge_app,
    sanitize_desktop_attachment_name,
)
from mypai.desktop.dbus_backend import (
    DCONF_NOTIFY_MATCH_RULE,
    DCONF_WRITER_INTERFACE,
    DCONF_WRITER_PATH,
    DesktopPresenceSnapshot,
    dconf_notify_affects_key,
)
from mypai.desktop.dialog import parse_dialog_spec
from mypai.desktop.system_ops import (
    ALLOWED_RESTART_UNITS,
    UPGRADE_TARGET_PLAN,
    SystemOpsManager,
)
from mypai.gateway.desktop_client import DesktopBridgeClient


class FakeDbusBackend(DesktopDbusBackend):
    """In-memory stub replacing python-dbus-fast for offline unit testing."""

    def __init__(self, *, afk_threshold_ms: int = 300_000) -> None:
        super().__init__(afk_threshold_ms=afk_threshold_ms)
        self._connected = True
        self.idle_ms = 12_000
        self.locked = False
        self.dnd = False
        self.next_nid = 100
        self.sent: list[dict[str, Any]] = []
        self.closed_nids: list[int] = []

    async def connect(self) -> bool:
        self._connected = True
        return True

    async def disconnect(self) -> None:
        self._connected = False

    async def get_idle_ms(self) -> int:
        return self.idle_ms

    async def is_locked(self) -> bool:
        return self.locked

    async def is_dnd(self) -> bool:
        return self.dnd

    async def emit_presence(
        self,
        *,
        active: bool | None = None,
        idle_ms: int | None = None,
        locked: bool | None = None,
        dnd: bool | None = None,
    ) -> None:
        if idle_ms is not None:
            self.idle_ms = idle_ms
            self._idle_ms = idle_ms
            self._is_afk = idle_ms >= self._afk_threshold_ms
        if locked is not None:
            self.locked = locked
            self._locked = locked
        if dnd is not None:
            self.dnd = dnd
            self._dnd = dnd
        if active is not None:
            self._is_afk = not active and not self._locked and not self._dnd
        await self._emit_presence_if_changed(force=True)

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
        nid = replaces_id if replaces_id > 0 else self.next_nid
        if replaces_id <= 0:
            self.next_nid += 1
        self.sent.append(
            {
                "nid": nid,
                "title": title,
                "body": body,
                "urgency": urgency,
                "app_icon": app_icon,
                "actions": list(actions or []),
                "replaces_id": replaces_id,
                "image_path": image_path,
                "resident": resident,
                "expire_timeout": expire_timeout,
            }
        )
        return nid

    async def close_notification(self, notification_id: int) -> None:
        self.closed_nids.append(notification_id)


class _MockNotifIface:
    def __init__(self) -> None:
        self.action_cb: Any = None
        self.closed_cb: Any = None
        self.notify_calls: list[dict[str, Any]] = []
        self.closed_ids: list[int] = []
        self.next_id = 10

    def on_action_invoked(self, cb: Any) -> None:
        self.action_cb = cb

    def on_notification_closed(self, cb: Any) -> None:
        self.closed_cb = cb

    async def call_notify(
        self,
        app_name: str,
        replaces_id: int,
        app_icon: str,
        summary: str,
        body: str,
        actions: list[str],
        hints: dict[str, Any],
        expire_timeout: int,
    ) -> int:
        nid = replaces_id if replaces_id > 0 else self.next_id
        if replaces_id <= 0:
            self.next_id += 1
        self.notify_calls.append(
            {
                "app_name": app_name,
                "replaces_id": replaces_id,
                "app_icon": app_icon,
                "summary": summary,
                "body": body,
                "actions": actions,
                "hints": hints,
                "expire_timeout": expire_timeout,
            }
        )
        return nid

    async def call_close_notification(self, nid: int) -> None:
        self.closed_ids.append(nid)


class _MockScreenSaverIface:
    def __init__(self, *, active: bool = False) -> None:
        self.active = active
        self.active_cb: Any = None

    def on_active_changed(self, cb: Any) -> None:
        self.active_cb = cb

    async def call_get_active(self) -> bool:
        return self.active


class _MockIdleMonitorIface:
    def __init__(self, *, idle_ms: int = 500) -> None:
        self.idle_ms = idle_ms
        self.watch_cb: Any = None
        self.next_watch_id = 1
        self.idle_watches_added: list[tuple[int, int]] = []
        self.active_watches_added: list[int] = []
        self.removed_watches: list[int] = []

    def on_watch_fired(self, cb: Any) -> None:
        self.watch_cb = cb

    async def call_get_idletime(self) -> int:
        return self.idle_ms

    async def call_add_idle_watch(self, interval_ms: int) -> int:
        wid = self.next_watch_id
        self.next_watch_id += 1
        self.idle_watches_added.append((wid, interval_ms))
        return wid

    async def call_add_user_active_watch(self) -> int:
        wid = self.next_watch_id
        self.next_watch_id += 1
        self.active_watches_added.append(wid)
        return wid

    async def call_remove_watch(self, watch_id: int) -> None:
        self.removed_watches.append(watch_id)


class _MockDBusIface:
    def __init__(self) -> None:
        self.added_matches: list[str] = []
        self.removed_matches: list[str] = []

    async def call_add_match(self, rule: str) -> None:
        self.added_matches.append(rule)

    async def call_remove_match(self, rule: str) -> None:
        self.removed_matches.append(rule)


class _MockProxy:
    def __init__(self, ifaces: dict[str, Any]) -> None:
        self._ifaces = ifaces

    def get_interface(self, name: str) -> Any:
        return self._ifaces[name]


class _MockMessageBus:
    def __init__(
        self,
        *,
        notif: _MockNotifIface,
        screensaver: _MockScreenSaverIface,
        idle: _MockIdleMonitorIface,
        dbus: _MockDBusIface,
    ) -> None:
        self.connected = True
        self.disconnected = False
        self.handlers: list[Any] = []
        self._proxies = {
            "org.freedesktop.Notifications": _MockProxy({"org.freedesktop.Notifications": notif}),
            "org.gnome.ScreenSaver": _MockProxy({"org.gnome.ScreenSaver": screensaver}),
            "org.gnome.Mutter.IdleMonitor": _MockProxy({"org.gnome.Mutter.IdleMonitor": idle}),
            "org.freedesktop.DBus": _MockProxy({"org.freedesktop.DBus": dbus}),
        }

    async def introspect(self, bus_name: str, path: str) -> dict[str, str]:
        return {"bus_name": bus_name, "path": path}

    def get_proxy_object(self, bus_name: str, path: str, intro: Any) -> _MockProxy:
        del path, intro
        return self._proxies[bus_name]

    def add_message_handler(self, handler: Any) -> None:
        self.handlers.append(handler)

    def remove_message_handler(self, handler: Any) -> None:
        if handler in self.handlers:
            self.handlers.remove(handler)

    def disconnect(self) -> None:
        self.connected = False
        self.disconnected = True


def _mock_gateway_client(
    recorded: list[tuple[str, dict[str, Any], str]],
    *,
    attachments: dict[str, tuple[bytes, dict[str, str]]] | None = None,
    attachment_requests: list[tuple[str, str]] | None = None,
) -> httpx.AsyncClient:
    def _handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization", "")
        if request.method == "GET" and request.url.path.startswith("/v1/attachments/"):
            att_id = request.url.path.rsplit("/", 1)[-1]
            if attachment_requests is not None:
                attachment_requests.append((att_id, auth))
            if attachments and att_id in attachments:
                data, headers = attachments[att_id]
                return httpx.Response(200, content=data, headers=headers)
            return httpx.Response(404, json={"error": "not found"})

        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        recorded.append((request.url.path, body, auth))
        if request.url.path == "/v1/ui/tickets":
            return httpx.Response(200, json={"url": "http://127.0.0.1:22085/ui/auth?ticket=t-1"})
        return httpx.Response(200, json={"ok": True})

    return httpx.AsyncClient(transport=httpx.MockTransport(_handler), base_url="http://gateway")


def test_parse_dialog_spec_variants() -> None:
    ap = parse_dialog_spec(
        {
            "kind": "approval",
            "request_id": "AP-07",
            "title": "Run deployment",
            "summary": "kubectl apply -f prod.yaml",
            "source": "dagu",
            "risk": "high",
        }
    )
    assert ap.kind == "approval"
    assert ap.risk == "high"
    assert ap.request_id == "AP-07"

    ask_single = parse_dialog_spec(
        {
            "kind": "ask",
            "request_id": "AK-01",
            "question": "Pick DB",
            "options": ["PostgreSQL", "SQLite"],
            "default_option": "PostgreSQL",
        }
    )
    assert len(ask_single.questions) == 1
    assert ask_single.questions[0].options == ["PostgreSQL", "SQLite"]
    assert ask_single.questions[0].allow_multiple is False

    ask_multi = parse_dialog_spec(
        {
            "kind": "ask",
            "request_id": "AK-02",
            "questions": [
                {
                    "id": "langs",
                    "question": "Languages",
                    "options": ["Py", "Go"],
                    "allow_multiple": True,
                },
                {"id": "notes", "question": "Extra notes", "free_text": True},
            ],
        }
    )
    assert len(ask_multi.questions) == 2
    assert ask_multi.questions[0].allow_multiple is True
    assert ask_multi.questions[1].free_text is True


def test_dconf_notify_affects_key_variants() -> None:
    assert dconf_notify_affects_key("/org/gnome/desktop/notifications/show-banners", [""]) is True
    assert dconf_notify_affects_key("/org/gnome/desktop/notifications/show-banners", []) is True
    assert dconf_notify_affects_key("/org/gnome/desktop/notifications/", ["show-banners"]) is True
    assert dconf_notify_affects_key("/org/gnome/desktop/notifications/", [""]) is True
    assert dconf_notify_affects_key("/org/gnome/desktop/", ["notifications/"]) is True
    assert (
        dconf_notify_affects_key("/org/gnome/desktop/notifications/", ["show-in-lock-screen"])
        is False
    )
    assert dconf_notify_affects_key("/org/gnome/shell/", ["favorite-apps"]) is False


@pytest.mark.asyncio
async def test_event_driven_dbus_backend_signals_and_teardown() -> None:
    notif = _MockNotifIface()
    screensaver = _MockScreenSaverIface(active=False)
    idle = _MockIdleMonitorIface(idle_ms=2_000)
    dbus_iface = _MockDBusIface()
    bus = _MockMessageBus(notif=notif, screensaver=screensaver, idle=idle, dbus=dbus_iface)

    dnd_state = {"value": False}
    events: list[DesktopPresenceSnapshot] = []

    async def on_presence(snap: DesktopPresenceSnapshot) -> None:
        events.append(snap)

    backend = DesktopDbusBackend(
        afk_threshold_ms=60_000,
        on_presence_changed=on_presence,
        dnd_reader=lambda: dnd_state["value"],
    )

    async def _create_bus() -> Any:
        return bus

    backend._create_message_bus = _create_bus  # type: ignore[method-assign]

    assert await backend.connect() is True
    assert backend.connected is True
    assert dbus_iface.added_matches == [DCONF_NOTIFY_MATCH_RULE]
    assert len(bus.handlers) == 1
    assert idle.idle_watches_added == [(1, 60_000)]
    assert idle.active_watches_added == []
    assert backend.idle_watch_id == 1
    assert backend.active_watch_id is None
    assert backend.presence_snapshot().active is True

    # 1. ScreenSaver.ActiveChanged(True) -> locked, active=False
    screensaver.active_cb(True)
    await asyncio.sleep(0.02)
    assert events[-1].locked is True
    assert events[-1].active is False

    # ScreenSaver.ActiveChanged(False) -> unlocked, active=True
    screensaver.active_cb(False)
    await asyncio.sleep(0.02)
    assert events[-1].locked is False
    assert events[-1].active is True

    # 2. IdleMonitor WatchFired(idle_watch_id=1) -> AFK + registers AddUserActiveWatch()
    idle.watch_cb(1)
    await asyncio.sleep(0.02)
    assert 1 in idle.removed_watches
    assert idle.active_watches_added == [2]
    assert backend.idle_watch_id is None
    assert backend.active_watch_id == 2
    assert events[-1].active is False
    assert events[-1].idle_ms == 60_000

    # Stale/unknown watch ID is ignored cleanly
    count_before = len(events)
    idle.watch_cb(999)
    await asyncio.sleep(0.02)
    assert len(events) == count_before

    # IdleMonitor WatchFired(active_watch_id=2) -> user active + re-arms AddIdleWatch(60_000)
    idle.watch_cb(2)
    await asyncio.sleep(0.02)
    assert idle.idle_watches_added == [(1, 60_000), (3, 60_000)]
    assert backend.idle_watch_id == 3
    assert backend.active_watch_id is None
    assert events[-1].active is True
    assert events[-1].idle_ms == 0

    # 3. dconf Notify D-Bus signal for show-banners (DND ON -> OFF)
    dnd_state["value"] = True
    unrelated_msg = SimpleNamespace(
        message_type=MessageType.SIGNAL,
        interface=DCONF_WRITER_INTERFACE,
        member="Notify",
        path=DCONF_WRITER_PATH,
        body=["/org/gnome/shell/", ["favorite-apps"], "t0"],
    )
    bus.handlers[0](unrelated_msg)
    await asyncio.sleep(0.02)
    assert events[-1].dnd is False  # unrelated key ignored

    dnd_on_msg = SimpleNamespace(
        message_type=MessageType.SIGNAL,
        interface=DCONF_WRITER_INTERFACE,
        member="Notify",
        path=DCONF_WRITER_PATH,
        body=["/org/gnome/desktop/notifications/", ["show-banners"], "t1"],
    )
    bus.handlers[0](dnd_on_msg)
    await asyncio.sleep(0.02)
    assert events[-1].dnd is True
    assert events[-1].active is False

    dnd_state["value"] = False
    dnd_off_msg = SimpleNamespace(
        message_type=MessageType.SIGNAL,
        interface=DCONF_WRITER_INTERFACE,
        member="Notify",
        path=DCONF_WRITER_PATH,
        body=["/org/gnome/desktop/notifications/show-banners", [""], "t2"],
    )
    bus.handlers[0](dnd_off_msg)
    await asyncio.sleep(0.02)
    assert events[-1].dnd is False
    assert events[-1].active is True

    # 4. Clean teardown removes active idle watch, dconf match, and message handler
    await backend.disconnect()
    assert 3 in idle.removed_watches
    assert dbus_iface.removed_matches == [DCONF_NOTIFY_MATCH_RULE]
    assert bus.handlers == []
    assert bus.disconnected is True
    assert backend.connected is False


@pytest.mark.asyncio
async def test_event_driven_dbus_backend_connect_when_already_afk() -> None:
    notif = _MockNotifIface()
    screensaver = _MockScreenSaverIface(active=False)
    idle = _MockIdleMonitorIface(idle_ms=400_000)
    dbus_iface = _MockDBusIface()
    bus = _MockMessageBus(notif=notif, screensaver=screensaver, idle=idle, dbus=dbus_iface)

    backend = DesktopDbusBackend(afk_threshold_ms=300_000, dnd_reader=lambda: False)

    async def _create_bus() -> Any:
        return bus

    backend._create_message_bus = _create_bus  # type: ignore[method-assign]

    assert await backend.connect() is True
    assert backend.presence_snapshot().active is False
    assert idle.idle_watches_added == []
    assert idle.active_watches_added == [1]
    assert backend.active_watch_id == 1
    await backend.disconnect()


@pytest.mark.asyncio
async def test_dbus_backend_notify_hints_and_zero_polling() -> None:
    notif = _MockNotifIface()
    screensaver = _MockScreenSaverIface(active=False)
    idle = _MockIdleMonitorIface(idle_ms=0)
    dbus_iface = _MockDBusIface()
    bus = _MockMessageBus(notif=notif, screensaver=screensaver, idle=idle, dbus=dbus_iface)

    backend = DesktopDbusBackend(dnd_reader=lambda: False)

    async def _create_bus() -> Any:
        return bus

    backend._create_message_bus = _create_bus  # type: ignore[method-assign]
    await backend.connect()

    # Low-urgency resident status pad with replaces_id, image-path, expire_timeout=0
    nid1 = await backend.notify(
        title="MyPAI Status",
        body="2 pending",
        urgency="low",
        app_icon="dialog-information",
        actions=[("open_ui:/ui", "Open UI")],
        replaces_id=42,
        image_path="/run/user/1000/mypai/desktop-bridge/attachments/AT-1-pad.png",
        resident=True,
        expire_timeout=0,
    )
    assert nid1 == 42
    c1 = notif.notify_calls[-1]
    assert c1["replaces_id"] == 42
    assert c1["expire_timeout"] == 0
    assert c1["hints"]["urgency"].value == 0
    assert c1["hints"]["resident"].value is True
    assert c1["hints"]["image-path"].value.endswith("AT-1-pad.png")
    assert c1["hints"]["desktop-entry"].value == "mypai"

    # Normal urgency with no resident hint
    await backend.notify(title="Info", body="hello", urgency="normal")
    c2 = notif.notify_calls[-1]
    assert c2["hints"]["urgency"].value == 1
    assert "resident" not in c2["hints"]
    assert "image-path" not in c2["hints"]
    assert c2["expire_timeout"] == 5000

    # Critical urgency implies resident=True and expire_timeout=0
    await backend.notify(title="Alert", body="boom", urgency="critical")
    c3 = notif.notify_calls[-1]
    assert c3["hints"]["urgency"].value == 2
    assert c3["hints"]["resident"].value is True
    assert c3["expire_timeout"] == 0

    await backend.disconnect()

    # Verify zero polling loop and zero gsettings subprocess calls in bridge & dbus_backend
    assert not hasattr(DesktopBridgeService, "_presence_loop")
    for mod in (bridge_mod, dbus_mod):
        src = inspect.getsource(mod)
        assert "DEFAULT_DESKTOP_POLL_SECONDS" not in src
        assert "_presence_loop" not in src
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and arg.value == "gsettings":
                        raise AssertionError(f"Found gsettings call in {mod.__name__}")


@pytest.mark.asyncio
async def test_desktop_bridge_presence_actions_dismiss_and_opt_in_dialog(tmp_path: Path) -> None:
    dbus = FakeDbusBackend()
    recorded: list[tuple[str, dict[str, Any], str]] = []
    client = _mock_gateway_client(recorded)

    dialog_calls: list[dict[str, Any]] = []

    async def fake_dialog(spec: dict[str, Any]) -> dict[str, Any]:
        dialog_calls.append(spec)
        if spec["kind"] == "approval":
            return {
                "submitted": True,
                "kind": "approval",
                "request_id": spec["request_id"],
                "decision": "approved",
                "note": "verified diff",
            }
        return {
            "submitted": True,
            "kind": "ask",
            "request_id": spec["request_id"],
            "selected_options": ["Option B"],
            "answer": "Option B",
            "answers": {"q1": "Option B"},
        }

    svc = DesktopBridgeService(
        gateway_url="http://gateway",
        gateway_token="tok-123",
        afk_threshold_ms=300_000,
        dbus_backend=dbus,
        dialog_launcher=fake_dialog,
        http_client=client,
        attachments_dir=tmp_path / "attachments",
    )

    # 1. Event-driven initial presence sync + lock transition callback
    snap = await svc.sync_presence(force_push=True)
    assert snap.active is True
    assert recorded[-1][0] == "/v1/presence/desktop"
    assert recorded[-1][1]["active"] is True
    assert recorded[-1][2] == "Bearer tok-123"

    await dbus.emit_presence(locked=True)
    assert svc.presence.active is False
    assert recorded[-1][0] == "/v1/presence/desktop"
    assert recorded[-1][1]["locked"] is True

    # 2. Direct Approve action button
    nid1 = await svc.send_notification(
        title="AP-01 — test",
        body="summary",
        urgency="critical",
        actions=[("approve:AP-01", "Approve"), ("deny:AP-01", "Deny")],
        request_id="AP-01",
        kind="approval",
    )
    await svc.handle_action_invoked(nid1, "approve:AP-01")
    assert (
        "/v1/approvals/AP-01/resolve",
        {"decision": "approved", "resolved_by": "desktop"},
        "Bearer tok-123",
    ) in recorded
    assert nid1 in dbus.closed_nids

    # 3. Quick-pick Ask action button
    nid2 = await svc.send_notification(
        title="AK-01",
        body="Choose",
        urgency="critical",
        actions=[("pick:AK-01:0", "Fast"), ("pick:AK-01:1", "Safe")],
        request_id="AK-01",
        kind="ask",
        options=["Fast", "Safe"],
    )
    await svc.handle_action_invoked(nid2, "pick:AK-01:1")
    assert (
        "/v1/asks/AK-01/answer",
        {"selected_options": ["Safe"], "answer": "Safe", "resolved_by": "desktop"},
        "Bearer tok-123",
    ) in recorded

    # 4. Opt-in [Details…] approval & [Answer…] ask dialog (form_answers payload!)
    nid3 = await svc.send_notification(
        title="AP-02",
        body="big diff",
        urgency="critical",
        actions=[("details:AP-02", "Details…")],
        request_id="AP-02",
        kind="approval",
        dialog={
            "kind": "approval",
            "request_id": "AP-02",
            "title": "Review",
            "summary": "big diff",
        },
    )
    assert dialog_calls == []
    await svc.handle_action_invoked(nid3, "details:AP-02")
    await asyncio.sleep(0.05)
    assert len(dialog_calls) == 1
    assert any(
        p == "/v1/approvals/AP-02/resolve" and body.get("note") == "verified diff"
        for p, body, _ in recorded
    )

    nid3b = await svc.send_notification(
        title="AK-02",
        body="structured form",
        urgency="critical",
        actions=[("answer:AK-02", "Answer…")],
        request_id="AK-02",
        kind="ask",
        dialog={"kind": "ask", "request_id": "AK-02", "title": "Form", "options": ["Option B"]},
    )
    await svc.handle_action_invoked(nid3b, "answer:AK-02")
    await asyncio.sleep(0.05)
    ask_posts = [body for p, body, _ in recorded if p == "/v1/asks/AK-02/answer"]
    assert len(ask_posts) == 1
    assert ask_posts[0]["form_answers"] == {"q1": "Option B"}
    assert "answers" not in ask_posts[0]

    # 5. User dismiss (reason=2) without acting -> passes reason in /v1/desktop/dismissed
    nid4 = await svc.send_notification(
        title="AP-03",
        body="dismissed",
        urgency="critical",
        request_id="AP-03",
        kind="approval",
    )
    await svc.handle_notification_closed(nid4, 2)
    assert any(
        p == "/v1/desktop/dismissed"
        and body.get("request_id") == "AP-03"
        and body.get("kind") == "approval"
        and body.get("reason") == 2
        for p, body, _ in recorded
    )

    # Dismissing an inform banner does NOT send /v1/desktop/dismissed fallback
    nid6 = await svc.send_notification(
        title="Build OK",
        body="done",
        request_id="IN-01",
        kind="inform",
    )
    await svc.handle_notification_closed(nid6, 2)
    assert not any(
        p == "/v1/desktop/dismissed" and body.get("request_id") == "IN-01"
        for p, body, _ in recorded
    )

    await client.aclose()


@pytest.mark.asyncio
async def test_desktop_bridge_legacy_park_unpark_purge_and_attention_launch(
    tmp_path: Path,
) -> None:
    from mypai.desktop import dialog as dialog_mod

    dbus = FakeDbusBackend()
    recorded: list[tuple[str, dict[str, Any], str]] = []
    client = _mock_gateway_client(recorded)
    attention_launches: list[str] = []

    svc = DesktopBridgeService(
        gateway_url="http://gateway",
        gateway_token="tok",
        dbus_backend=dbus,
        attention_launcher=lambda: attention_launches.append("launched"),
        http_client=client,
        attachments_dir=tmp_path / "attachments",
    )

    # 1. Legacy park:, unpark:, status_pad:unpark, and defer: actions are purged & ignored
    nid1 = await svc.send_notification(
        title="AP-22",
        body="legacy actions ignored",
        urgency="critical",
        request_id="AP-22",
        kind="approval",
    )
    for legacy_key in (
        "park:AP-22",
        "defer:AP-22",
        "unpark:start",
        "unpark:later",
        "status_pad:unpark",
    ):
        await svc.handle_action_invoked(nid1, legacy_key)
    assert not any(p in ("/v1/park", "/v1/unpark") for p, _, _ in recorded)
    assert nid1 not in dbus.closed_nids

    # 2. attention:open launches the Quick-Attention GUI (<200ms)
    await svc.handle_action_invoked(1, "attention:open")
    assert len(attention_launches) == 1

    # 3. Legacy "poll" and retired "status_pad" kinds are rejected
    for retired_kind in ("poll", "status_pad"):
        with pytest.raises(ValueError, match="Unsupported notification kind"):
            await svc.send_notification(title="Old", body=retired_kind, kind=retired_kind)

    # 4. Source-level check: zero /v1/park, /v1/unpark, or defer button remnants in bridge.py & dialog.py
    for mod in (bridge_mod, dialog_mod):
        src = inspect.getsource(mod)
        assert "/v1/park" not in src
        assert "/v1/unpark" not in src
        assert "status_pad:unpark" not in src
        assert "defer_btn" not in src

    await client.aclose()


@pytest.mark.asyncio
async def test_desktop_bridge_inform_reactions_and_read_callbacks(tmp_path: Path) -> None:
    dbus = FakeDbusBackend()
    recorded: list[tuple[str, dict[str, Any], str]] = []
    client = _mock_gateway_client(recorded)
    svc = DesktopBridgeService(
        gateway_url="http://gateway",
        desktop_bridge_token="cb-tok",
        dbus_backend=dbus,
        http_client=client,
        attachments_dir=tmp_path / "attachments",
    )

    # react:<emoji> (short form using tracked.request_id)
    nid1 = await svc.send_notification(
        title="Digest ready",
        body="Click thumbs up to start",
        request_id="IN-01",
        kind="inform",
        actions=[("react:👍", "👍"), ("react:👎", "👎")],
    )
    await svc.handle_action_invoked(nid1, "react:👍")
    assert (
        "/v1/informs/IN-01/react",
        {"emoji": "👍", "channel": "desktop"},
        "Bearer cb-tok",
    ) in recorded
    assert nid1 in dbus.closed_nids

    # react:<inform_id>:<emoji> (explicit form)
    nid2 = await svc.send_notification(
        title="Digest 2",
        body="body",
        request_id="IN-02",
        kind="inform",
        actions=[("react:IN-02:👎", "👎")],
    )
    await svc.handle_action_invoked(nid2, "react:IN-02:👎")
    assert (
        "/v1/informs/IN-02/react",
        {"emoji": "👎", "channel": "desktop"},
        "Bearer cb-tok",
    ) in recorded
    assert nid2 in dbus.closed_nids

    # read: action click (empty suffix falls back to tracked.request_id)
    nid3 = await svc.send_notification(
        title="Update",
        body="Read me",
        request_id="IN-03",
        kind="inform",
        actions=[("read:", "Mark Read")],
    )
    await svc.handle_action_invoked(nid3, "read:")
    assert (
        "/v1/informs/IN-03/read",
        {"read_channel": "desktop"},
        "Bearer cb-tok",
    ) in recorded
    assert nid3 in dbus.closed_nids

    # default notification click marks inform read
    nid4 = await svc.send_notification(
        title="Summary",
        body="Click banner",
        request_id="IN-04",
        kind="inform",
    )
    assert ("default", "Open") in dbus.sent[-1]["actions"]
    await svc.handle_action_invoked(nid4, "default")
    assert (
        "/v1/informs/IN-04/read",
        {"read_channel": "desktop"},
        "Bearer cb-tok",
    ) in recorded
    assert nid4 in dbus.closed_nids

    await client.aclose()


@pytest.mark.asyncio
async def test_desktop_bridge_attachments_download_preview_open_and_prune(tmp_path: Path) -> None:
    dbus = FakeDbusBackend()
    recorded: list[tuple[str, dict[str, Any], str]] = []
    att_reqs: list[tuple[str, str]] = []
    opened_files: list[Path] = []

    png_bytes = b"\x89PNG\r\n\x1a\nfake-png-payload"
    pdf_bytes = b"%PDF-1.7\nfake-pdf"
    huge_bytes = b"X" * 4096

    client = _mock_gateway_client(
        recorded,
        attachments={
            "AT-img1": (
                png_bytes,
                {
                    "content-type": "image/png",
                    "content-disposition": 'inline; filename="../../evil chart (1).png"',
                },
            ),
            "AT-doc2": (
                pdf_bytes,
                {
                    "content-type": "application/pdf",
                    "content-disposition": 'attachment; filename="report.pdf"',
                },
            ),
            "AT-huge": (
                huge_bytes,
                {
                    "content-type": "application/octet-stream",
                    "content-disposition": 'attachment; filename="too-big.bin"',
                },
            ),
        },
        attachment_requests=att_reqs,
    )

    att_dir = tmp_path / "desktop-attachments"
    svc = DesktopBridgeService(
        gateway_url="http://gateway",
        desktop_bridge_token="bridge-cb-secret",
        dbus_backend=dbus,
        http_client=client,
        attachments_dir=att_dir,
        max_attachment_bytes=2048,
        attachment_ttl_seconds=60.0,
    )
    svc._file_opener = opened_files.append

    # 1. Single-image preview sets GNOME image-path + sanitizes filename + enforces size cap
    nid1 = await svc.send_notification(
        title="Chart Ready",
        body="See attached preview",
        request_id="IN-ATT1",
        kind="inform",
        attachment_ids=["AT-img1", "AT-doc2", "AT-huge"],
        preview_attachment_id="AT-img1",
    )
    assert ("AT-img1", "Bearer bridge-cb-secret") in att_reqs
    assert ("AT-doc2", "Bearer bridge-cb-secret") in att_reqs

    img_path = dbus.sent[-1]["image_path"]
    assert img_path is not None
    img_file = Path(img_path)
    assert img_file.parent == att_dir.resolve()
    assert img_file.name == "AT-img1-evil_chart_1_.png"
    assert img_file.read_bytes() == png_bytes

    doc_file = att_dir / "AT-doc2-report.pdf"
    assert doc_file.is_file()
    assert doc_file.read_bytes() == pdf_bytes

    # Oversized attachment was rejected and left no file on disk
    assert not any("AT-huge" in p.name for p in att_dir.iterdir())

    # 2. Clicking open_attachment:AT-doc2 launches opener, marks inform read, spares opened file
    await svc.handle_action_invoked(nid1, "open_attachment:AT-doc2")
    assert opened_files == [doc_file.resolve()]
    assert (
        "/v1/informs/IN-ATT1/read",
        {"read_channel": "desktop"},
        "Bearer bridge-cb-secret",
    ) in recorded
    assert nid1 in dbus.closed_nids
    assert doc_file.is_file()  # spared for xdg-open child viewer until TTL
    assert not img_file.exists()  # unopened attachment pruned immediately on close

    # 3. Clicking default on an inform with preview opens preview attachment and marks read
    nid2 = await svc.send_notification(
        title="Photo",
        body="Click to view",
        request_id="IN-ATT2",
        kind="inform",
        attachment_ids=["AT-img1"],
        preview_attachment_id="AT-img1",
    )
    img_file2 = Path(dbus.sent[-1]["image_path"])
    assert img_file2.is_file()
    await svc.handle_action_invoked(nid2, "default")
    assert opened_files[-1] == img_file2.resolve()
    assert (
        "/v1/informs/IN-ATT2/read",
        {"read_channel": "desktop"},
        "Bearer bridge-cb-secret",
    ) in recorded

    # 4. Closing an unopened notification immediately prunes its cached attachment
    nid3 = await svc.send_notification(
        title="Unopened",
        body="Dismiss me",
        request_id="IN-ATT3",
        kind="inform",
        attachment_ids=["AT-doc2"],
    )
    assert doc_file.is_file()
    await svc.handle_notification_closed(nid3, 1)
    assert not doc_file.exists()

    # 5. Replacing notification with same replaces_id preserves shared attachment path
    nid4 = await svc.send_notification(
        title="Preview v1",
        body="1 item",
        urgency="low",
        kind="inform",
        request_id="IN-preview",
        preview_attachment_id="AT-img1",
        resident=True,
        expire_timeout=0,
    )
    pad_file = Path(dbus.sent[-1]["image_path"])
    assert pad_file.is_file()
    nid4_replaced = await svc.send_notification(
        title="Preview v2",
        body="2 items",
        urgency="low",
        kind="inform",
        request_id="IN-preview",
        preview_attachment_id="AT-img1",
        replaces_id=nid4,
        resident=True,
        expire_timeout=0,
    )
    assert nid4_replaced == nid4
    assert pad_file.is_file()

    # 6. TTL pruner removes stale files while sparing files used by active notifications
    stale_file = att_dir / "AT-old-stale.txt"
    stale_file.write_text("old", encoding="utf-8")
    old_mtime = time.time() - 3600
    os.utime(stale_file, (old_mtime, old_mtime))
    os.utime(pad_file, (old_mtime, old_mtime))

    removed = svc.prune_stale_attachments(max_age_seconds=60.0)
    assert removed == 1
    assert not stale_file.exists()
    assert pad_file.is_file()  # spared because nid4 is still active

    await svc.close_notification(nid4)
    assert not pad_file.exists()

    assert sanitize_desktop_attachment_name("../../a b/c?.png", "image/png") == "c_.png"
    assert sanitize_desktop_attachment_name(None, "image/png") == "attachment.png"

    await client.aclose()


@pytest.mark.asyncio
async def test_desktop_bridge_http_routes(tmp_path: Path) -> None:
    dbus = FakeDbusBackend()
    recorded: list[tuple[str, dict[str, Any], str]] = []
    client = _mock_gateway_client(
        recorded,
        attachments={
            "AT-card": (
                b"\x89PNG\r\n\x1a\ncard",
                {"content-type": "image/png", "content-disposition": 'inline; filename="card.png"'},
            )
        },
    )
    svc = DesktopBridgeService(
        gateway_url="http://gateway",
        gateway_token="tok",
        dbus_backend=dbus,
        http_client=client,
        attachments_dir=tmp_path / "attachments",
    )
    app = create_bridge_app(svc)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bridge"
    ) as api:
        r_health = await api.get("/health")
        assert r_health.status_code == 200
        assert r_health.json()["ok"] is True

        # Reject legacy kind="poll" with 400
        r_poll = await api.post(
            "/v1/notifications",
            json={"title": "Old", "body": "Legacy", "kind": "poll"},
        )
        assert r_poll.status_code == 400

        # Valid notification with attachment preview, replaces_id, resident, expire_timeout
        r_notify = await api.post(
            "/v1/notifications",
            json={
                "title": "Hello",
                "body": "World",
                "urgency": "low",
                "request_id": "IN-99",
                "kind": "inform",
                "actions": [{"id": "react:👍", "label": "👍"}],
                "attachment_ids": ["AT-card"],
                "preview_attachment_id": "AT-card",
                "replaces_id": 77,
                "resident": True,
                "expire_timeout": 0,
            },
        )
        assert r_notify.status_code == 200
        nid = r_notify.json()["notification_id"]
        assert nid == 77
        assert dbus.sent[-1]["urgency"] == "low"
        assert dbus.sent[-1]["resident"] is True
        assert dbus.sent[-1]["expire_timeout"] == 0
        assert dbus.sent[-1]["image_path"].endswith("AT-card-card.png")

        r_close = await api.post("/v1/requests/IN-99/close")
        assert r_close.status_code == 200
        assert r_close.json()["closed"] is True
        assert nid in dbus.closed_nids

    await client.aclose()


@pytest.mark.asyncio
async def test_desktop_bridge_client_send_notification_payload(tmp_path: Path) -> None:
    captured: list[tuple[str, dict[str, Any]]] = []
    sock_path = tmp_path / "bridge.sock"
    sock_path.write_text("", encoding="utf-8")

    client = DesktopBridgeClient(sock_path)

    async def fake_post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
        captured.append((path, payload))
        return {"ok": True, "notification_id": 55}

    client._post = fake_post  # type: ignore[method-assign]

    # 1. Default kind="inform", urgency="normal"
    nid1 = await client.send_notification(title="Hi", body="There")
    assert nid1 == 55
    assert captured[-1] == (
        "/v1/notifications",
        {
            "title": "Hi",
            "body": "There",
            "urgency": "normal",
            "app_icon": "dialog-information",
            "actions": [],
            "kind": "inform",
        },
    )

    # 2. critical=True resolves urgency="critical"
    await client.send_notification(
        title="AP-1",
        body="Approve?",
        critical=True,
        kind="approval",
        request_id="AP-1",
        actions=[("approve:AP-1", "Approve"), ("deny:AP-1", "Deny")],
    )
    p2 = captured[-1][1]
    assert p2["urgency"] == "critical"
    assert p2["kind"] == "approval"
    assert p2["request_id"] == "AP-1"
    assert p2["actions"] == [
        {"id": "approve:AP-1", "label": "Approve"},
        {"id": "deny:AP-1", "label": "Deny"},
    ]
    assert "attachment_ids" not in p2
    assert "replaces_id" not in p2
    assert "resident" not in p2
    assert "expire_timeout" not in p2

    # 3. Explicit urgency="low" + attachments + resident notification fields
    await client.send_notification(
        title="Inform Card",
        body="3 items",
        critical=True,
        urgency="low",
        kind="inform",
        request_id="IN-card",
        attachment_ids=["AT-1", "AT-2"],
        preview_attachment_id="AT-1",
        replaces_id=42,
        resident=True,
        expire_timeout=0,
    )
    p3 = captured[-1][1]
    assert p3["urgency"] == "low"
    assert p3["attachment_ids"] == ["AT-1", "AT-2"]
    assert p3["preview_attachment_id"] == "AT-1"
    assert p3["replaces_id"] == 42
    assert p3["resident"] is True
    assert p3["expire_timeout"] == 0

    # 4. open_attention() posts to /v1/attention/open and get_mobile_presence() queries /v1/presence/mobile
    res_att = await client.open_attention()
    assert res_att == {"ok": True, "notification_id": 55}
    assert captured[-1] == ("/v1/attention/open", {})

    seen_gets: list[str] = []

    async def fake_get(path: str, *, timeout: float = 3.0) -> dict[str, Any]:
        del timeout
        seen_gets.append(path)
        return {"available": True, "lan_reachable": True, "phone_call_active": False}

    client._get = fake_get  # type: ignore[method-assign]
    mob = await client.get_mobile_presence()
    assert seen_gets == ["/v1/presence/mobile"]
    assert mob == {"available": True, "lan_reachable": True, "phone_call_active": False}


def test_system_ops_detached_scripts_use_principal_inform(tmp_path: Path) -> None:
    mgr = SystemOpsManager(enabled=True, upgrade_source=tmp_path)
    restart_script = mgr._build_detached_restart_script("mypai-gateway.service", "AP-1234")
    assert "principal-inform" in restart_script
    assert "principal-notify" not in restart_script
    assert '--tier "$tier"' in restart_script
    assert '--body "$desc"' in restart_script

    upgrade_script = mgr._build_detached_upgrade_script(
        target="mypai", source_dir=tmp_path, approval_id="AP-5678"
    )
    assert "principal-inform" in upgrade_script
    assert "principal-notify" not in upgrade_script
    assert '--tier "$tier"' in upgrade_script

    # Wave 3 M3 retired mypai-signal-rest-api.service completely
    assert "mypai-signal-rest-api.service" not in ALLOWED_RESTART_UNITS
    assert "mypai-dagu-cron.service" in ALLOWED_RESTART_UNITS
    assert "mypai-dagu-cron.service" in UPGRADE_TARGET_PLAN["mypai"][1]
    assert UPGRADE_TARGET_PLAN["signal"][1] == ("mypai-signal-cli.service",)


@pytest.mark.asyncio
async def test_desktop_inspector_units_and_proc_tree(tmp_path: Any) -> None:
    from mypai.desktop.inspector import collect_mypai_procs, collect_mypai_units

    async def fake_runner(*args: str) -> tuple[int, str, str]:
        if args[0] == "list-dependencies":
            return (
                0,
                "mypai.target\n  mypai-io.target\n    mypai-desktop-bridge.service\n"
                "  mypai-core.target\n    mypai-gateway.service\n",
                "",
            )
        if args[0] == "show":
            return (
                0,
                "Id=mypai.target\nDescription=MyPAI Root\nLoadState=loaded\nActiveState=active\nSubState=active\n\n"
                "Id=mypai.timer\nDescription=MyPAI Delay\nLoadState=loaded\nActiveState=active\nSubState=waiting\n"
                "NextElapseUSecRealtime=Tue 2026-12-08 17:00:00 CET\nLastTriggerUSec=Tue 2026-12-08 15:00:00 CET\n"
                "Triggers=mypai.target\n\n"
                "Id=mypai-gateway.service\nDescription=MyPAI Gateway\nLoadState=loaded\nActiveState=active\n"
                "SubState=running\nMainPID=4242\nMemoryCurrent=104857600\nCPUUsageNSec=2500000000\n"
                "Slice=mypai-core.slice\n\n"
                "Id=mypai.slice\nDescription=MyPAI Slice\nLoadState=loaded\nActiveState=active\nSubState=active\n",
                "",
            )
        return 1, "", "unknown"

    units = await collect_mypai_units(runner=fake_runner)
    assert units["ok"] is True
    assert units["summary"]["active_services"] == 1
    assert units["summary"]["timers"] == 1
    assert units["services"][0]["id"] == "mypai-gateway.service"
    assert units["services"][0]["memory_mib"] == 100.0
    assert units["timers"][0]["triggers"] == ["mypai.target"]

    # Synthetic /proc and /sys/fs/cgroup tree
    root = Path(tmp_path)
    cg_root = root / "cgroup"
    proc_root = root / "proc"
    slice_dir = cg_root / "user.slice" / "user-1000.slice" / "user@1000.service" / "mypai.slice"
    gw_cg = slice_dir / "mypai-core.slice" / "mypai-gateway.service"
    gw_cg.mkdir(parents=True)
    (gw_cg / "cgroup.procs").write_text("100\n101\n", encoding="utf-8")

    (proc_root / "self").mkdir(parents=True)
    (proc_root / "self" / "cgroup").write_text(
        "0::/user.slice/user-1000.slice/user@1000.service/mypai.slice/mypai-io.slice/mypai-desktop-bridge.service\n",
        encoding="utf-8",
    )
    for pid, ppid, comm, cmd, rss_kb in (
        (100, 1, "python3", "python3\x00mypai-principal-gateway\x00", 51200),
        (101, 100, "omp", "omp\x00--mode=rpc-ui\x00", 20480),
    ):
        pdir = proc_root / str(pid)
        pdir.mkdir(parents=True)
        (pdir / "stat").write_text(
            f"{pid} ({comm}) S {ppid} 100 100 0 -1 0 0 0 0 0 50 10 0 0 20 0 2 0 100\n",
            encoding="utf-8",
        )
        (pdir / "status").write_text(
            f"Name:\t{comm}\nVmRSS:\t{rss_kb} kB\nThreads:\t2\n", encoding="utf-8"
        )
        (pdir / "cmdline").write_bytes(cmd.encode("utf-8"))
        (pdir / "cgroup").write_text(
            "0::/user.slice/user-1000.slice/user@1000.service/mypai.slice/mypai-core.slice/mypai-gateway.service\n",
            encoding="utf-8",
        )

    procs = collect_mypai_procs(proc_root=proc_root, cgroup_root=cg_root)
    assert procs["ok"] is True
    assert procs["summary"]["total_processes"] == 2
    assert procs["summary"]["total_rss_mib"] == 70.0
    assert len(procs["tree"]) == 1
    assert procs["tree"][0]["pid"] == 100
    assert procs["tree"][0]["children"][0]["pid"] == 101


@pytest.mark.asyncio
async def test_desktop_bridge_startup_retry_and_client_get_presence(tmp_path: Path) -> None:
    """When gateway starts after bridge, bounded startup retry succeeds and client can pull /v1/presence."""
    attempts = {"count": 0}
    pushed_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/presence/desktop":
            attempts["count"] += 1
            if attempts["count"] == 1:
                return httpx.Response(503, json={"error": "gateway starting"})
            pushed_payloads.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    dbus = FakeDbusBackend()
    http_client = httpx.AsyncClient(
        base_url="http://127.0.0.1:22085",
        transport=httpx.MockTransport(handler),
    )
    bridge = DesktopBridgeService(
        gateway_url="http://127.0.0.1:22085",
        desktop_bridge_token="cb-tok",
        dbus_backend=dbus,
        http_client=http_client,
        attachments_dir=tmp_path / "att",
    )
    await bridge.sync_presence(force_push=True)
    assert bridge._last_pushed is None  # first attempt failed with 503
    await bridge._retry_initial_presence_push(delays=(0.01, 0.01))
    assert bridge._last_pushed is not None
    assert len(pushed_payloads) == 1
    assert pushed_payloads[0]["connected"] is True
    assert pushed_payloads[0]["active"] is True
    await http_client.aclose()

    # DesktopBridgeClient.get_presence() queries GET /v1/presence over UDS
    client = DesktopBridgeClient(tmp_path / "missing.sock")
    assert await client.get_presence() is None


def test_inspector_gpu_telemetry_and_s3_hook_status(tmp_path: Path) -> None:
    from mypai.desktop.inspector import (
        collect_gpu_telemetry,
        collect_inference_host,
        collect_s3_hook_status,
    )

    drm_root = tmp_path / "drm"
    # Connector symlink-like directory should be ignored cleanly
    (drm_root / "card1-DP-1" / "device").mkdir(parents=True)

    # dGPU: RX 7900 XTX (gfx1100) with edge + junction temps
    dgpu_dev = drm_root / "card1" / "device"
    dgpu_hwmon = dgpu_dev / "hwmon" / "hwmon3"
    dgpu_hwmon.mkdir(parents=True)
    (dgpu_dev / "vendor").write_text("0x1002\n", encoding="utf-8")
    (dgpu_dev / "device").write_text("0x744c\n", encoding="utf-8")
    (dgpu_dev / "mem_info_vram_used").write_text(str(12 * 1024**3) + "\n", encoding="utf-8")
    (dgpu_dev / "mem_info_vram_total").write_text(str(24 * 1024**3) + "\n", encoding="utf-8")
    (dgpu_dev / "gpu_busy_percent").write_text("42\n", encoding="utf-8")
    (dgpu_hwmon / "temp1_label").write_text("edge\n", encoding="utf-8")
    (dgpu_hwmon / "temp1_input").write_text("51500\n", encoding="utf-8")
    (dgpu_hwmon / "temp2_label").write_text("junction\n", encoding="utf-8")
    (dgpu_hwmon / "temp2_input").write_text("63200\n", encoding="utf-8")

    # iGPU: Raphael with edge temp only
    igpu_dev = drm_root / "card2" / "device"
    igpu_hwmon = igpu_dev / "hwmon" / "hwmon4"
    igpu_hwmon.mkdir(parents=True)
    (igpu_dev / "vendor").write_text("0x1002\n", encoding="utf-8")
    (igpu_dev / "device").write_text("0x164e\n", encoding="utf-8")
    (igpu_dev / "mem_info_vram_used").write_text(str(512 * 1024**2) + "\n", encoding="utf-8")
    (igpu_dev / "mem_info_vram_total").write_text(str(8 * 1024**3) + "\n", encoding="utf-8")
    (igpu_dev / "gpu_busy_percent").write_text("3\n", encoding="utf-8")
    (igpu_hwmon / "temp1_label").write_text("edge\n", encoding="utf-8")
    (igpu_hwmon / "temp1_input").write_text("38000\n", encoding="utf-8")

    gpus = collect_gpu_telemetry(drm_root=drm_root)
    assert len(gpus) == 2
    assert gpus[0]["card"] == "card1"
    assert gpus[0]["role"] == "dgpu"
    assert "7900 XTX" in gpus[0]["name"]
    assert gpus[0]["vram_used_mib"] == 12288.0
    assert gpus[0]["vram_total_mib"] == 24576.0
    assert gpus[0]["gpu_busy_percent"] == 42
    assert gpus[0]["temp_edge_c"] == 51.5
    assert gpus[0]["temp_junction_c"] == 63.2

    assert gpus[1]["card"] == "card2"
    assert gpus[1]["role"] == "igpu"
    assert gpus[1]["vram_used_mib"] == 512.0
    assert gpus[1]["temp_edge_c"] == 38.0
    assert gpus[1]["temp_junction_c"] is None

    # S3 sleep hook status: missing vs fully installed
    script = tmp_path / "local-chat-strata.sh"
    sys_dir = tmp_path / "systemd-system"
    marker_dir = tmp_path / "run-local-inference"
    missing_status = collect_s3_hook_status(
        script_path=script,
        systemd_system_dir=sys_dir,
        marker_dir=marker_dir,
    )
    assert missing_status["installed"] is False
    assert missing_status["executable"] is False
    assert missing_status["freeze_dropin_ok"] is False
    assert missing_status["marker_present"] is False
    assert missing_status["last_reclaim_ts"] is None

    script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    os.chmod(script, 0o755)
    for svc in (
        "systemd-suspend",
        "systemd-hibernate",
        "systemd-hybrid-sleep",
        "systemd-suspend-then-hibernate",
    ):
        d = sys_dir / f"{svc}.service.d"
        d.mkdir(parents=True)
        (d / "override.conf").write_text(
            "[Service]\nEnvironment=SYSTEMD_SLEEP_FREEZE_USER_SESSIONS=false\n",
            encoding="utf-8",
        )
    marker_dir.mkdir(parents=True)
    (marker_dir / "strata-reclaimed").write_text("2026-12-17T22:15:00Z\n", encoding="utf-8")

    ok_status = collect_s3_hook_status(
        script_path=script,
        systemd_system_dir=sys_dir,
        marker_dir=marker_dir,
    )
    assert ok_status["installed"] is True
    assert ok_status["executable"] is True
    assert ok_status["freeze_dropin_ok"] is True
    assert ok_status["freeze_dropin_ok_count"] == 4
    assert ok_status["marker_present"] is True
    assert ok_status["last_reclaim_ts"] == "2026-12-17T22:15:00Z"

    combined = collect_inference_host(
        drm_root=drm_root,
        script_path=script,
        systemd_system_dir=sys_dir,
        marker_dir=marker_dir,
    )
    assert combined["ok"] is True
    assert len(combined["gpus"]) == 2
    assert combined["s3_hook"]["freeze_dropin_ok"] is True


@pytest.mark.asyncio
async def test_desktop_bridge_parameterized_mypai_proc_inference_host_and_attention_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mypai.desktop import inspector as insp_mod

    recorded: list[tuple[str, dict[str, Any], str]] = []
    attention_launches: list[str] = []
    dbus = FakeDbusBackend()
    gw_client = _mock_gateway_client(recorded)
    service = DesktopBridgeService(
        gateway_url="http://gateway",
        desktop_bridge_token="cb-secret",
        dbus_backend=dbus,
        attention_launcher=lambda: attention_launches.append("opened"),
        http_client=gw_client,
        attachments_dir=tmp_path / "att",
    )

    # 1. attention:open launches Quick-Attention GUI (zero /v1/unpark calls)
    await service.handle_action_invoked(1, "attention:open")
    assert attention_launches == ["opened"]
    assert not any(path == "/v1/unpark" for path, _, _ in recorded)

    # 2. Parameterized /v1/mypai, /v1/proc, and /v1/inference-host routes
    async def fake_mypai() -> dict[str, Any]:
        return {"ok": True, "target": "mypai.target", "services": [{"id": "mypai-gateway.service"}]}

    async def fake_inf_units() -> dict[str, Any]:
        return {
            "ok": True,
            "target": "local-inference.target",
            "services": [{"id": "local-router.service"}],
        }

    def fake_mypai_procs() -> dict[str, Any]:
        return {"ok": True, "slice": "mypai.slice", "processes": [{"pid": 100}]}

    def fake_inf_procs() -> dict[str, Any]:
        return {"ok": True, "slice": "local-inference.slice", "processes": [{"pid": 200}]}

    def fake_inf_host() -> dict[str, Any]:
        return {
            "ok": True,
            "gpus": [{"card": "card1", "role": "dgpu"}],
            "s3_hook": {"installed": True},
        }

    monkeypatch.setattr(bridge_mod, "collect_mypai_units", fake_mypai)
    monkeypatch.setattr(bridge_mod, "collect_local_inference_units", fake_inf_units)
    monkeypatch.setattr(bridge_mod, "collect_mypai_procs", fake_mypai_procs)
    monkeypatch.setattr(bridge_mod, "collect_local_inference_procs", fake_inf_procs)
    monkeypatch.setattr(bridge_mod, "collect_inference_host", fake_inf_host)

    app = create_bridge_app(service)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bridge"
    ) as api:
        r_default = await api.get("/v1/mypai")
        assert r_default.status_code == 200
        assert r_default.json()["target"] == "mypai.target"

        r_inf = await api.get("/v1/mypai?target=local-inference")
        assert r_inf.status_code == 200
        assert r_inf.json()["target"] == "local-inference.target"

        r_all = await api.get("/v1/mypai?target=all")
        assert r_all.status_code == 200
        assert r_all.json()["target"] == "mypai.target"
        assert r_all.json()["local_inference"]["target"] == "local-inference.target"

        assert (await api.get("/v1/mypai?target=invalid")).status_code == 400

        r_proc_inf = await api.get("/v1/proc?slice=local-inference")
        assert r_proc_inf.status_code == 200
        assert r_proc_inf.json()["slice"] == "local-inference.slice"

        r_proc_all = await api.get("/v1/proc?slice=all")
        assert r_proc_all.status_code == 200
        assert r_proc_all.json()["slice"] == "mypai.slice"
        assert r_proc_all.json()["local_inference"]["slice"] == "local-inference.slice"

        assert (await api.get("/v1/proc?slice=bad")).status_code == 400

        r_ih = await api.get("/v1/inference-host")
        assert r_ih.status_code == 200
        assert r_ih.json()["gpus"][0]["card"] == "card1"
        assert r_ih.json()["s3_hook"]["installed"] is True

        r_mob = await api.get("/v1/presence/mobile")
        assert r_mob.status_code == 200
        assert r_mob.json()["phone_call_active"] is False
        assert r_mob.json()["call_state"] == "idle"

        r_att = await api.post("/v1/attention/open")
        assert r_att.status_code == 200
        assert r_att.json()["ok"] is True
        assert len(attention_launches) == 2

    # Also verify collect_local_inference_units passes local-inference.target to systemctl
    # and filters out transitive session sockets/targets like dbus.socket / basic.target.
    seen_targets: list[str] = []
    shown_units: list[str] = []

    async def fake_runner(*args: str) -> tuple[int, str, str]:
        if args[0] == "list-dependencies":
            seen_targets.append(args[1])
            return (
                0,
                "local-inference.target\n  local-router.service\n  basic.target\n  dbus.socket\n  pipewire.socket\n",
                "",
            )
        if args[0] == "show":
            shown_units.extend(a for a in args[1:] if not a.startswith("--"))
            return (
                0,
                "Id=local-router.service\nDescription=Local Router\nLoadState=loaded\n"
                "ActiveState=active\nSubState=running\nMainPID=555\nMemoryCurrent=52428800\n",
                "",
            )
        return 1, "", "err"

    inf_u = await insp_mod.collect_local_inference_units(runner=fake_runner)
    assert seen_targets == ["local-inference.target"]
    assert "dbus.socket" not in shown_units
    assert "pipewire.socket" not in shown_units
    assert "basic.target" not in shown_units
    assert inf_u["ok"] is True
    assert inf_u["services"][0]["id"] == "local-router.service"

    await gw_client.aclose()


@pytest.mark.asyncio
async def test_desktop_bridge_capture_and_device_action_rpcs(tmp_path: Path) -> None:
    """Verify bridge POST /v1/capture and POST /v1/devices/{id}/action RPCs + DesktopBridgeClient."""
    from mypai.desktop.gsconnect import GSConnectActionError

    att_bytes = b"\x89PNG\r\n\x1a\nfake-png"

    def gw_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/attachments/AT-share01":
            return httpx.Response(
                200,
                content=att_bytes,
                headers={
                    "Content-Type": "image/png",
                    "Content-Disposition": 'inline; filename="shot.png"',
                },
            )
        return httpx.Response(200, json={"ok": True})

    gw_client = httpx.AsyncClient(transport=httpx.MockTransport(gw_handler), base_url="http://gw")

    capture_state: dict[str, Any] = {
        "rc": 200,
        "body": {
            "ok": True,
            "attachment_id": "AT-cap01",
            "filename": "capture.png",
            "mime_type": "image/png",
            "size_bytes": 1234,
        },
    }

    async def fake_capture() -> tuple[int, dict[str, Any]]:
        return int(capture_state["rc"]), dict(capture_state["body"])

    action_calls: list[dict[str, Any]] = []

    async def fake_device_action(
        device_id: str,
        *,
        action: str,
        url: str | None = None,
        text: str | None = None,
        file_path: str | None = None,
        allowed_share_roots: Any = None,
    ) -> dict[str, Any]:
        action_calls.append(
            {
                "device_id": device_id,
                "action": action,
                "url": url,
                "text": text,
                "file_path": file_path,
                "allowed_share_roots": allowed_share_roots,
            }
        )
        if action == "bad_verb":
            raise GSConnectActionError("Action not allowed", status_code=400)
        if file_path and "forbidden" in file_path:
            raise GSConnectActionError("Outside allowed roots", status_code=403)
        return {
            "ok": True,
            "device_id": device_id,
            "action": action,
            "detail": f"Ran {action}",
        }

    service = DesktopBridgeService(
        gateway_url="http://gw",
        gateway_token="tok",
        dbus_backend=FakeDbusBackend(),
        capture_runner=fake_capture,
        device_action_runner=fake_device_action,
        http_client=gw_client,
        attachments_dir=tmp_path / "bridge-att",
    )
    app = create_bridge_app(service)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bridge"
    ) as api:
        # 1. Interactive capture success
        r_cap = await api.post("/v1/capture", json={})
        assert r_cap.status_code == 200
        assert r_cap.json()["attachment_id"] == "AT-cap01"

        # 2. Interactive capture cancelled by user -> 409
        capture_state["rc"] = 409
        capture_state["body"] = {"ok": False, "cancelled": True, "error": "Cancelled"}
        r_cancel = await api.post("/v1/capture", json={})
        assert r_cancel.status_code == 409
        assert r_cancel.json()["cancelled"] is True

        # 3. Allowlisted device action ping
        r_ping = await api.post("/v1/devices/phone_01/action", json={"action": "ping"})
        assert r_ping.status_code == 200
        assert r_ping.json()["ok"] is True
        assert action_calls[-1]["action"] == "ping"

        # 4. share_file with attachment_id downloads attachment into bridge cache and adds root
        r_att_share = await api.post(
            "/v1/devices/phone_01/action",
            json={"action": "share_file", "attachment_id": "AT-share01"},
        )
        assert r_att_share.status_code == 200
        shared_path = Path(action_calls[-1]["file_path"])
        assert shared_path.is_file()
        assert shared_path.read_bytes() == att_bytes
        assert (tmp_path / "bridge-att").resolve() in action_calls[-1]["allowed_share_roots"]

        # 5. Rejected action & forbidden path propagate HTTP 400 and 403
        assert (
            await api.post("/v1/devices/phone_01/action", json={"action": "bad_verb"})
        ).status_code == 400
        assert (
            await api.post(
                "/v1/devices/phone_01/action",
                json={"action": "share_file", "file_path": "/etc/forbidden"},
            )
        ).status_code == 403

    # 6. DesktopBridgeClient rejects path-traversal device_id before touching socket
    client = DesktopBridgeClient(tmp_path / "missing.sock")
    rc_bad, err_bad = await client.device_action("../evil", action="ping")
    assert rc_bad == 400
    assert err_bad["ok"] is False
    rc_miss, _ = await client.capture_screen()
    assert rc_miss == 503

    await gw_client.aclose()


@pytest.mark.asyncio
async def test_desktop_bridge_phase18_security_no_socket_dictation_and_local_wiring(
    tmp_path: Path,
) -> None:
    """Phase 18 §2 invariant: zero dictation/paste routes on desktop-bridge.sock; local tray/shortcut wiring works."""
    recorded: list[tuple[str, dict[str, Any], str]] = []
    opened_urls: list[str] = []
    gw_client = _mock_gateway_client(recorded)
    dbus = FakeDbusBackend()

    shutdown_called = False
    toggle_calls = 0

    class _StubDictation:
        async def toggle(self) -> Any:
            nonlocal toggle_calls
            toggle_calls += 1
            return SimpleNamespace(ok=True)

        async def shutdown(self) -> None:
            nonlocal shutdown_called
            shutdown_called = True

    svc = DesktopBridgeService(
        gateway_url="http://gateway",
        desktop_bridge_token="host-cb-tok",
        dbus_backend=dbus,
        dictation=cast(Any, _StubDictation()),
        http_client=gw_client,
        attachments_dir=tmp_path / "att",
    )
    svc._url_opener = opened_urls.append

    app = create_bridge_app(svc)
    route_paths = [str(getattr(r, "path", "")) for r in app.routes]
    for forbidden in (
        "dictat",
        "paste",
        "clipboard",
        "remote-desktop",
        "keystroke",
        "voice",
        "mic",
        "record",
    ):
        assert not any(forbidden in p.lower() for p in route_paths), (
            f"Forbidden route matching {forbidden!r} exposed on desktop-bridge.sock: {route_paths}"
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bridge"
    ) as api:
        assert (await api.post("/v1/dictation")).status_code == 404
        assert (await api.post("/v1/dictation/toggle")).status_code == 404
        assert (await api.post("/v1/paste")).status_code == 404
        assert (await api.post("/v1/voice-notes")).status_code == 404
        assert (await api.post("/v1/voice/record")).status_code == 404

    # Hash-only next_path normalizes cleanly to /ui#/board for /v1/ui/tickets
    res_ui = await svc.open_control_plane_ui("#/board")
    assert res_ui["ok"] is True
    assert ("/v1/ui/tickets", {"next": "/ui#/board"}, "Bearer host-cb-tok") in recorded

    # Routing mode switch uses host-only callback.token and updates indicator state
    await svc.set_routing_mode("mobile")
    assert ("/v1/presence/routing", {"mode": "mobile"}, "Bearer host-cb-tok") in recorded
    assert svc.indicator_state.routing_mode == "mobile"

    # Local shortcut activation toggles dictation directly (never via HTTP socket)
    await svc.handle_shortcut_activated("mypai-dictation")
    assert toggle_calls == 1

    # Bridge stop guarantees dictation shutdown (media restore + temp WAV cleanup)
    await svc.stop()
    assert shutdown_called is True
    await gw_client.aclose()


@pytest.mark.asyncio
async def test_desktop_bridge_phase21_enriched_presence_and_route_surface(
    tmp_path: Path,
) -> None:
    """Phase 21 presence includes desktop_music & mic_recording while preserving zero-mic HTTP routes."""
    recorded: list[tuple[str, dict[str, Any], str]] = []
    gw_client = _mock_gateway_client(recorded)
    dbus = FakeDbusBackend()

    svc = DesktopBridgeService(
        gateway_url="http://gateway",
        desktop_bridge_token="role-bridge-tok",
        dbus_backend=dbus,
        http_client=gw_client,
        attachments_dir=tmp_path / "att",
        presence_refresh_interval_seconds=0.0,
    )
    app = create_bridge_app(svc)
    route_paths = {str(getattr(r, "path", "")) for r in app.routes}
    assert "/v1/privileged/run" in route_paths
    assert "/v1/media/control" in route_paths
    assert "/v1/media/status" in route_paths
    assert "/v1/media/sound" in route_paths
    assert "/v1/led-state" in route_paths

    await svc.sync_presence(force_push=True)
    assert recorded[-1][0] == "/v1/presence/desktop"
    assert recorded[-1][2] == "Bearer role-bridge-tok"
    assert recorded[-1][1]["desktop_music"] == {
        "status": "stopped",
        "player": "",
        "title": "",
        "artist": "",
    }
    assert recorded[-1][1]["mic_recording"] == {"active": False, "mode": "idle"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bridge"
    ) as api:
        r_pres = await api.get("/v1/presence")
        assert r_pres.status_code == 200
        body = r_pres.json()
        assert body["desktop_music"]["status"] == "stopped"
        assert body["mic_recording"] == {"active": False, "mode": "idle"}

    await gw_client.aclose()


@pytest.mark.asyncio
async def test_desktop_bridge_dbus_indicator_export_non_pii_and_zero_attention_refs(
    tmp_path: Path,
) -> None:
    """org.mypai.DesktopBridge exports strictly non-PII LED/badge properties & signals."""
    from mypai.desktop.bridge import (
        ALLOWED_DBUS_INDICATOR_KEYS,
        BRIDGE_DBUS_NAME,
        BRIDGE_DBUS_PATH,
    )

    # Zero retired mypai-attention / attention_gui module remnants in bridge.py
    bridge_src = inspect.getsource(bridge_mod)
    assert "mypai-attention" not in bridge_src
    assert "mypai.desktop.attention_gui" not in bridge_src

    class _FakeExportBus:
        def __init__(self) -> None:
            self.exported: dict[str, Any] = {}
            self.requested_names: list[str] = []
            self.released_names: list[str] = []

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

    def _gw_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/attention":
            return httpx.Response(
                200,
                json={
                    "count": 3,
                    "urgent_count": 1,
                    "items": [
                        {"id": "AP-1", "kind": "approval", "title": "SECRET_APPROVAL_TITLE"},
                        {"id": "WK-2", "kind": "board_plan", "title": "SECRET_BOARD_TITLE"},
                        {"id": "AK-3", "kind": "ask", "title": "SECRET_ASK_TITLE"},
                        {"id": "IN-4", "kind": "inform", "title": "SECRET_INFORM_TITLE"},
                    ],
                },
            )
        if request.url.path == "/v1/presence":
            return httpx.Response(
                200,
                json={"routing_mode": "desktop", "preferred_channel": "desktop"},
            )
        return httpx.Response(200, json={"ok": True})

    gw_client = httpx.AsyncClient(transport=httpx.MockTransport(_gw_handler), base_url="http://gw")
    export_bus = _FakeExportBus()
    dbus = FakeDbusBackend()
    dbus._bus = export_bus

    dropdown_calls: list[tuple[str, str]] = []

    async def _fake_dd(method: str, target: str) -> dict[str, Any]:
        dropdown_calls.append((method, target))
        return {"ok": True}

    svc = DesktopBridgeService(
        gateway_url="http://gw",
        desktop_bridge_token="tok-bridge-secret",
        dbus_backend=dbus,
        dropdown_caller=_fake_dd,
        http_client=gw_client,
        attachments_dir=tmp_path / "att",
        enable_shortcuts=False,
        presence_refresh_interval_seconds=0.0,
    )
    await svc.start()

    assert BRIDGE_DBUS_PATH in export_bus.exported
    assert BRIDGE_DBUS_NAME in export_bus.requested_names
    iface = export_bus.exported[BRIDGE_DBUS_PATH]

    await svc.refresh_indicator_from_gateway()
    # Properties reflect exact non-PII counts & Rose urgent priority
    assert iface.ApCount == 2
    assert iface.AkCount == 1
    assert iface.InCount == 1
    assert iface.UrgentCount == 1
    assert iface.LedColor == "rose"
    assert iface.RoutingMode == "desktop"
    assert iface.MicMode == "idle"

    # Indigo overrides Rose when mic recording is active
    svc.set_mic_recording_mode("live_voice")
    assert iface.LedColor == "indigo"
    assert iface.MicMode == "live_voice"

    # Emerald when working and no pending/urgent/mic
    svc.set_mic_recording_mode("idle")
    svc.update_indicator_state(
        attention_count=0, urgent_count=0, ap_count=0, ak_count=0, in_count=0
    )
    svc.set_working_state(True)
    assert iface.LedColor == "emerald"
    assert iface.Working is True

    # GetIndicatorState returns strictly allowlisted non-PII variants & marshals cleanly over D-Bus
    from dbus_fast._private.marshaller import Marshaller
    from dbus_fast.service import ServiceInterface

    methods = {m.name: m for m in ServiceInterface._get_methods(iface)}
    state_variants = methods["GetIndicatorState"].fn(iface)
    assert len(Marshaller("a{sv}", [state_variants]).marshall()) > 0
    assert set(state_variants.keys()).issubset(ALLOWED_DBUS_INDICATOR_KEYS)
    serialized = json.dumps({k: v.value for k, v in state_variants.items()})
    for secret in (
        "SECRET_APPROVAL_TITLE",
        "SECRET_BOARD_TITLE",
        "SECRET_ASK_TITLE",
        "SECRET_INFORM_TITLE",
        "tok-bridge-secret",
    ):
        assert secret not in serialized

    # D-Bus action dispatch calls dropdown controller cleanly
    assert methods["ToggleDropdown"].fn(iface) is True
    assert methods["ShowDropdown"].fn(iface, "inbox") is True
    await asyncio.sleep(0.02)
    assert ("Toggle", "") in dropdown_calls
    assert ("Show", "inbox") in dropdown_calls

    await svc.stop()
    assert BRIDGE_DBUS_PATH not in export_bus.exported
    assert BRIDGE_DBUS_NAME in export_bus.released_names
    await gw_client.aclose()
