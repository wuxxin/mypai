"""Offline unit tests for preloaded GNOME 51 Quake Dropdown daemon (mypai-dropdown)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from dbus_fast import MessageFlag, MessageType

from mypai.desktop import dropdown as dd_mod
from mypai.desktop.dropdown import (
    DEFAULT_DROPDOWN_HEIGHT_RATIO,
    DEFAULT_DROPDOWN_NEXT,
    DROPDOWN_APP_ID,
    DROPDOWN_DBUS_INTERFACE,
    DROPDOWN_DBUS_NAME,
    DROPDOWN_DBUS_PATH,
    DROPDOWN_GTK_CSS,
    DropdownAuthError,
    DropdownController,
    DropdownError,
    DropdownSandboxForbiddenError,
    build_dropdown_next_path,
    build_focus_dispatch_js,
    clamp_height_ratio,
    compute_dropdown_geometry,
    decide_navigation_action,
    ensure_host_dropdown_environment,
    is_allowed_loopback_url,
    resolve_dropdown_token,
    run_dropdown_daemon,
    send_dbus_command,
    should_grant_permission,
)
from mypai.desktop.dropdown import main as dropdown_main

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def test_dropdown_import_does_not_require_gtk_or_webkit() -> None:
    """Importing mypai.desktop.dropdown headlessly must never eagerly import GTK4/WebKit6."""
    assert "gi.repository.Gtk" not in sys.modules
    assert "gi.repository.WebKit" not in sys.modules
    assert DROPDOWN_APP_ID == "org.mypai.Dropdown"
    assert "border-radius: 0px" in DROPDOWN_GTK_CSS
    assert "border-bottom: 1px solid" in DROPDOWN_GTK_CSS


def test_dropdown_sandbox_guard_and_role_token_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SANDBOX", raising=False)
    monkeypatch.delenv("SANDBOX_NAME", raising=False)
    ensure_host_dropdown_environment()

    monkeypatch.setenv("SANDBOX_NAME", "antigravity-gui")
    with pytest.raises(DropdownSandboxForbiddenError):
        ensure_host_dropdown_environment()
    assert dropdown_main(["--toggle"]) == 3
    monkeypatch.delenv("SANDBOX_NAME", raising=False)

    # Role-bound desktop-bridge token precedence (never reads PRINCIPAL_GATEWAY_TOKEN)
    assert (
        resolve_dropdown_token(
            "explicit-tok",
            env={"MYPAI_TOKEN_DESKTOP_BRIDGE": "env-bridge"},
        )
        == "explicit-tok"
    )
    assert (
        resolve_dropdown_token(
            env={
                "MYPAI_TOKEN_DESKTOP_BRIDGE": "bridge-tok",
                "MYPAI_GATEWAY_TOKEN": "gw-tok",
                "PRINCIPAL_GATEWAY_TOKEN": "legacy-tok",
            }
        )
        == "bridge-tok"
    )
    assert (
        resolve_dropdown_token(
            env={"MYPAI_GATEWAY_TOKEN": "gw-tok", "PRINCIPAL_GATEWAY_TOKEN": "legacy-tok"}
        )
        == "gw-tok"
    )
    assert resolve_dropdown_token(env={"PRINCIPAL_GATEWAY_TOKEN": "legacy-tok"}) == ""


def test_dropdown_geometry_clamping_and_routes() -> None:
    assert clamp_height_ratio(0.10) == 0.40
    assert clamp_height_ratio(1.50) == 1.0
    assert clamp_height_ratio(0.75) == 0.75
    assert clamp_height_ratio(1.0) == 1.0

    geom = compute_dropdown_geometry(1920, 0, 2560, 1440, panel_height=32, height_ratio=0.75)
    assert geom.x == 1920
    assert geom.y == 32
    assert geom.width == 2560
    assert geom.height == int(round((1440 - 32) * 0.75))
    assert geom.corner_radius_px == 0
    assert geom.bottom_hairline_px == 1

    assert build_dropdown_next_path("") == DEFAULT_DROPDOWN_NEXT
    assert build_dropdown_next_path("chat") == "/ui#/chat?surface=dropdown"
    assert build_dropdown_next_path("inbox") == "/ui#/chat?surface=dropdown&focus=inbox"
    assert build_dropdown_next_path("wish") == "/ui#/chat?surface=dropdown&modal=wish"
    assert build_dropdown_next_path("voice_live") == "/ui#/chat?surface=dropdown&audio=live"
    assert build_dropdown_next_path("unknown-target") == "/ui#/chat?surface=dropdown"

    js = build_focus_dispatch_js("inbox")
    assert "mypai:dropdown-focus" in js
    assert "focus=inbox" in js
    assert "Bearer" not in js


def test_strict_loopback_navigation_and_microphone_permission_policy() -> None:
    gw = "http://127.0.0.1:22085"

    # Loopback gateway origin allowed
    assert is_allowed_loopback_url(
        "http://127.0.0.1:22085/ui#/chat?surface=dropdown", gateway_url=gw
    )
    assert is_allowed_loopback_url("http://127.0.0.1:22085/ui/auth?ticket=abc", gateway_url=gw)
    assert decide_navigation_action("http://127.0.0.1:22085/ui#/board", gateway_url=gw) == "allow"

    # Non-gateway loopback ports, localhost mismatch, userinfo spoofing, external URLs
    assert not is_allowed_loopback_url("http://127.0.0.1:21080/v1/models", gateway_url=gw)
    assert not is_allowed_loopback_url("https://127.0.0.1:22085/ui", gateway_url=gw)
    assert not is_allowed_loopback_url("http://127.0.0.1:22085@evil.example/ui", gateway_url=gw)
    assert decide_navigation_action("https://example.com/docs", gateway_url=gw) == "open_external"
    assert decide_navigation_action("http://127.0.0.1:31337/", gateway_url=gw) == "open_external"
    assert decide_navigation_action("file:///etc/passwd", gateway_url=gw) == "block"
    assert decide_navigation_action("javascript:alert(1)", gateway_url=gw) == "block"
    assert decide_navigation_action("data:text/html,<h1>x</h1>", gateway_url=gw) == "block"

    # Microphone permission auto-grant strictly for audio-only loopback gateway origin
    assert should_grant_permission(
        "http://127.0.0.1:22085/ui#/chat?surface=dropdown",
        "user_media",
        is_audio=True,
        is_video=False,
        gateway_url=gw,
    )
    assert should_grant_permission(
        "http://127.0.0.1:22085/ui",
        "microphone",
        gateway_url=gw,
    )
    # Reject camera/video, non-audio, other permission kinds, and non-gateway origins
    assert not should_grant_permission(
        "http://127.0.0.1:22085/ui",
        "user_media",
        is_audio=True,
        is_video=True,
        gateway_url=gw,
    )
    assert not should_grant_permission(
        "http://127.0.0.1:22085/ui",
        "user_media",
        is_audio=False,
        is_video=False,
        gateway_url=gw,
    )
    assert not should_grant_permission(
        "http://127.0.0.1:22085/ui",
        "geolocation",
        is_audio=True,
        gateway_url=gw,
    )
    assert not should_grant_permission(
        "https://evil.example/",
        "user_media",
        is_audio=True,
        is_video=False,
        gateway_url=gw,
    )


def test_dropdown_controller_ticket_auth_401_remint_and_dbus_methods() -> None:
    ticket_calls: list[tuple[str, dict[str, Any], str]] = []
    navigated: list[str] = []
    external_opened: list[str] = []
    shown_targets: list[str] = []
    hide_count = 0
    vis_events: list[bool] = []
    clock_now = [100.0]

    def _handler(req: httpx.Request) -> httpx.Response:
        body = req.read().decode("utf-8")
        ticket_calls.append(
            (
                req.url.path,
                httpx.Response(200, content=body).json(),
                req.headers.get("authorization", ""),
            )
        )
        idx = len(ticket_calls)
        return httpx.Response(
            200,
            json={"url": f"http://127.0.0.1:22085/ui/auth?ticket=t-{idx}"},
        )

    client = httpx.Client(
        transport=httpx.MockTransport(_handler),
        base_url="http://127.0.0.1:22085",
    )
    ctrl = DropdownController(
        gateway_url="http://127.0.0.1:22085",
        token="tok-desktop-bridge-secret",
        http_client=client,
        external_opener=external_opened.append,
        clock=lambda: clock_now[0],
        remint_cooldown_seconds=3.0,
        max_consecutive_remints=2,
        on_show=shown_targets.append,
        on_hide=lambda: _inc_hide(),
        on_navigate=navigated.append,
        on_visibility_changed=vis_events.append,
    )

    def _inc_hide() -> None:
        nonlocal hide_count
        hide_count += 1

    # 1. Mint initial ticket using Bearer token:desktop-bridge
    url1 = ctrl.mint_launch_url("chat")
    assert url1 == "http://127.0.0.1:22085/ui/auth?ticket=t-1"
    assert ticket_calls[0] == (
        "/v1/ui/tickets",
        {"next": "/ui#/chat?surface=dropdown"},
        "Bearer tok-desktop-bridge-secret",
    )

    # 2. External link delegates to xdg-open; file:// is blocked
    assert ctrl.handle_navigation("https://archlinux.org/") == "open_external"
    assert external_opened == ["https://archlinux.org/"]
    assert ctrl.handle_navigation("file:///etc/hosts") == "block"
    assert external_opened == ["https://archlinux.org/"]

    # 3. 401 triggers silent ticket re-mint with cooldown & max retry guard
    remint1 = ctrl.handle_http_status("http://127.0.0.1:22085/ui/chat/turns", 401)
    assert remint1 == "http://127.0.0.1:22085/ui/auth?ticket=t-2"
    assert navigated[-1] == remint1

    # Immediate second 401 within 3s cooldown is suppressed
    clock_now[0] += 1.0
    assert ctrl.handle_http_status("http://127.0.0.1:22085/ui/chat/turns", 401) is None

    # After cooldown, second re-mint succeeds (e.g. via /ui/login redirect)
    clock_now[0] += 5.0
    remint2 = ctrl.handle_login_redirect("http://127.0.0.1:22085/ui/login")
    assert remint2 == "http://127.0.0.1:22085/ui/auth?ticket=t-3"

    # Third consecutive 401 hits max_consecutive_remints=2 guard
    clock_now[0] += 10.0
    assert ctrl.handle_http_status("http://127.0.0.1:22085/ui/chat/turns", 401) is None

    # 200 OK resets consecutive backoff
    assert ctrl.handle_http_status("http://127.0.0.1:22085/ui/chat/turns", 200) is None
    assert ctrl.authenticated is True
    clock_now[0] += 5.0
    assert ctrl.handle_http_status("http://127.0.0.1:22085/ui/chat/turns", 401) == (
        "http://127.0.0.1:22085/ui/auth?ticket=t-4"
    )

    # 4. D-Bus method dispatch & properties
    assert ctrl.get_dbus_property("Visible") is False
    assert ctrl.get_dbus_property("HeightRatio") == DEFAULT_DROPDOWN_HEIGHT_RATIO
    assert ctrl.dispatch_dbus_method("Toggle") is True
    assert ctrl.visible is True
    assert shown_targets[-1] == "chat"

    assert ctrl.dispatch_dbus_method("Show", ("inbox",)) is True
    assert ctrl.get_dbus_property("FocusTarget") == "inbox"
    assert ctrl.dispatch_dbus_method("ShowWishModal") is True
    assert ctrl.get_dbus_property("FocusTarget") == "wish"
    assert ctrl.dispatch_dbus_method("ShowVoiceLive") is True
    assert ctrl.get_dbus_property("FocusTarget") == "voice_live"

    assert ctrl.dispatch_dbus_method("Hide") is False
    assert ctrl.visible is False
    assert hide_count == 1
    assert vis_events == [True, False]

    with pytest.raises(DropdownError):
        ctrl.dispatch_dbus_method("UnknownMethod")
    with pytest.raises(DropdownError):
        ctrl.get_dbus_property("UnknownProp")

    client.close()


def test_dropdown_rejects_non_loopback_ticket_url_and_missing_token() -> None:
    ctrl_empty = DropdownController(gateway_url="http://127.0.0.1:22085", token="")
    with pytest.raises(DropdownAuthError, match="Missing"):
        ctrl_empty.mint_launch_url()
    ctrl_empty.close()

    evil_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"url": "https://evil.example/steal"})
        ),
        base_url="http://127.0.0.1:22085",
    )
    ctrl_evil = DropdownController(
        gateway_url="http://127.0.0.1:22085",
        token="tok-bridge",
        http_client=evil_client,
    )
    with pytest.raises(DropdownAuthError, match="non-loopback"):
        ctrl_evil.mint_launch_url()
    evil_client.close()


def test_dropdown_new_window_mints_ticket_and_hides_console() -> None:
    ticket_calls: list[tuple[str, dict[str, Any]]] = []
    external_opened: list[str] = []
    hide_count = 0

    def _handler(req: httpx.Request) -> httpx.Response:
        body = httpx.Response(200, content=req.read()).json()
        ticket_calls.append((req.url.path, body))
        idx = len(ticket_calls)
        return httpx.Response(
            200,
            json={"url": f"http://127.0.0.1:22085/ui/auth?ticket=nw-{idx}"},
        )

    client = httpx.Client(
        transport=httpx.MockTransport(_handler),
        base_url="http://127.0.0.1:22085",
    )

    def _on_hide() -> None:
        nonlocal hide_count
        hide_count += 1

    ctrl = DropdownController(
        gateway_url="http://127.0.0.1:22085",
        token="tok-desktop-bridge-secret",
        http_client=client,
        external_opener=external_opened.append,
        on_hide=_on_hide,
    )

    # Same-origin cookie-gated route (/dagu/, /pulse/, /ui#/chat) mints ticket and hides Console
    ctrl.show("chat")
    assert ctrl.handle_new_window("http://127.0.0.1:22085/dagu/") is True
    assert ctrl.visible is False
    assert hide_count == 1
    assert ticket_calls[-1] == ("/v1/ui/tickets", {"next": "/dagu/"})
    assert external_opened[-1] == "http://127.0.0.1:22085/ui/auth?ticket=nw-1"

    ctrl.show("chat")
    assert ctrl.handle_new_window("http://127.0.0.1:22085/ui#/board") is True
    assert ctrl.visible is False
    assert hide_count == 2
    assert ticket_calls[-1] == ("/v1/ui/tickets", {"next": "/ui#/board"})
    assert external_opened[-1] == "http://127.0.0.1:22085/ui/auth?ticket=nw-2"

    # Cross-origin http(s) URL (e.g. Syncthing :8384 or Local Router :21080) opens & hides Console
    ctrl.show("chat")
    assert ctrl.handle_new_window("http://127.0.0.1:8384/") is True
    assert ctrl.visible is False
    assert hide_count == 3
    assert external_opened[-1] == "http://127.0.0.1:8384/"

    # Direct external navigation while visible also hides Console
    ctrl.show("chat")
    assert ctrl.handle_navigation("http://127.0.0.1:21080/ui") == "open_external"
    assert ctrl.visible is False
    assert hide_count == 4
    assert external_opened[-1] == "http://127.0.0.1:21080/ui"

    # Unsafe schemes are blocked without hiding Console
    ctrl.show("chat")
    assert ctrl.handle_new_window("javascript:alert(1)") is False
    assert ctrl.handle_new_window("file:///etc/passwd") is False
    assert ctrl.visible is True
    assert hide_count == 4

    client.close()


@pytest.mark.asyncio
async def test_send_dbus_command_wire_format() -> None:
    sent_msgs: list[Any] = []

    class _FakeBus:
        async def call(self, msg: Any) -> Any:
            sent_msgs.append(msg)
            return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[True])

    ok1, val1 = await send_dbus_command("Toggle", bus=_FakeBus())
    assert ok1 is True and val1 is True
    assert sent_msgs[-1].destination == DROPDOWN_DBUS_NAME
    assert sent_msgs[-1].path == DROPDOWN_DBUS_PATH
    assert sent_msgs[-1].interface == DROPDOWN_DBUS_INTERFACE
    assert sent_msgs[-1].member == "Toggle"
    assert sent_msgs[-1].flags == MessageFlag.NO_AUTOSTART

    ok2, val2 = await send_dbus_command("Show", focus_target="inbox", bus=_FakeBus())
    assert ok2 is True and val2 is True
    assert sent_msgs[-1].member == "Show"
    assert sent_msgs[-1].body == ["inbox"]


def test_run_dropdown_daemon_ephemeral_webkit_and_gtk_hooks_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify GTK4 + WebKitGTK 6.0 daemon uses ephemeral NetworkSession, borderless CSS, and D-Bus."""
    monkeypatch.delenv("SANDBOX", raising=False)
    monkeypatch.delenv("SANDBOX_NAME", raising=False)

    ephemeral_created: list[bool] = []
    loaded_uris: list[str] = []
    evaluated_js: list[str] = []
    owned_names: list[str] = []
    windows: list[Any] = []
    webviews: list[Any] = []

    class _FakeSettings:
        def __init__(self) -> None:
            self.media_stream = False
            self.webaudio = False

        def set_enable_media_stream(self, val: bool) -> None:
            self.media_stream = bool(val)

        def set_enable_webaudio(self, val: bool) -> None:
            self.webaudio = bool(val)

        def set_enable_developer_extras(self, _val: bool) -> None:
            return None

        def set_enable_write_console_messages_to_stdout(self, _val: bool) -> None:
            return None

    class _FakeWebView:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.settings = _FakeSettings()
            self.handlers: dict[str, Any] = {}
            self.uri = "http://127.0.0.1:22085/ui#/chat?surface=dropdown"
            webviews.append(self)

        def get_settings(self) -> _FakeSettings:
            return self.settings

        def connect(self, sig: str, cb: Any) -> None:
            self.handlers[sig] = cb

        def load_uri(self, uri: str) -> None:
            self.uri = uri
            loaded_uris.append(uri)

        def get_uri(self) -> str:
            return self.uri

        def evaluate_javascript(self, script: str, *_args: Any) -> None:
            evaluated_js.append(script)

    class _FakeWindow:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.decorated = True
            self.visible = True
            self.css_classes: list[str] = []
            self.default_size: tuple[int, int] = (0, 0)
            self.handlers: dict[str, Any] = {}
            windows.append(self)

        def set_title(self, _t: str) -> None:
            return None

        def set_decorated(self, val: bool) -> None:
            self.decorated = bool(val)

        def add_css_class(self, cls: str) -> None:
            self.css_classes.append(cls)

        def set_child(self, _child: Any) -> None:
            return None

        def set_default_size(self, w: int, h: int) -> None:
            self.default_size = (w, h)

        def set_visible(self, val: bool) -> None:
            self.visible = bool(val)

        def present(self) -> None:
            return None

        def connect(self, sig: str, cb: Any) -> None:
            self.handlers[sig] = cb

    class _FakeApp:
        def __init__(self, **kwargs: Any) -> None:
            self.application_id = kwargs.get("application_id")
            self.held = False

        def hold(self) -> None:
            self.held = True

        def do_activate(self) -> None:
            return None

        def do_shutdown(self) -> None:
            return None

        def run(self, _argv: list[str]) -> int:
            self.do_activate()
            return 0

    class _FakeUserMediaReq:
        def __init__(self, audio: bool, video: bool) -> None:
            self._audio = audio
            self._video = video
            self.allowed: bool | None = None

        def is_for_audio_device(self) -> bool:
            return self._audio

        def is_for_video_device(self) -> bool:
            return self._video

        def allow(self) -> None:
            self.allowed = True

        def deny(self) -> None:
            self.allowed = False

    fake_webkit = SimpleNamespace(
        NetworkSession=SimpleNamespace(
            new_ephemeral=lambda: (ephemeral_created.append(True), SimpleNamespace(ephemeral=True))[
                1
            ]
        ),
        UserContentManager=lambda: SimpleNamespace(
            register_script_message_handler=lambda _n: True,
            connect=lambda _s, _cb: None,
        ),
        WebView=_FakeWebView,
        UserMediaPermissionRequest=_FakeUserMediaReq,
        PolicyDecisionType=SimpleNamespace(
            NAVIGATION_ACTION=0,
            NEW_WINDOW_ACTION=1,
            RESPONSE=2,
        ),
    )
    fake_gtk = SimpleNamespace(
        Application=_FakeApp,
        ApplicationWindow=_FakeWindow,
        CssProvider=lambda: SimpleNamespace(load_from_string=lambda _s: None),
        StyleContext=SimpleNamespace(add_provider_for_display=lambda *_a: None),
        STYLE_PROVIDER_PRIORITY_APPLICATION=600,
    )
    fake_mon = SimpleNamespace(
        get_geometry=lambda: SimpleNamespace(x=0, y=0, width=1920, height=1080)
    )
    fake_gdk = SimpleNamespace(
        Display=SimpleNamespace(
            get_default=lambda: SimpleNamespace(
                get_monitors=lambda: SimpleNamespace(
                    get_n_items=lambda: 1,
                    get_item=lambda _i: fake_mon,
                )
            )
        )
    )
    fake_gio = SimpleNamespace(
        ApplicationFlags=SimpleNamespace(FLAGS_NONE=0),
        BusType=SimpleNamespace(SESSION=2),
        BusNameOwnerFlags=SimpleNamespace(REPLACE=1),
        DBusNodeInfo=SimpleNamespace(
            new_for_xml=lambda _xml: SimpleNamespace(interfaces=[SimpleNamespace()])
        ),
        bus_own_name=lambda _bt, name, *_a: (owned_names.append(name), 1)[1],
        bus_unown_name=lambda _id: None,
    )
    fake_glib = SimpleNamespace(Variant=lambda sig, val: (sig, val))
    fake_gi = SimpleNamespace(require_version=lambda *_a: None)

    fake_mods = {
        "gi": fake_gi,
        "gi.repository.Gtk": fake_gtk,
        "gi.repository.Gdk": fake_gdk,
        "gi.repository.Gio": fake_gio,
        "gi.repository.GLib": fake_glib,
        "gi.repository.WebKit": fake_webkit,
    }
    orig_import = dd_mod.importlib.import_module
    monkeypatch.setattr(
        dd_mod.importlib,
        "import_module",
        lambda name: fake_mods[name] if name in fake_mods else orig_import(name),
    )

    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200, json={"url": "http://127.0.0.1:22085/ui/auth?ticket=pre1"}
            )
        ),
        base_url="http://127.0.0.1:22085",
    )
    ctrl = DropdownController(
        gateway_url="http://127.0.0.1:22085",
        token="tok-bridge",
        http_client=client,
    )

    rc = run_dropdown_daemon(ctrl, start_visible=False)
    assert rc == 0
    assert ephemeral_created == [True]
    assert owned_names == [DROPDOWN_DBUS_NAME]
    assert loaded_uris == ["http://127.0.0.1:22085/ui/auth?ticket=pre1"]

    win = windows[0]
    wv = webviews[0]
    assert win.decorated is False
    assert "mypai-dropdown-window" in win.css_classes
    assert win.visible is False
    # Milestone 22 default console mode is Half-GUI (50% right-docked); toggling switches to Full (100%)
    assert win.default_size == (960, int(round((1080 - 32) * 1.0)))
    ctrl.toggle_half_full()
    assert win.default_size == (1920, int(round((1080 - 32) * 1.0)))
    ctrl.toggle_half_full()
    assert win.default_size == (960, int(round((1080 - 32) * 1.0)))
    assert wv.settings.media_stream is True

    # Show -> visible & dispatches focus JS; close-request hides instead of destroying
    assert ctrl.show("inbox") is True
    assert win.visible is True
    assert any("focus=inbox" in js for js in evaluated_js)
    assert win.handlers["close-request"](win) is True
    assert win.visible is False

    # Microphone permission auto-grant vs camera deny
    mic_req = _FakeUserMediaReq(audio=True, video=False)
    wv.handlers["permission-request"](wv, mic_req)
    assert mic_req.allowed is True

    cam_req = _FakeUserMediaReq(audio=True, video=True)
    wv.handlers["permission-request"](wv, cam_req)
    assert cam_req.allowed is False

    client.close()


