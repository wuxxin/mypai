"""Milestone 23 Wave 2 Track B unit tests: Bauchbinde banner, MPRIS+, Preferences Proxy & Desktop Deduplication."""

from __future__ import annotations

import asyncio
import inspect
import stat
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from dbus_fast import MessageType, Variant
from dbus_fast.service import ServiceInterface
from starlette.applications import Starlette
from starlette.middleware import Middleware

from mypai.desktop import bridge as bridge_mod
from mypai.desktop import console as console_mod
from mypai.desktop.bridge import (
    BRIDGE_DBUS_PATH,
    DesktopBridgeService,
    HostGSettingsBackend,
    create_bridge_app,
)
from mypai.desktop.console import (
    build_arg_parser,
    build_dropdown_next_path,
    load_console_prefs,
    normalize_focus_target,
    open_browser_ui,
)
from mypai.desktop.dbus_backend import DesktopDbusBackend
from mypai.desktop.mpris_ctl import (
    MprisController,
    validate_default_audio_player,
)
from mypai.gateway.desktop_client import DesktopBridgeClient
from mypai.gateway.role_auth import (
    ALL_MCP_TOOLS,
    RoleBearerAuthMiddleware,
    RoleTokenRegistry,
    compute_mcp_tool_surface,
)
from mypai.gateway.routes.mcp_bridge import build_mcp_bridge_routes

REPO_ROOT = Path(__file__).resolve().parents[2]


class _FakeGSettings:
    """In-memory Gio.Settings double for testing HostPreferences proxy without touching host dconf."""

    def __init__(self, initial: dict[str, Any] | None = None) -> None:
        self.values: dict[str, Any] = {
            "half-console-position": "right",
            "default-console-mode": "half",
            "show-myinfo": True,
            "show-net-disk": True,
            "hide-activities-button": True,
            "myinfo-position": "left",
            "mypai-position": "right",
            "myinfo-refresh-seconds": 2,
            "bauchbinde-enabled": True,
            "bauchbinde-source-file": "",
            "bauchbinde-interval-sec": 30,
            "bauchbinde-duration-ms": 6000,
        }
        if initial:
            self.values.update(initial)
        self.sync_calls = 0

    def get_boolean(self, key: str) -> bool:
        return bool(self.values[key])

    def set_boolean(self, key: str, value: bool) -> None:
        self.values[key] = bool(value)

    def get_int(self, key: str) -> int:
        return int(self.values[key])

    def set_int(self, key: str, value: int) -> None:
        self.values[key] = int(value)

    def get_string(self, key: str) -> str:
        return str(self.values[key])

    def set_string(self, key: str, value: str) -> None:
        self.values[key] = str(value)

    def sync(self) -> None:
        self.sync_calls += 1


class _MockMultiMprisBus:
    """In-memory D-Bus session bus with multiple MPRIS players and optional GNOME Shell ShowBanner."""

    def __init__(
        self,
        players: dict[str, dict[str, Any]] | None = None,
        *,
        shell_banner_available: bool = True,
        shell_banner_result: bool = True,
    ) -> None:
        self.players: dict[str, dict[str, Any]] = players or {}
        self.shell_banner_available = shell_banner_available
        self.shell_banner_result = shell_banner_result
        self.invoked: list[tuple[str, str]] = []
        self.banners: list[list[Any]] = []
        self.exported: dict[str, Any] = {}

    def export(self, path: str, iface: Any) -> None:
        self.exported[path] = iface

    def unexport(self, path: str, iface: Any = None) -> None:
        del iface
        self.exported.pop(path, None)

    async def request_name(self, _name: str) -> int:
        return 1

    async def release_name(self, _name: str) -> int:
        return 1

    async def call(self, msg: Any) -> Any:
        class _Reply:
            def __init__(self, body: list[Any], error_name: str = "") -> None:
                self.message_type = MessageType.ERROR if error_name else MessageType.METHOD_RETURN
                self.body = body
                self.error_name = error_name

        if msg.destination == "org.gnome.Shell" and msg.member == "ShowBanner":
            if not self.shell_banner_available:
                return _Reply([], error_name="org.freedesktop.DBus.Error.ServiceUnknown")
            self.banners.append(list(msg.body or []))
            return _Reply([self.shell_banner_result])

        if msg.member == "ListNames":
            return _Reply([list(self.players.keys())])

        dest = str(msg.destination)
        if dest not in self.players:
            return _Reply([], error_name="org.freedesktop.DBus.Error.NameHasNoOwner")
        info = self.players[dest]
        if msg.member == "Get":
            prop = msg.body[1]
            if prop == "PlaybackStatus":
                return _Reply([Variant("s", info["status"])])
            if prop == "Metadata":
                return _Reply(
                    [
                        Variant(
                            "a{sv}",
                            {
                                "xesam:title": Variant("s", info["title"]),
                                "xesam:artist": Variant("as", info["artist"]),
                            },
                        )
                    ]
                )
        if msg.member in ("PlayPause", "Play", "Pause", "Next", "Previous"):
            self.invoked.append((dest, msg.member))
            if msg.member == "PlayPause":
                info["status"] = "Paused" if info["status"] == "Playing" else "Playing"
            elif msg.member == "Play":
                info["status"] = "Playing"
            elif msg.member == "Pause":
                info["status"] = "Paused"
            return _Reply([])
        return _Reply([], error_name="org.freedesktop.DBus.Error.UnknownMethod")