def test_bin_mypai_dropdown_executable_and_help(tmp_path: Path) -> None:
    wrapper = REPO_ROOT / "bin" / "mypai-dropdown"
    assert wrapper.is_file()
    assert os.access(wrapper, os.X_OK)
    env = {
        **os.environ,
        "XDG_DATA_HOME": str(tmp_path / "empty-xdg"),
        "PYTHONPATH": str(REPO_ROOT / "src"),
    }
    proc = subprocess.run(
        [str(wrapper), "--help"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "--toggle" in proc.stdout
    assert "--wish" in proc.stdout
    assert "--voice-live" in proc.stdout


def test_run_dropdown_daemon_retries_initial_preload_when_gateway_booting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When Gateway is still binding :22085 on startup, dropdown retries ticket mint instead of sticking."""
    monkeypatch.delenv("SANDBOX", raising=False)
    monkeypatch.delenv("SANDBOX_NAME", raising=False)

    loaded_uris: list[str] = []
    scheduled_timers: list[tuple[int, Any]] = []
    attempts = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("Connection refused", request=request)
        return httpx.Response(200, json={"url": "http://127.0.0.1:22085/ui/auth?ticket=retry-ok"})

    class _FakeWebView:
        def __init__(self, **_kwargs: Any) -> None:
            self.uri = ""

        def get_settings(self) -> Any:
            return SimpleNamespace(
                set_enable_media_stream=lambda _v: None,
                set_enable_webaudio=lambda _v: None,
                set_enable_developer_extras=lambda _v: None,
                set_enable_write_console_messages_to_stdout=lambda _v: None,
            )

        def connect(self, _sig: str, _cb: Any) -> None:
            return None

        def load_uri(self, uri: str) -> None:
            self.uri = uri
            loaded_uris.append(uri)

    class _FakeWindow:
        def __init__(self, **_kwargs: Any) -> None:
            return None

        def set_title(self, _t: str) -> None:
            return None

        def set_decorated(self, _v: bool) -> None:
            return None

        def add_css_class(self, _c: str) -> None:
            return None

        def set_child(self, _c: Any) -> None:
            return None

        def set_default_size(self, _w: int, _h: int) -> None:
            return None

        def set_visible(self, _v: bool) -> None:
            return None

        def present(self) -> None:
            return None

        def connect(self, _s: str, _cb: Any) -> None:
            return None

    class _FakeApp:
        def __init__(self, **_kwargs: Any) -> None:
            return None

        def hold(self) -> None:
            return None

        def do_activate(self) -> None:
            return None

        def do_shutdown(self) -> None:
            return None

        def run(self, _argv: list[str]) -> int:
            self.do_activate()
            return 0

    fake_mods = {
        "gi": SimpleNamespace(require_version=lambda *_a: None),
        "gi.repository.Gtk": SimpleNamespace(
            Application=_FakeApp,
            ApplicationWindow=_FakeWindow,
            CssProvider=lambda: SimpleNamespace(load_from_string=lambda _s: None),
            StyleContext=SimpleNamespace(add_provider_for_display=lambda *_a: None),
            STYLE_PROVIDER_PRIORITY_APPLICATION=600,
        ),
        "gi.repository.Gdk": SimpleNamespace(
            Display=SimpleNamespace(get_default=lambda: None),
        ),
        "gi.repository.Gio": SimpleNamespace(
            ApplicationFlags=SimpleNamespace(FLAGS_NONE=0),
            BusType=SimpleNamespace(SESSION=2),
            BusNameOwnerFlags=SimpleNamespace(REPLACE=1),
            DBusNodeInfo=SimpleNamespace(
                new_for_xml=lambda _xml: SimpleNamespace(interfaces=[SimpleNamespace()])
            ),
            bus_own_name=lambda *_a: 1,
            bus_unown_name=lambda _id: None,
        ),
        "gi.repository.GLib": SimpleNamespace(
            Variant=lambda sig, val: (sig, val),
            timeout_add_seconds=lambda delay, cb: (
                scheduled_timers.append((delay, cb)),
                len(scheduled_timers),
            )[1],
            source_remove=lambda _sid: True,
        ),
        "gi.repository.WebKit": SimpleNamespace(
            NetworkSession=SimpleNamespace(new_ephemeral=lambda: SimpleNamespace()),
            UserContentManager=lambda: SimpleNamespace(
                register_script_message_handler=lambda _n: True,
                connect=lambda _s, _cb: None,
            ),
            WebView=_FakeWebView,
            UserMediaPermissionRequest=object,
            PolicyDecisionType=SimpleNamespace(
                NAVIGATION_ACTION=0, NEW_WINDOW_ACTION=1, RESPONSE=2
            ),
        ),
    }
    orig_import = dd_mod.importlib.import_module
    monkeypatch.setattr(
        dd_mod.importlib,
        "import_module",
        lambda name: fake_mods[name] if name in fake_mods else orig_import(name),
    )

    client = httpx.Client(
        transport=httpx.MockTransport(_handler),
        base_url="http://127.0.0.1:22085",
    )
    ctrl = DropdownController(
        gateway_url="http://127.0.0.1:22085",
        token="tok-bridge",
        http_client=client,
    )
    assert run_dropdown_daemon(ctrl, start_visible=False) == 0
    assert attempts == 1
    assert loaded_uris == []
    assert len(scheduled_timers) == 1
    assert scheduled_timers[0][0] == dd_mod.INITIAL_PRELOAD_RETRY_DELAYS_SECONDS[0]

    # Fire scheduled retry once Gateway is ready
    assert scheduled_timers[0][1]() is False
    assert attempts == 2
    assert loaded_uris == ["http://127.0.0.1:22085/ui/auth?ticket=retry-ok"]
    client.close()


def test_console_prefs_autosave_roundtrip_and_bootstrap_js(tmp_path: Any) -> None:
    from mypai.desktop.dropdown import (
        ConsolePrefs,
        build_console_prefs_bootstrap_js,
        load_console_prefs,
        save_console_prefs,
    )

    prefs_file = tmp_path / "mypai" / "console-prefs.json"
    assert load_console_prefs(prefs_file) == ConsolePrefs()

    # Controller persists geometry mode, theme, zoom, and focus halo cleanly
    seen_updates: list[ConsolePrefs] = []
    ctrl = DropdownController(
        gateway_url="http://127.0.0.1:22085",
        token="tok-bridge",
        geometry_mode="half",
        prefs_path=prefs_file,
        on_prefs_changed=seen_updates.append,
    )
    ctrl.set_geometry_mode("full")
    ctrl.update_prefs(
        {
            "color_scheme": "dark",
            "font_scale": 117,  # snaps to 115
            "focus_halo": False,
        }
    )
    reloaded = load_console_prefs(prefs_file)
    assert reloaded == ConsolePrefs(
        console_mode="full",
        color_scheme="dark",
        font_scale=115,
        focus_halo=False,
    )
    assert seen_updates[-1] == reloaded

    # Bootstrap JS seeds localStorage keys cleanly without any secrets/tokens
    js = build_console_prefs_bootstrap_js(reloaded)
    assert '"mypai-console-mode": "full"' in js
    assert '"mypai-color-scheme": "dark"' in js
    assert '"mypai-font-scale": "115"' in js
    assert '"mypai-focus-halo": "off"' in js
    assert "tok-bridge" not in js

    # Corrupt file falls back gracefully to defaults
    prefs_file.write_text("{not-json", encoding="utf-8")
    assert load_console_prefs(prefs_file) == ConsolePrefs()
    save_console_prefs(reloaded, prefs_file)
    assert load_console_prefs(prefs_file) == reloaded
    ctrl.close()