class _FakeDbus(DesktopDbusBackend):
    def __init__(self, *, bus: Any = None) -> None:
        super().__init__(afk_threshold_ms=300_000)
        self._connected = True
        self._bus = bus

    async def connect(self) -> bool:
        self._connected = True
        return True

    async def disconnect(self) -> None:
        self._connected = False


def test_desktop_deduplication_legacy_files_deleted_and_zero_refs() -> None:
    """Verify retired desktop modules & bin wrappers are completely deleted (zero shims)."""
    for rel in (
        "src/mypai/desktop/shortcuts.py",
        "src/mypai/desktop/hotkey_setup.py",
        "src/mypai/desktop/dialog.py",
        "bin/mypai-hotkey-setup",
        "bin/mypai-ui-open",
    ):
        assert not (REPO_ROOT / rel).exists(), f"Retired file still present: {rel}"

    bridge_src = inspect.getsource(bridge_mod)
    for forbidden in (
        "GlobalShortcutsManager",
        "mypai.desktop.shortcuts",
        "mypai.desktop.hotkey_setup",
        "mypai.desktop.dialog",
        "_run_dialog_subprocess",
    ):
        assert forbidden not in bridge_src, f"Retired symbol {forbidden!r} still in bridge.py"


@pytest.mark.asyncio
async def test_mpris_plus_multi_player_selection_and_auto_launch(tmp_path: Path) -> None:
    """MPRIS+ enumerates all players, honors player selection, and auto-launches configured player."""
    launched_cmds: list[list[str]] = []

    def _fake_launcher(cmd: list[str]) -> bool:
        launched_cmds.append(list(cmd))
        return True

    bus = _MockMultiMprisBus(
        {
            "org.mpris.MediaPlayer2.tauon": {
                "status": "Paused",
                "title": "Nocturne",
                "artist": ["Chopin"],
            },
            "org.mpris.MediaPlayer2.vlc": {
                "status": "Paused",
                "title": "Podcast Ep 42",
                "artist": ["Host"],
            },
        }
    )
    mpris = MprisController(
        player_launcher=_fake_launcher,
        which=lambda b: f"/usr/bin/{b}" if b in ("tauon", "gtk-launch") else None,
        default_audio_player="tauon",
    )
    svc = DesktopBridgeService(
        gateway_url="http://gw",
        desktop_bridge_token="tok-bridge",
        dbus_backend=_FakeDbus(bus=bus),
        mpris_controller=mpris,
        console_prefs_path=tmp_path / "console-prefs.json",
        presence_refresh_interval_seconds=0.0,
    )
    app = create_bridge_app(svc)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bridge"
    ) as api:
        # 1. Enumerate all players via GET /v1/media/players and POST /v1/media/control(players)
        r_list = await api.get("/v1/media/players")
        assert r_list.status_code == 200
        names = {p["player"] for p in r_list.json()["players"]}
        assert names == {"tauon", "vlc"}
        assert r_list.json()["default_audio_player"] == "tauon"

        r_act_list = await api.post("/v1/media/control", json={"action": "players"})
        assert r_act_list.status_code == 200
        assert len(r_act_list.json()["players"]) == 2

        # 2. Select preferred player (vlc) -> subsequent play_pause targets vlc!
        r_sel = await api.post(
            "/v1/media/control", json={"action": "select_player", "player": "vlc"}
        )
        assert r_sel.status_code == 200
        assert r_sel.json()["selected_player"] == "vlc"
        assert r_sel.json()["player"] == "vlc"

        r_play = await api.post("/v1/media/control", json={"action": "play_pause"})
        assert r_play.status_code == 200
        assert bus.invoked[-1] == ("org.mpris.MediaPlayer2.vlc", "PlayPause")

        # 3. Clear players -> play_pause auto-launches configured default_audio_player (tauon)!
        bus.players.clear()
        r_auto = await api.post("/v1/media/control", json={"action": "play_pause"})
        assert r_auto.status_code == 200
        body = r_auto.json()
        assert body["ok"] is True
        assert body["auto_launched"] is True
        assert body["launched_player"] == "tauon"
        assert launched_cmds[-1] == ["/usr/bin/tauon"]

        # 4. Explicit launch_default works cleanly
        r_ld = await api.post("/v1/media/control", json={"action": "launch_default"})
        assert r_ld.status_code == 200
        assert r_ld.json()["launched"] is True

    # Validation rejects unsafe player strings
    assert validate_default_audio_player("tauon") == "tauon"
    assert validate_default_audio_player("org.strawberrymusicplayer.strawberry.desktop") == (
        "org.strawberrymusicplayer.strawberry.desktop"
    )
    for bad in ("../evil", "bash -c id", "--flag", "unknown-binary"):
        with pytest.raises(ValueError):
            validate_default_audio_player(bad)


@pytest.mark.asyncio
async def test_host_preferences_proxy_reads_writes_gsettings_and_console_prefs(
    tmp_path: Path,
) -> None:
    """GET/PATCH /v1/preferences syncs GSettings (mypai@mypai), console-prefs.json & MPRIS default player."""
    fake_gs = _FakeGSettings()
    prefs_path = tmp_path / "mypai" / "console-prefs.json"
    svc = DesktopBridgeService(
        gateway_url="http://gw",
        desktop_bridge_token="tok-bridge",
        dbus_backend=_FakeDbus(),
        gsettings_backend=HostGSettingsBackend(settings_factory=lambda: fake_gs),
        console_prefs_path=prefs_path,
        presence_refresh_interval_seconds=0.0,
    )
    app = create_bridge_app(svc)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bridge"
    ) as api:
        r_get = await api.get("/v1/preferences")
        assert r_get.status_code == 200
        data = r_get.json()
        assert data["ok"] is True
        assert data["gsettings_available"] is True
        assert data["preferences"]["half_console_position"] == "right"
        assert data["preferences"]["bauchbinde_enabled"] is True
        assert data["preferences"]["bauchbinde_interval_seconds"] == 30

        # PATCH with mixed snake_case & kebab-case updates GSettings + console-prefs.json + MPRIS
        r_patch = await api.patch(
            "/v1/preferences",
            json={
                "half-console-position": "center",
                "show_myinfo": False,
                "bauchbinde_enabled": False,
                "bauchbinde_source": "~/private/stichworte-sammlung.txt",
                "bauchbinde_interval_seconds": 45,
                "bauchbinde_duration_ms": 5000,
                "theme": "dark",
                "font_scale": 115,
                "focus_halo": False,
                "default_console_mode": "full",
                "default_audio_player": "strawberry",
            },
        )
        assert r_patch.status_code == 200
        p = r_patch.json()
        assert p["ok"] is True
        assert p["gsettings_written"] is True
        assert fake_gs.values["half-console-position"] == "center"
        assert fake_gs.values["show-myinfo"] is False
        assert fake_gs.values["bauchbinde-enabled"] is False
        assert fake_gs.values["bauchbinde-source-file"] == "~/private/stichworte-sammlung.txt"
        assert fake_gs.values["bauchbinde-interval-sec"] == 45
        assert fake_gs.values["bauchbinde-duration-ms"] == 5000
        assert fake_gs.values["default-console-mode"] == "full"
        assert fake_gs.sync_calls >= 1

        # Console prefs written atomically with mode 0600 and MPRIS default player updated live
        assert prefs_path.is_file()
        assert stat.S_IMODE(prefs_path.stat().st_mode) == 0o600
        loaded = load_console_prefs(prefs_path)
        assert loaded.color_scheme == "dark"
        assert loaded.font_scale == 115
        assert loaded.focus_halo is False
        assert loaded.console_mode == "full"
        assert loaded.default_audio_player == "strawberry"
        assert svc.mpris.default_audio_player == "strawberry"

        # Validation rejects unknown keys or out-of-range values with HTTP 400
        assert (await api.patch("/v1/preferences", json={"unknown_key": True})).status_code == 400
        assert (
            await api.patch("/v1/preferences", json={"bauchbinde_interval_seconds": 1})
        ).status_code == 400
        assert (
            await api.patch("/v1/preferences", json={"half_console_position": "top"})
        ).status_code == 400


@pytest.mark.asyncio
async def test_banner_dispatch_bridge_dbus_client_and_gateway_mcp_gating(tmp_path: Path) -> None:
    """POST /v1/banner, D-Bus ShowBanner, DesktopBridgeClient.show_banner & Gateway /v1/media/desktop-banner."""
    # 1. Live GNOME Shell D-Bus available -> displayed=True
    bus = _MockMultiMprisBus(shell_banner_available=True, shell_banner_result=True)
    svc = DesktopBridgeService(
        gateway_url="http://gw",
        desktop_bridge_token="tok-bridge",
        dbus_backend=_FakeDbus(bus=bus),
        console_prefs_path=tmp_path / "c1.json",
        presence_refresh_interval_seconds=0.0,
    )
    await svc.start()
    app = create_bridge_app(svc)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bridge"
    ) as api:
        r_ok = await api.post(
            "/v1/banner",
            json={
                "text": "Headache logged",
                "title": "BioFeedback",
                "level": "success",
                "duration_ms": 4500,
                "source": "voice_note",
            },
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["ok"] is True
        assert body["displayed"] is True
        assert body["reason"] == "shown"
        assert bus.banners[-1] == ["Headache logged", "BioFeedback", "success", 4500, "voice_note"]

        # D-Bus org.mypai.DesktopBridge.ShowBanner method also dispatches cleanly
        iface = bus.exported[BRIDGE_DBUS_PATH]
        methods = {m.name: m for m in ServiceInterface._get_methods(iface)}
        assert (
            methods["ShowBanner"].fn(iface, "D-Bus insert", "Title", "info", 3000, "dbus") is True
        )
        await asyncio.sleep(0.02)
        assert bus.banners[-1] == ["D-Bus insert", "Title", "info", 3000, "dbus"]

        # Empty text / invalid level rejected with 400
        assert (await api.post("/v1/banner", json={"text": "   "})).status_code == 400
        assert (
            await api.post("/v1/banner", json={"text": "Hi", "level": "extreme"})
        ).status_code == 400

    await svc.stop()

    # 2. Headless / GNOME extension unavailable -> graceful ok=True, displayed=False (no crash!)
    bus_headless = _MockMultiMprisBus(shell_banner_available=False)
    svc_headless = DesktopBridgeService(
        gateway_url="http://gw",
        desktop_bridge_token="tok-bridge",
        dbus_backend=_FakeDbus(bus=bus_headless),
        console_prefs_path=tmp_path / "c2.json",
        presence_refresh_interval_seconds=0.0,
    )
    res_headless = await svc_headless.show_banner("Offline check", level="info")
    assert res_headless["ok"] is True
    assert res_headless["displayed"] is False
    assert res_headless["reason"] == "gnome_extension_unavailable"

    # 3. DesktopBridgeClient.show_banner exact signature + offline fallback
    sig = inspect.signature(DesktopBridgeClient.show_banner)
    assert list(sig.parameters.keys()) == [
        "self",
        "text",
        "title",
        "level",
        "duration_ms",
        "source",
    ]
    offline_client = DesktopBridgeClient(tmp_path / "missing.sock")
    off_res = await offline_client.show_banner("Hello")
    assert off_res["ok"] is False
    assert off_res["displayed"] is False
    assert off_res["status_code"] == 503

    # 4. Gateway POST /v1/media/desktop-banner & POST /v1/media/mpris role gating + 47 MCP tools
    assert len(ALL_MCP_TOOLS) == 47
    assert "desktop_banner" in ALL_MCP_TOOLS
    assert "desktop_banner" in compute_mcp_tool_surface("admin")["tools"]
    assert "desktop_banner" in compute_mcp_tool_surface("admin-cloud")["tools"]
    assert "desktop_banner" in compute_mcp_tool_surface("coordinator")["tools"]
    assert "desktop_banner" not in compute_mcp_tool_surface("peer")["tools"]
    assert "desktop_banner" not in compute_mcp_tool_surface("peer-cloud")["tools"]
    assert "desktop_banner" not in compute_mcp_tool_surface("limited")["tools"]

    banner_calls: list[dict[str, Any]] = []
    mpris_calls: list[tuple[str, str | None]] = []

    class _StubBridge:
        async def show_banner(
            self,
            text: str,
            *,
            title: str = "",
            level: str = "info",
            duration_ms: int = 4500,
            source: str = "gateway",
        ) -> dict[str, Any]:
            rec = {
                "text": text,
                "title": title,
                "level": level,
                "duration_ms": duration_ms,
                "source": source,
            }
            banner_calls.append(rec)
            return {"ok": True, "displayed": True, **rec}

        async def media_control(self, action: str, *, player: str | None = None) -> dict[str, Any]:
            mpris_calls.append((action, player))
            return {"ok": True, "action": action, "player": player or ""}

    from tests.unit.test_gateway_mcp_bridge import _FakeGatewayContext

    reg = RoleTokenRegistry()
    reg.seed_token("admin", "t-admin")
    reg.seed_token("admin-cloud", "t-admin-cloud")
    reg.seed_token("coordinator", "t-coord")
    reg.seed_token("peer", "t-peer")
    reg.seed_token("limited", "t-limited")

    ctx = _FakeGatewayContext(
        daemon_dir=tmp_path / "daemon", desktop_bridge=cast(Any, _StubBridge())
    )
    gw_app = Starlette(
        routes=build_mcp_bridge_routes(cast(Any, ctx), desktop_bridge=_StubBridge()),
        middleware=[Middleware(RoleBearerAuthMiddleware, registry=reg)],
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gw_app), base_url="http://gw"
    ) as client:
        for tok in ("t-admin", "t-admin-cloud", "t-coord"):
            r = await client.post(
                "/v1/media/desktop-banner",
                headers={"Authorization": f"Bearer {tok}"},
                json={"text": "Saved!", "title": "MyPAI", "level": "success", "duration_ms": 3000},
            )
            assert r.status_code == 200
            assert r.json()["displayed"] is True

        # peer, limited, and ephemeral admin are denied (403)
        assert (
            await client.post(
                "/v1/media/desktop-banner",
                headers={"Authorization": "Bearer t-peer"},
                json={"text": "Nope"},
            )
        ).status_code == 403
        assert (
            await client.post(
                "/v1/media/desktop-banner",
                headers={"Authorization": "Bearer t-limited"},
                json={"text": "Nope"},
            )
        ).status_code == 403
        assert (
            await client.post(
                "/v1/media/desktop-banner",
                headers={"Authorization": "Bearer t-admin", "X-MyPAI-Ephemeral": "1"},
                json={"text": "Nope"},
            )
        ).status_code == 403

        # Multi-player MPRIS actions accepted on /v1/media/mpris
        for act in ("players", "select_player", "launch_default"):
            r_m = await client.post(
                "/v1/media/mpris",
                headers={"Authorization": "Bearer t-coord"},
                json={"action": act, "player": "tauon" if act == "select_player" else None},
            )
            assert r_m.status_code == 200
            assert r_m.json()["action"] == act
    assert len(banner_calls) == 3
    assert [a for a, _ in mpris_calls] == ["players", "select_player", "launch_default"]


def test_console_open_browser_and_item_focus_targeting(tmp_path: Path) -> None:
    """mypai-console --open-browser handles fallback and AP-/AK- focus targeting cleanly."""
    parser = build_arg_parser()
    assert parser.parse_args(["--open-browser"]).open_browser == "/ui"
    assert parser.parse_args(["--open-browser", "/ui#/board"]).open_browser == "/ui#/board"

    opened: list[str] = []
    ok = open_browser_ui(
        "#/board",
        gateway_url="http://127.0.0.1:22085",
        bridge_socket=tmp_path / "missing.sock",
        external_opener=lambda u: opened.append(u) or True,
    )
    assert ok is True
    assert opened == ["http://127.0.0.1:22085/ui/login"]

    # AP-/AK- notification targeting
    assert normalize_focus_target("approval:AP-123") == "approval:AP-123"
    assert normalize_focus_target("AP-123") == "approval:AP-123"
    assert normalize_focus_target("ask:AK-456") == "ask:AK-456"
    assert normalize_focus_target("AK-456") == "ask:AK-456"
    assert build_dropdown_next_path("approval:AP-123") == (
        "/ui#/chat?surface=console&focus=inbox&item=AP-123"
    )
    assert build_dropdown_next_path("ask:AK-456") == (
        "/ui#/chat?surface=console&focus=questions&item=AK-456"
    )
    assert console_mod.build_focus_dispatch_js("approval:AP-123")
