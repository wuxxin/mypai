"""Offline unit tests for GSConnect D-Bus collector, bridge /v1/devices, and Gateway wiring."""

from __future__ import annotations

import asyncio
import inspect
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from dbus_fast import MessageFlag, MessageType, Variant

import mypai.desktop.bridge as bridge_mod
import mypai.desktop.gsconnect as gs_mod
import mypai.gateway.overview as ov_mod
from mypai.desktop.bridge import DesktopBridgeService, create_bridge_app
from mypai.desktop.gsconnect import (
    DBUS_INTERFACE,
    GSCONNECT_BUS_NAME,
    GSCONNECT_DEVICE_INTERFACE,
    GSCONNECT_EXTENSION_UUID,
    GSCONNECT_MATCH_RULES,
    GSCONNECT_OBJECT_PATH,
    GSCONNECT_TELEPHONY_INTERFACE,
    GTK_ACTIONS_INTERFACE,
    OBJECT_MANAGER_INTERFACE,
    PROPERTIES_INTERFACE,
    GSConnectMonitor,
    MobilePresenceSnapshot,
    check_gsconnect_setup,
    collect_gsconnect_devices,
    parse_battery_action_state,
    parse_managed_device,
    parse_telephony_from_interfaces,
    parse_telephony_state,
    summarize_mobile_presence,
)
from mypai.desktop.gsconnect import main as gsconnect_main
from mypai.gateway.api import create_http_app
from mypai.gateway.config import GatewayConfig
from mypai.gateway.desktop_client import DesktopBridgeClient
from mypai.gateway.overview import build_overview


class _FakeDbusReply:
    def __init__(
        self,
        *,
        message_type: MessageType = MessageType.METHOD_RETURN,
        body: list[Any] | None = None,
        error_name: str | None = None,
    ) -> None:
        self.message_type = message_type
        self.body = body if body is not None else []
        self.error_name = error_name


class _FakeSessionBus:
    """In-memory mock of dbus_fast MessageBus for hermetic GSConnect tests."""

    def __init__(
        self,
        *,
        managed_objects: dict[str, Any] | None = None,
        objects_error: tuple[str, str] | None = None,
        battery_by_path: dict[str, Any] | None = None,
        battery_errors: dict[str, tuple[str, str]] | None = None,
        delay_s: float = 0.0,
    ) -> None:
        self.managed_objects = managed_objects if managed_objects is not None else {}
        self.objects_error = objects_error
        self.battery_by_path = battery_by_path or {}
        self.battery_errors = battery_errors or {}
        self.delay_s = delay_s
        self.calls: list[Any] = []
        self.disconnected = False

    async def call(self, msg: Any) -> _FakeDbusReply:
        self.calls.append(msg)
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)

        if (
            msg.destination == GSCONNECT_BUS_NAME
            and msg.path == GSCONNECT_OBJECT_PATH
            and msg.interface == OBJECT_MANAGER_INTERFACE
            and msg.member == "GetManagedObjects"
        ):
            if self.objects_error is not None:
                err_name, err_text = self.objects_error
                return _FakeDbusReply(
                    message_type=MessageType.ERROR,
                    error_name=err_name,
                    body=[err_text],
                )
            return _FakeDbusReply(body=[self.managed_objects])

        if (
            msg.destination == GSCONNECT_BUS_NAME
            and msg.interface == GTK_ACTIONS_INTERFACE
            and msg.member == "Describe"
            and msg.body == ["battery"]
        ):
            if msg.path in self.battery_errors:
                err_name, err_text = self.battery_errors[msg.path]
                return _FakeDbusReply(
                    message_type=MessageType.ERROR,
                    error_name=err_name,
                    body=[err_text],
                )
            if msg.path in self.battery_by_path:
                return _FakeDbusReply(body=[self.battery_by_path[msg.path]])
            return _FakeDbusReply(
                message_type=MessageType.ERROR,
                error_name="org.freedesktop.DBus.Error.InvalidArgs",
                body=["The named action ('battery') does not exist."],
            )

        return _FakeDbusReply(
            message_type=MessageType.ERROR,
            error_name="org.freedesktop.DBus.Error.UnknownMethod",
            body=[f"Unexpected call {msg.interface}.{msg.member}"],
        )

    def disconnect(self) -> None:
        self.disconnected = True


def _device_entry(
    *,
    dev_id: str,
    name: str,
    dev_type: str = "phone",
    connected: bool = False,
    paired: bool = True,
    reachable: bool | None = None,
) -> dict[str, Any]:
    props: dict[str, Any] = {
        "Connected": Variant("b", connected),
        "Id": Variant("s", dev_id),
        "Name": Variant("s", name),
        "Paired": Variant("b", paired),
        "Type": Variant("s", dev_type),
        "IconName": Variant("s", "smartphone-symbolic"),
        "EncryptionInfo": Variant("s", ""),
    }
    if reachable is not None:
        props["Reachable"] = Variant("b", reachable)
    return {GSCONNECT_DEVICE_INTERFACE: props}


def _battery_action(
    *,
    enabled: bool = True,
    charging: bool = False,
    level: int = 80,
    icon: str = "battery-good-symbolic",
    time_s: int = 3600,
) -> tuple[bool, str, list[Variant]]:
    return (enabled, "(bsii)", [Variant("(bsii)", [charging, icon, level, time_s])])


class _FakeBridgeDbus:
    """Minimal DesktopDbusBackend stub for bridge HTTP app tests."""

    def __init__(self) -> None:
        self.connected = True

    def set_callbacks(self, **_kwargs: Any) -> None:
        return None

    async def connect(self) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    async def refresh_presence(self) -> Any:
        from mypai.desktop.dbus_backend import DesktopPresenceSnapshot

        return DesktopPresenceSnapshot(active=True, connected=True)


@pytest.mark.asyncio
async def test_collect_gsconnect_connected_devices_with_battery_and_sorting() -> None:
    path_phone = f"{GSCONNECT_OBJECT_PATH}/Device/phone_01"
    path_tablet = f"{GSCONNECT_OBJECT_PATH}/Device/tablet_02"
    path_offline = f"{GSCONNECT_OBJECT_PATH}/Device/phone_03"

    bus = _FakeSessionBus(
        managed_objects={
            path_offline: _device_entry(
                dev_id="phone_03", name="Alpha Offline", dev_type="phone", connected=False
            ),
            path_tablet: _device_entry(
                dev_id="tablet_02", name="Zeta Tab", dev_type="tablet", connected=True
            ),
            path_phone: _device_entry(
                dev_id="phone_01", name="Pixel 9", dev_type="phone", connected=True
            ),
            "/org/gnome/Shell/Extensions/GSConnect/Other": {"org.gtk.Actions": {}},
        },
        battery_by_path={
            path_phone: _battery_action(charging=True, level=84),
            path_tablet: _battery_action(charging=False, level=51),
        },
    )

    async def _factory() -> _FakeSessionBus:
        return bus

    snap = await collect_gsconnect_devices(bus_factory=_factory)

    assert snap["ok"] is True
    assert snap["available"] is True
    assert snap["service"] == GSCONNECT_BUS_NAME
    assert snap["error"] is None
    assert snap["count"] == 3
    assert snap["connected_count"] == 2
    assert bus.disconnected is True

    # Verify NO_AUTOSTART flag is set on every D-Bus message
    assert len(bus.calls) == 3  # 1 GetManagedObjects + 2 Describe('battery') for connected devices
    assert all(msg.flags == MessageFlag.NO_AUTOSTART for msg in bus.calls)

    # Connected devices come first (sorted by name), then disconnected devices
    devices = snap["devices"]
    assert [d["id"] for d in devices] == ["phone_01", "tablet_02", "phone_03"]
    assert devices[0] == {
        "id": "phone_01",
        "name": "Pixel 9",
        "type": "phone",
        "connected": True,
        "reachable": True,
        "paired": True,
        "battery_level": 84,
        "battery_charging": True,
    }
    assert devices[1] == {
        "id": "tablet_02",
        "name": "Zeta Tab",
        "type": "tablet",
        "connected": True,
        "reachable": True,
        "paired": True,
        "battery_level": 51,
        "battery_charging": False,
    }
    assert devices[2] == {
        "id": "phone_03",
        "name": "Alpha Offline",
        "type": "phone",
        "connected": False,
        "reachable": False,
        "paired": True,
        "battery_level": None,
        "battery_charging": None,
    }


@pytest.mark.asyncio
async def test_collect_gsconnect_disconnected_only_skips_battery_query() -> None:
    path_a = f"{GSCONNECT_OBJECT_PATH}/Device/5292eda960cc45a3a138fec1dc35d34d"
    path_b = f"{GSCONNECT_OBJECT_PATH}/Device/b7b6a803acfc0c13"
    bus = _FakeSessionBus(
        managed_objects={
            path_a: _device_entry(
                dev_id="5292eda960cc45a3a138fec1dc35d34d",
                name="dot",
                dev_type="phone",
                connected=False,
                paired=True,
            ),
            path_b: _device_entry(
                dev_id="b7b6a803acfc0c13",
                name="fridge",
                dev_type="tablet",
                connected=False,
                paired=True,
            ),
        },
        battery_by_path={
            path_a: _battery_action(charging=False, level=-1, icon="battery-missing-symbolic"),
        },
    )

    snap = await collect_gsconnect_devices(bus=bus)

    assert snap["ok"] is True
    assert snap["available"] is True
    assert snap["count"] == 2
    assert snap["connected_count"] == 0
    assert snap["error"] is None
    # Caller-provided bus must NOT be disconnected by collect_gsconnect_devices
    assert bus.disconnected is False
    # Disconnected devices do not trigger Describe('battery') calls
    assert len(bus.calls) == 1
    assert all(d["connected"] is False and d["reachable"] is False for d in snap["devices"])
    assert all(
        d["battery_level"] is None and d["battery_charging"] is None for d in snap["devices"]
    )


@pytest.mark.asyncio
async def test_collect_gsconnect_connected_with_missing_or_unknown_battery() -> None:
    path_no_plugin = f"{GSCONNECT_OBJECT_PATH}/Device/dev_no_batt"
    path_unknown = f"{GSCONNECT_OBJECT_PATH}/Device/dev_unknown_batt"
    bus = _FakeSessionBus(
        managed_objects={
            path_no_plugin: _device_entry(
                dev_id="dev_no_batt", name="NoBatt", dev_type="phone", connected=True
            ),
            path_unknown: _device_entry(
                dev_id="dev_unknown_batt", name="UnknownBatt", dev_type="phone", connected=True
            ),
        },
        battery_by_path={
            path_unknown: _battery_action(
                charging=False, level=-1, icon="battery-missing-symbolic"
            ),
        },
        battery_errors={
            path_no_plugin: (
                "org.freedesktop.DBus.Error.InvalidArgs",
                "The named action ('battery') does not exist.",
            ),
        },
    )

    snap = await collect_gsconnect_devices(bus=bus)

    assert snap["ok"] is True
    assert snap["available"] is True
    assert snap["connected_count"] == 2
    by_id = {d["id"]: d for d in snap["devices"]}
    assert by_id["dev_no_batt"]["battery_level"] is None
    assert by_id["dev_no_batt"]["battery_charging"] is None
    assert by_id["dev_unknown_batt"]["battery_level"] is None
    assert by_id["dev_unknown_batt"]["battery_charging"] is None


@pytest.mark.asyncio
async def test_collect_gsconnect_no_paired_devices() -> None:
    bus = _FakeSessionBus(managed_objects={})
    snap = await collect_gsconnect_devices(bus=bus)

    assert snap["ok"] is True
    assert snap["available"] is True
    assert snap["count"] == 0
    assert snap["connected_count"] == 0
    assert snap["devices"] == []
    assert snap["error"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_name",
    [
        "org.freedesktop.DBus.Error.ServiceUnknown",
        "org.freedesktop.DBus.Error.NameHasNoOwner",
    ],
)
async def test_collect_gsconnect_service_absent_fails_gracefully(error_name: str) -> None:
    bus = _FakeSessionBus(
        objects_error=(error_name, f"The name {GSCONNECT_BUS_NAME} was not provided")
    )
    snap = await collect_gsconnect_devices(bus=bus)

    assert snap["ok"] is False
    assert snap["available"] is False
    assert snap["count"] == 0
    assert snap["connected_count"] == 0
    assert snap["devices"] == []
    assert error_name in str(snap["error"])


@pytest.mark.asyncio
async def test_collect_gsconnect_bus_connection_error_and_timeout() -> None:
    async def _broken_factory() -> Any:
        raise OSError("Session D-Bus socket not available")

    snap_err = await collect_gsconnect_devices(bus_factory=_broken_factory)
    assert snap_err["ok"] is False
    assert snap_err["available"] is False
    assert snap_err["devices"] == []
    assert "Session D-Bus socket not available" in str(snap_err["error"])

    slow_bus = _FakeSessionBus(delay_s=0.5)
    snap_timeout = await collect_gsconnect_devices(bus=slow_bus, timeout=0.2)
    assert snap_timeout["ok"] is False
    assert snap_timeout["available"] is False
    assert snap_timeout["devices"] == []
    assert "timed out" in str(snap_timeout["error"]).lower()


def test_parse_battery_and_managed_device_edge_cases() -> None:
    assert parse_battery_action_state(None) == (None, None)
    assert parse_battery_action_state(
        (False, "(bsii)", [Variant("(bsii)", [True, "x", 90, 10])])
    ) == (
        None,
        None,
    )
    assert parse_battery_action_state((True, "(bsii)", [])) == (None, None)
    assert parse_battery_action_state((True, "(bsii)", [(True, "x", 150, 0)])) == (100, True)
    assert parse_battery_action_state((True, "(bsii)", [(False, "x", -1, 0)])) == (None, None)

    # Explicit Reachable property overrides Connected; missing Id falls back to object path tail
    dev = parse_managed_device(
        f"{GSCONNECT_OBJECT_PATH}/Device/fallback_42",
        {
            GSCONNECT_DEVICE_INTERFACE: {
                "Connected": Variant("b", False),
                "Reachable": Variant("b", True),
                "Paired": Variant("b", False),
                "Name": Variant("s", "Nearby Phone"),
                "Type": Variant("s", "Phone"),
            }
        },
        battery_level=65,
        battery_charging=False,
    )
    assert dev is not None
    assert dev.id == "fallback_42"
    assert dev.type == "phone"
    assert dev.connected is False
    assert dev.reachable is True
    assert dev.paired is False
    assert dev.battery_level == 65
    assert dev.battery_charging is False


@pytest.mark.asyncio
async def test_check_gsconnect_setup() -> None:
    path_phone = f"{GSCONNECT_OBJECT_PATH}/Device/phone_01"
    bus = _FakeSessionBus(
        managed_objects={
            path_phone: _device_entry(
                dev_id="phone_01", name="dot", dev_type="phone", connected=True, paired=True
            )
        },
        battery_by_path={path_phone: _battery_action(charging=False, level=77)},
    )

    # Localized (German) gnome-extensions info output matching host GNOME Shell
    async def _ext_active(_uuid: str) -> tuple[int, str, str]:
        return (
            0,
            "gsconnect@andyholmes.github.io\n  Name: GSConnect\n  Version: 74\n"
            "  Eingeschaltet: Ja\n  Status: ACTIVE\n",
            "",
        )

    report = await check_gsconnect_setup(bus=bus, extension_runner=_ext_active)
    assert report["ok"] is True
    assert report["extension"]["uuid"] == GSCONNECT_EXTENSION_UUID
    assert report["extension"]["enabled"] is True
    assert report["extension"]["state"] == "ACTIVE"
    assert report["extension"]["version"] == "74"
    assert report["paired_count"] == 1
    assert report["connected_count"] == 1

    # Disabled extension fails the check even if D-Bus happens to respond
    async def _ext_disabled(_uuid: str) -> tuple[int, str, str]:
        return (0, "gsconnect@andyholmes.github.io\n  Enabled: No\n  State: DISABLED\n", "")

    report_disabled = await check_gsconnect_setup(bus=bus, extension_runner=_ext_disabled)
    assert report_disabled["ok"] is False
    assert report_disabled["extension"]["enabled"] is False

    # Missing gnome-extensions binary still succeeds if D-Bus service is reachable
    async def _ext_missing(_uuid: str) -> tuple[int, str, str]:
        return (127, "", "gnome-extensions CLI not found")

    report_no_cli = await check_gsconnect_setup(bus=bus, extension_runner=_ext_missing)
    assert report_no_cli["ok"] is True
    assert report_no_cli["extension"]["checked"] is False


def test_gsconnect_cli_entrypoint(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def _fake_check(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "extension": {"enabled": True}, "dbus": {"available": True}}

    async def _fake_collect(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"ok": False, "available": False, "devices": [], "error": "ServiceUnknown"}

    monkeypatch.setattr(gs_mod, "check_gsconnect_setup", _fake_check)
    monkeypatch.setattr(gs_mod, "collect_gsconnect_devices", _fake_collect)

    assert gsconnect_main(["--check"]) == 0
    out_check = json.loads(capsys.readouterr().out)
    assert out_check["ok"] is True

    assert gsconnect_main(["--json"]) == 1
    out_snap = json.loads(capsys.readouterr().out)
    assert out_snap["available"] is False


@pytest.mark.asyncio
async def test_desktop_bridge_get_devices_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payloads: list[dict[str, Any]] = [
        {
            "ok": True,
            "available": True,
            "service": GSCONNECT_BUS_NAME,
            "count": 1,
            "connected_count": 1,
            "devices": [
                {
                    "id": "phone_01",
                    "name": "dot",
                    "type": "phone",
                    "connected": True,
                    "reachable": True,
                    "paired": True,
                    "battery_level": 92,
                    "battery_charging": True,
                }
            ],
            "error": None,
        },
        {
            "ok": False,
            "available": False,
            "service": GSCONNECT_BUS_NAME,
            "count": 0,
            "connected_count": 0,
            "devices": [],
            "error": "GSConnect service not running on session D-Bus",
        },
    ]

    async def _fake_collect() -> dict[str, Any]:
        return payloads.pop(0)

    monkeypatch.setattr(bridge_mod, "collect_gsconnect_devices", _fake_collect)

    service = DesktopBridgeService(
        gateway_url="http://gateway",
        desktop_bridge_token="cb-tok",
        dbus_backend=cast(Any, _FakeBridgeDbus()),
        attachments_dir=tmp_path / "att",
    )
    app = create_bridge_app(service)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bridge"
    ) as client:
        r1 = await client.get("/v1/devices")
        assert r1.status_code == 200
        body1 = r1.json()
        assert body1["ok"] is True
        assert body1["available"] is True
        assert body1["devices"][0]["battery_level"] == 92

        r2 = await client.get("/v1/devices")
        assert r2.status_code == 200
        body2 = r2.json()
        assert body2["ok"] is False
        assert body2["available"] is False
        assert body2["devices"] == []


@pytest.mark.asyncio
async def test_desktop_bridge_client_get_devices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing_client = DesktopBridgeClient(tmp_path / "missing.sock")
    assert await missing_client.get_devices() is None

    seen_paths: list[str] = []

    async def _fake_get(
        self: DesktopBridgeClient, path: str, *, timeout: float = 3.0
    ) -> dict[str, Any]:
        del self, timeout
        seen_paths.append(path)
        return {"ok": True, "available": True, "devices": []}

    monkeypatch.setattr(DesktopBridgeClient, "_get", _fake_get)
    res = await missing_client.get_devices()
    assert seen_paths == ["/v1/devices"]
    assert res == {"ok": True, "available": True, "devices": []}


@pytest.mark.asyncio
async def test_gateway_devices_route_auth_and_proxy() -> None:
    class _StubDb:
        async def ping(self) -> bool:
            return True

    class _StubChannel:
        name = "signal"
        sse_connected = True

    class _StubApprovals:
        async def list_open_approvals(self) -> list[dict[str, Any]]:
            return []

    class _StubBridge:
        def __init__(self, response: dict[str, Any] | None) -> None:
            self.response = response
            self.calls = 0

        async def get_devices(self) -> dict[str, Any] | None:
            self.calls += 1
            return self.response

    device_payload = {
        "ok": True,
        "available": True,
        "service": GSCONNECT_BUS_NAME,
        "count": 1,
        "connected_count": 1,
        "devices": [
            {
                "id": "phone_01",
                "name": "dot",
                "type": "phone",
                "connected": True,
                "reachable": True,
                "paired": True,
                "battery_level": 73,
                "battery_charging": False,
            }
        ],
        "error": None,
    }

    bridge = _StubBridge(device_payload)
    routing = SimpleNamespace(desktop_bridge=bridge)
    cfg = GatewayConfig(token_admin="gw-secret")
    app = create_http_app(
        config=cfg,
        db=cast(Any, _StubDb()),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        routing=cast(Any, routing),
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway"
    ) as client:
        # Unauthenticated and wrong Bearer token rejected
        assert (await client.get("/v1/devices")).status_code == 401
        assert (
            await client.get("/v1/devices", headers={"Authorization": "Bearer wrong"})
        ).status_code == 403

        # Valid Bearer token returns GSConnect device payload
        r_ok = await client.get("/v1/devices", headers={"Authorization": "Bearer gw-secret"})
        assert r_ok.status_code == 200
        assert r_ok.json() == device_payload
        assert bridge.calls == 1

        # Bridge unavailable returns 503
        bridge.response = None
        r_down = await client.get("/v1/devices", headers={"Authorization": "Bearer gw-secret"})
        assert r_down.status_code == 503
        assert r_down.json()["ok"] is False

    # Routing unconfigured returns 503
    app_no_routing = create_http_app(
        config=cfg,
        db=cast(Any, _StubDb()),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        routing=None,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_no_routing), base_url="http://gateway"
    ) as client:
        r_no_rt = await client.get("/v1/devices", headers={"Authorization": "Bearer gw-secret"})
        assert r_no_rt.status_code == 503


@pytest.mark.asyncio
async def test_overview_exposes_host_mobile_devices(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeDb:
        async def ping(self) -> bool:
            return True

        async def list_board_cards(self, limit: int = 200) -> list[dict[str, Any]]:
            del limit
            return []

    class _FakeChannel:
        name = "signal"
        sse_connected = True

    class _FakeApprovals:
        async def list_open_approvals(self) -> list[dict[str, Any]]:
            return []

        async def list_approvals(self) -> list[dict[str, Any]]:
            return []

    class _FakeBridge:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def get_mypai_units(self) -> dict[str, Any]:
            self.calls.append("mypai_units")
            return {"ok": True, "target": "mypai.target", "services": []}

        async def get_mypai_procs(self) -> dict[str, Any]:
            self.calls.append("mypai_procs")
            return {"ok": True, "slice": "mypai.slice", "processes": [], "tree": []}

        async def get_devices(self) -> dict[str, Any]:
            self.calls.append("devices")
            return {
                "ok": True,
                "available": True,
                "service": GSCONNECT_BUS_NAME,
                "count": 1,
                "connected_count": 1,
                "devices": [
                    {
                        "id": "phone_01",
                        "name": "dot",
                        "type": "phone",
                        "connected": True,
                        "reachable": True,
                        "paired": True,
                        "battery_level": 88,
                        "battery_charging": True,
                    }
                ],
                "error": None,
            }

        async def _get(self, path: str) -> dict[str, Any]:
            self.calls.append(path)
            return {"ok": True}

    async def _fake_probe_http(_client: Any, _url: str, **_kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "status_code": 200, "latency_ms": 1, "body": {}}

    async def _fake_mesh(_cfg: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(ov_mod, "_probe_http", _fake_probe_http)
    monkeypatch.setattr(ov_mod, "_read_omp_mesh_peers", _fake_mesh)

    bridge = _FakeBridge()
    routing = SimpleNamespace(desktop_bridge=bridge)
    cfg = GatewayConfig()

    snap = await build_overview(
        config=cfg,
        db=cast(Any, _FakeDb()),
        channel=cast(Any, _FakeChannel()),
        approvals=cast(Any, _FakeApprovals()),
        routing=cast(Any, routing),
        started_at=datetime.now(timezone.utc),
        probe_external=True,
        include_host=True,
    )
    assert "devices" in bridge.calls
    md = snap["host"]["mobile_devices"]
    assert md is not None
    assert md["ok"] is True
    assert md["available"] is True
    assert md["devices"][0]["name"] == "dot"
    assert md["devices"][0]["battery_level"] == 88

    # include_host=False skips bridge calls and sets host.mobile_devices=None
    bridge.calls.clear()
    snap_no_host = await build_overview(
        config=cfg,
        db=cast(Any, _FakeDb()),
        channel=cast(Any, _FakeChannel()),
        approvals=cast(Any, _FakeApprovals()),
        routing=cast(Any, routing),
        started_at=datetime.now(timezone.utc),
        probe_external=True,
        include_host=False,
    )
    assert bridge.calls == []
    assert snap_no_host["host"]["mobile_devices"] is None


class _EventFakeSessionBus(_FakeSessionBus):
    """Extends _FakeSessionBus with signal handler registration and AddMatch/RemoveMatch."""

    def __init__(
        self,
        *,
        managed_objects: dict[str, Any] | None = None,
        battery_by_path: dict[str, Any] | None = None,
        telephony_by_path: dict[str, Any] | None = None,
        allow_match: bool = True,
    ) -> None:
        super().__init__(managed_objects=managed_objects, battery_by_path=battery_by_path)
        self.telephony_by_path = telephony_by_path or {}
        self.allow_match = allow_match
        self.handlers: list[Any] = []
        self.added_matches: list[str] = []
        self.removed_matches: list[str] = []

    def add_message_handler(self, handler: Any) -> None:
        self.handlers.append(handler)

    def remove_message_handler(self, handler: Any) -> None:
        if handler in self.handlers:
            self.handlers.remove(handler)

    def emit_signal(self, msg: Any) -> None:
        for h in list(self.handlers):
            h(msg)

    async def call(self, msg: Any) -> _FakeDbusReply:
        if msg.interface == DBUS_INTERFACE and msg.member == "AddMatch":
            self.calls.append(msg)
            if not self.allow_match:
                return _FakeDbusReply(
                    message_type=MessageType.ERROR,
                    error_name="org.freedesktop.DBus.Error.AccessDenied",
                    body=["match denied"],
                )
            self.added_matches.append(str(msg.body[0]))
            return _FakeDbusReply(body=[])

        if msg.interface == DBUS_INTERFACE and msg.member == "RemoveMatch":
            self.calls.append(msg)
            self.removed_matches.append(str(msg.body[0]))
            return _FakeDbusReply(body=[])

        if (
            msg.destination == GSCONNECT_BUS_NAME
            and msg.interface == GTK_ACTIONS_INTERFACE
            and msg.member == "Describe"
            and msg.body == ["telephony"]
        ):
            self.calls.append(msg)
            if msg.path in self.telephony_by_path:
                return _FakeDbusReply(body=[self.telephony_by_path[msg.path]])
            return _FakeDbusReply(
                message_type=MessageType.ERROR,
                error_name="org.freedesktop.DBus.Error.InvalidArgs",
                body=["no telephony action"],
            )

        return await super().call(msg)


def test_parse_telephony_state_and_summarize_mobile_presence() -> None:
    assert parse_telephony_state(None) == ("idle", None)
    assert parse_telephony_state("ringing") == ("ringing", None)
    assert parse_telephony_state("talking") == ("talking", None)
    assert parse_telephony_state("missedCall") == ("idle", None)
    assert parse_telephony_state(
        {"event": Variant("s", "talking"), "call_id": Variant("s", "c-7")}
    ) == (
        "talking",
        "c-7",
    )
    assert parse_telephony_state({"event": "idle", "call_id": "stale-1"}) == ("idle", None)
    assert parse_telephony_state((True, "(ss)", [Variant("(ss)", ["ringing", "+4912345"])])) == (
        "ringing",
        "+4912345",
    )
    assert parse_telephony_state((False, "(ss)", [Variant("(ss)", ["ringing", "+4912345"])])) == (
        "idle",
        None,
    )

    assert parse_telephony_from_interfaces(
        {
            GSCONNECT_TELEPHONY_INTERFACE: {
                "CallState": Variant("s", "talking"),
                "CallId": Variant("s", "c-9"),
            }
        }
    ) == ("talking", "c-9")

    summary = summarize_mobile_presence(
        {
            "available": True,
            "connected_count": 2,
            "devices": [
                {
                    "id": "tab1",
                    "name": "Tablet",
                    "type": "tablet",
                    "connected": True,
                    "reachable": True,
                    "paired": True,
                    "battery_level": 50,
                    "battery_charging": False,
                },
                {
                    "id": "phone1",
                    "name": "Pixel",
                    "type": "phone",
                    "connected": True,
                    "reachable": True,
                    "paired": True,
                    "battery_level": 82,
                    "battery_charging": True,
                },
            ],
        },
        telephony_by_id={"phone1": ("talking", "call-1")},
    )
    assert summary.available is True
    assert summary.lan_reachable is True
    assert summary.device_id == "phone1"
    assert summary.device_name == "Pixel"
    assert summary.battery_level == 82
    assert summary.battery_charging is True
    assert summary.phone_call_active is True
    assert summary.call_state == "talking"
    assert summary.call_id == "call-1"


@pytest.mark.asyncio
async def test_gsconnect_monitor_event_driven_signals_and_bridge_push(tmp_path: Path) -> None:
    path_phone = f"{GSCONNECT_OBJECT_PATH}/Device/phone_01"
    bus = _EventFakeSessionBus(
        managed_objects={
            path_phone: _device_entry(
                dev_id="phone_01", name="Pixel 9", dev_type="phone", connected=True
            )
        },
        battery_by_path={path_phone: _battery_action(charging=False, level=76)},
    )

    emitted: list[MobilePresenceSnapshot] = []

    async def _on_change(snap: MobilePresenceSnapshot) -> None:
        emitted.append(snap)

    monitor = GSConnectMonitor(on_changed=_on_change)
    subscribed = await monitor.start(bus=bus)
    assert subscribed is True
    assert monitor.signals_subscribed is True
    assert len(bus.added_matches) == len(GSCONNECT_MATCH_RULES)
    assert all(m.flags == MessageFlag.NO_AUTOSTART for m in bus.calls)
    assert monitor.snapshot.lan_reachable is True
    assert monitor.snapshot.battery_level == 76
    assert monitor.snapshot.phone_call_active is False

    # 1. PropertiesChanged on Telephony interface -> ringing -> talking -> idle
    bus.emit_signal(
        SimpleNamespace(
            message_type=MessageType.SIGNAL,
            interface=PROPERTIES_INTERFACE,
            member="PropertiesChanged",
            path=path_phone,
            body=[
                GSCONNECT_TELEPHONY_INTERFACE,
                {"CallState": Variant("s", "ringing"), "CallId": Variant("s", "call-42")},
                [],
            ],
        )
    )
    await asyncio.sleep(0.02)
    assert emitted[-1].phone_call_active is True
    assert emitted[-1].call_state == "ringing"
    assert emitted[-1].call_id == "call-42"

    bus.emit_signal(
        SimpleNamespace(
            message_type=MessageType.SIGNAL,
            interface=PROPERTIES_INTERFACE,
            member="PropertiesChanged",
            path=path_phone,
            body=[
                GSCONNECT_TELEPHONY_INTERFACE,
                {"CallState": Variant("s", "talking"), "CallId": Variant("s", "call-42")},
                [],
            ],
        )
    )
    await asyncio.sleep(0.02)
    assert emitted[-1].phone_call_active is True
    assert emitted[-1].call_state == "talking"

    # 2. org.gtk.Actions.Changed updates battery and ends call
    bus.emit_signal(
        SimpleNamespace(
            message_type=MessageType.SIGNAL,
            interface=GTK_ACTIONS_INTERFACE,
            member="Changed",
            path=path_phone,
            body=[
                [],
                {},
                {
                    "battery": Variant("(bsii)", [True, "battery-good-charging", 81, 1200]),
                    "telephony": Variant("s", "idle"),
                },
                {},
            ],
        )
    )
    await asyncio.sleep(0.02)
    assert emitted[-1].battery_level == 81
    assert emitted[-1].battery_charging is True
    assert emitted[-1].phone_call_active is False
    assert emitted[-1].call_state == "idle"
    assert emitted[-1].call_id is None

    # 3. muteCall action enabled/disabled reflects ringing state cleanly
    bus.emit_signal(
        SimpleNamespace(
            message_type=MessageType.SIGNAL,
            interface=GTK_ACTIONS_INTERFACE,
            member="Changed",
            path=path_phone,
            body=[[], {"muteCall": True}, {}, {}],
        )
    )
    await asyncio.sleep(0.02)
    assert emitted[-1].phone_call_active is True
    assert emitted[-1].call_state == "ringing"

    bus.emit_signal(
        SimpleNamespace(
            message_type=MessageType.SIGNAL,
            interface=GTK_ACTIONS_INTERFACE,
            member="Changed",
            path=path_phone,
            body=[[], {"muteCall": False}, {}, {}],
        )
    )
    await asyncio.sleep(0.02)
    assert emitted[-1].phone_call_active is False
    assert emitted[-1].call_state == "idle"

    # 4. NameOwnerChanged with empty new owner clears presence cleanly
    bus.emit_signal(
        SimpleNamespace(
            message_type=MessageType.SIGNAL,
            interface=DBUS_INTERFACE,
            member="NameOwnerChanged",
            path="/org/freedesktop/DBus",
            body=[GSCONNECT_BUS_NAME, ":1.55", ""],
        )
    )
    await asyncio.sleep(0.02)
    assert emitted[-1].available is False
    assert emitted[-1].lan_reachable is False

    await monitor.stop()
    assert bus.handlers == []
    assert len(bus.removed_matches) == len(GSCONNECT_MATCH_RULES)

    # 5. End-to-end DesktopBridgeService pushes mobile presence delta to POST /v1/presence/mobile
    pushed: list[tuple[str, dict[str, Any], str]] = []

    def _gw_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        pushed.append((request.url.path, body, request.headers.get("authorization", "")))
        return httpx.Response(200, json={"ok": True})

    gw_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_gw_handler), base_url="http://gateway"
    )
    bus2 = _EventFakeSessionBus(
        managed_objects={
            path_phone: _device_entry(
                dev_id="phone_01", name="Pixel 9", dev_type="phone", connected=True
            )
        },
        battery_by_path={path_phone: _battery_action(charging=True, level=90)},
    )
    mon2 = GSConnectMonitor()
    svc = DesktopBridgeService(
        gateway_url="http://gateway",
        desktop_bridge_token="bridge-cb-tok",
        dbus_backend=cast(Any, _FakeBridgeDbus()),
        gsconnect_monitor=mon2,
        http_client=gw_client,
        attachments_dir=tmp_path / "att2",
    )
    await mon2.start(bus=bus2)
    await svc._on_mobile_presence_changed(mon2.snapshot)
    assert pushed[-1][0] == "/v1/presence/mobile"
    assert pushed[-1][2] == "Bearer bridge-cb-tok"
    assert pushed[-1][1]["lan_reachable"] is True
    assert pushed[-1][1]["battery_level"] == 90
    assert pushed[-1][1]["phone_call_active"] is False

    # Trigger incoming call -> pushes immediately to /v1/presence/mobile
    bus2.emit_signal(
        SimpleNamespace(
            message_type=MessageType.SIGNAL,
            interface=PROPERTIES_INTERFACE,
            member="PropertiesChanged",
            path=path_phone,
            body=[
                GSCONNECT_TELEPHONY_INTERFACE,
                {"CallState": Variant("s", "talking"), "CallId": Variant("s", "call-88")},
                [],
            ],
        )
    )
    await asyncio.sleep(0.02)
    assert pushed[-1][0] == "/v1/presence/mobile"
    assert pushed[-1][1]["phone_call_active"] is True
    assert pushed[-1][1]["call_state"] == "talking"
    assert pushed[-1][1]["call_id"] == "call-88"

    await mon2.stop()
    await gw_client.aclose()


@pytest.mark.asyncio
async def test_gsconnect_monitor_fallback_poll_and_no_secrets_access() -> None:
    path_phone = f"{GSCONNECT_OBJECT_PATH}/Device/phone_01"
    bus = _EventFakeSessionBus(
        managed_objects={
            path_phone: _device_entry(
                dev_id="phone_01", name="Pixel", dev_type="phone", connected=True
            )
        },
        battery_by_path={path_phone: _battery_action(charging=False, level=60)},
        allow_match=False,
    )
    monitor = GSConnectMonitor(poll_interval_seconds=1.0, enable_fallback_poll=True)
    subscribed = await monitor.start(bus=bus)
    assert subscribed is False
    assert monitor.signals_subscribed is False
    assert monitor._poll_task is not None
    assert monitor.snapshot.battery_level == 60
    await monitor.stop()
    assert monitor._poll_task is None

    # Security invariant: zero org.freedesktop.secrets access in executable code of gsconnect.py
    import ast

    src = inspect.getsource(gs_mod)
    tree = ast.parse(src)
    docstring_nodes: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                docstring_nodes.add(id(node.body[0].value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in docstring_nodes:
                assert "org.freedesktop.secrets" not in node.value


@pytest.mark.asyncio
async def test_gsconnect_allowlisted_quick_actions_and_path_confinement(tmp_path: Path) -> None:
    """Verify strictly allowlisted GSConnect Quick Actions, MPRIS media_pause, and share_file confinement."""
    from dbus_fast import MessageType

    from mypai.desktop.gsconnect import (
        DBUS_INTERFACE,
        GTK_ACTIONS_INTERFACE,
        MPRIS_GSCONNECT_PREFIX,
        MPRIS_OBJECT_PATH,
        MPRIS_PLAYER_INTERFACE,
        GSConnectActionError,
        activate_gsconnect_action,
        resolve_allowed_share_file,
    )

    path_phone = f"{GSCONNECT_OBJECT_PATH}/Device/phone_01"
    path_offline = f"{GSCONNECT_OBJECT_PATH}/Device/tablet_02"
    activated: list[tuple[str, str, list[Any]]] = []
    paused_players: list[str] = []

    class _ActionBus(_EventFakeSessionBus):
        async def call(self, msg: Any) -> Any:
            if msg.interface == GTK_ACTIONS_INTERFACE and msg.member == "Activate":
                activated.append((msg.path, str(msg.body[0]), list(msg.body[1])))
                return _FakeDbusReply(message_type=MessageType.METHOD_RETURN, body=[])
            if msg.interface == DBUS_INTERFACE and msg.member == "ListNames":
                return _FakeDbusReply(
                    message_type=MessageType.METHOD_RETURN,
                    body=[
                        [
                            "org.freedesktop.DBus",
                            f"{MPRIS_GSCONNECT_PREFIX}PixelSpotify",
                            "org.mpris.MediaPlayer2.firefox.instance123",
                        ]
                    ],
                )
            if (
                msg.interface == MPRIS_PLAYER_INTERFACE
                and msg.member == "Pause"
                and msg.path == MPRIS_OBJECT_PATH
            ):
                paused_players.append(str(msg.destination))
                return _FakeDbusReply(message_type=MessageType.METHOD_RETURN, body=[])
            return await super().call(msg)

    bus = _ActionBus(
        managed_objects={
            path_phone: _device_entry(
                dev_id="phone_01", name="Pixel", dev_type="phone", connected=True
            ),
            path_offline: _device_entry(
                dev_id="tablet_02", name="Tablet", dev_type="tablet", connected=False
            ),
        },
        battery_by_path={path_phone: _battery_action(charging=False, level=80)},
    )

    # 1. ping & ring
    res_ping = await activate_gsconnect_action("phone_01", action="ping", bus=bus)
    assert res_ping["ok"] is True
    assert activated[-1][0] == path_phone
    assert activated[-1][1] == "ping"
    assert activated[-1][2][0].value == ""

    res_ring = await activate_gsconnect_action("phone_01", action="ring", bus=bus)
    assert res_ring["ok"] is True
    assert activated[-1][1] == "ring"
    assert activated[-1][2] == []

    # 2. share_url (http/https only) & share_text (<= 4096 chars)
    res_url = await activate_gsconnect_action(
        "phone_01", action="share_url", url="https://example.org/doc", bus=bus
    )
    assert res_url["ok"] is True
    assert activated[-1][1] == "shareUri"
    assert activated[-1][2][0].value == "https://example.org/doc"

    with pytest.raises(GSConnectActionError) as bad_url:
        await activate_gsconnect_action(
            "phone_01", action="share_url", url="file:///etc/passwd", bus=bus
        )
    assert bad_url.value.status_code == 400

    res_txt = await activate_gsconnect_action(
        "phone_01", action="share_text", text="Hello phone", bus=bus
    )
    assert res_txt["ok"] is True
    assert activated[-1][1] == "shareText"
    assert activated[-1][2][0].value == "Hello phone"

    with pytest.raises(GSConnectActionError) as big_txt:
        await activate_gsconnect_action("phone_01", action="share_text", text="x" * 4097, bus=bus)
    assert big_txt.value.status_code == 400

    # 3. share_file inside allowed root succeeds; outside root or symlink escape rejected (403)
    allowed_root = tmp_path / "agent-shared"
    allowed_root.mkdir()
    ok_file = allowed_root / "note.txt"
    ok_file.write_text("safe", encoding="utf-8")

    outside_file = tmp_path / "secret.txt"
    outside_file.write_text("private", encoding="utf-8")
    escape_link = allowed_root / "escape.txt"
    escape_link.symlink_to(outside_file)

    assert (
        resolve_allowed_share_file(str(ok_file), allowed_roots=[allowed_root]) == ok_file.resolve()
    )

    res_file = await activate_gsconnect_action(
        "phone_01",
        action="share_file",
        file_path=str(ok_file),
        allowed_share_roots=[allowed_root],
        bus=bus,
    )
    assert res_file["ok"] is True
    assert activated[-1][1] == "shareFile"
    assert activated[-1][2][0].value == [ok_file.resolve().as_uri(), False]

    for bad_path in (str(outside_file), str(escape_link), str(allowed_root / ".." / "secret.txt")):
        with pytest.raises(GSConnectActionError) as exc_info:
            await activate_gsconnect_action(
                "phone_01",
                action="share_file",
                file_path=bad_path,
                allowed_share_roots=[allowed_root],
                bus=bus,
            )
        assert exc_info.value.status_code == 403

    # 4. media_pause pauses ONLY GSConnect MPRIS players (never Firefox/host browsers)
    res_pause = await activate_gsconnect_action("phone_01", action="media_pause", bus=bus)
    assert res_pause["ok"] is True
    assert paused_players == [f"{MPRIS_GSCONNECT_PREFIX}PixelSpotify"]

    # Broadcast media_pause with device_id="all" works too
    paused_players.clear()
    res_pause_all = await activate_gsconnect_action("all", action="media_pause", bus=bus)
    assert res_pause_all["ok"] is True
    assert paused_players == [f"{MPRIS_GSCONNECT_PREFIX}PixelSpotify"]

    # 5. Disallowed actions, unknown devices, disconnected devices fail cleanly
    with pytest.raises(GSConnectActionError) as bad_act:
        await activate_gsconnect_action("phone_01", action="runCommand", bus=bus)
    assert bad_act.value.status_code == 400

    with pytest.raises(GSConnectActionError) as unknown_dev:
        await activate_gsconnect_action("nonexistent", action="ping", bus=bus)
    assert unknown_dev.value.status_code == 404

    with pytest.raises(GSConnectActionError) as offline_dev:
        await activate_gsconnect_action("tablet_02", action="ping", bus=bus)
    assert offline_dev.value.status_code == 409


@pytest.mark.asyncio
async def test_gsconnect_connected_idle_never_false_in_call_vs_real_telephony() -> None:
    """Phase 18 regression: connected/active idle phone payloads never trigger false IN CALL."""
    # 1. _TALKING_STATES strictly excludes generic device 'connected' and 'active' tokens
    assert "connected" not in gs_mod._TALKING_STATES
    assert "active" not in gs_mod._TALKING_STATES
    assert gs_mod._TALKING_STATES == frozenset(
        {"talking", "answered", "in_call", "in-call", "incall", "offhook"}
    )

    # 2. Connected-idle payloads, bare booleans, and generic active/connected dicts stay 'idle'
    idle_payloads: list[Any] = [
        True,
        False,
        "connected",
        "active",
        "Connected",
        "ACTIVE",
        "idle",
        "missedCall",
        {"connected": True, "active": True},
        {"Connected": Variant("b", True), "Active": Variant("b", True)},
        {"active": True, "call_id": "stale"},
        {"state": "connected", "enabled": True},
        {"State": Variant("s", "active")},
        {"call_state": "connected"},
        {"telephony_event": "active"},
        (True, "b", [Variant("b", True)]),
        (True, "(ss)", [Variant("(ss)", ["connected", "phone"])]),
        (True, "(ss)", [Variant("(ss)", ["active", "phone"])]),
        (True,),
        (True, "connected", "c-1"),
        (True, "idle", "c-2"),
    ]
    for payload in idle_payloads:
        assert parse_telephony_state(payload) == ("idle", None), f"False IN CALL for {payload!r}"

    # 3. Device interface properties with Connected/Active/Reachable stay idle
    assert parse_telephony_from_interfaces(
        {
            GSCONNECT_DEVICE_INTERFACE: {
                "Connected": Variant("b", True),
                "Active": Variant("b", True),
                "Reachable": Variant("b", True),
                "Paired": Variant("b", True),
            }
        }
    ) == ("idle", None)

    # 4. Explicit call-event keys & tokens still detect ringing and talking accurately
    assert parse_telephony_state("ringing") == ("ringing", None)
    assert parse_telephony_state("incoming") == ("ringing", None)
    assert parse_telephony_state("talking") == ("talking", None)
    assert parse_telephony_state("answered") == ("talking", None)
    assert parse_telephony_state("in_call") == ("talking", None)
    assert parse_telephony_state("in-call") == ("talking", None)
    assert parse_telephony_state("offhook") == ("talking", None)
    assert parse_telephony_state({"call_state": "ringing", "call_id": "c-1"}) == ("ringing", "c-1")
    assert parse_telephony_state({"telephony_event": "talking", "number": "+49123"}) == (
        "talking",
        "+49123",
    )
    assert parse_telephony_state({"talking": True, "call_id": "c-2"}) == ("talking", "c-2")
    assert parse_telephony_state({"ringing": True, "call_id": "c-3"}) == ("ringing", "c-3")
    assert parse_telephony_state({"in_call": True}) == ("talking", None)
    assert parse_telephony_state({"phone_call_active": True, "call_id": "c-4"}) == (
        "talking",
        "c-4",
    )
    assert parse_telephony_state((True, "talking", "c-5")) == ("talking", "c-5")

    # 5. End-to-end GSConnectMonitor with a connected idle phone returning bare bool Describe('telephony')
    path_phone = f"{GSCONNECT_OBJECT_PATH}/Device/phone_idle"
    bus = _EventFakeSessionBus(
        managed_objects={
            path_phone: _device_entry(
                dev_id="phone_idle", name="Pixel 9", dev_type="phone", connected=True
            )
        },
        battery_by_path={path_phone: _battery_action(charging=False, level=88)},
        telephony_by_path={
            path_phone: (True, "b", [Variant("b", True)]),
        },
    )
    monitor = GSConnectMonitor()
    await monitor.start(bus=bus)
    assert monitor.snapshot.available is True
    assert monitor.snapshot.lan_reachable is True
    assert monitor.snapshot.phone_call_active is False
    assert monitor.snapshot.call_state == "idle"
    assert monitor.snapshot.call_id is None

    # Generic Active/Connected signal on Telephony interface stays idle
    bus.emit_signal(
        SimpleNamespace(
            message_type=MessageType.SIGNAL,
            interface=PROPERTIES_INTERFACE,
            member="PropertiesChanged",
            path=path_phone,
            body=[
                GSCONNECT_TELEPHONY_INTERFACE,
                {"Active": Variant("b", True), "Connected": Variant("b", True)},
                [],
            ],
        )
    )
    await asyncio.sleep(0.02)
    assert monitor.snapshot.phone_call_active is False
    assert monitor.snapshot.call_state == "idle"

    # Real ringing -> talking -> idle transitions work cleanly
    bus.emit_signal(
        SimpleNamespace(
            message_type=MessageType.SIGNAL,
            interface=PROPERTIES_INTERFACE,
            member="PropertiesChanged",
            path=path_phone,
            body=[
                GSCONNECT_TELEPHONY_INTERFACE,
                {"CallState": Variant("s", "ringing"), "CallId": Variant("s", "real-call-1")},
                [],
            ],
        )
    )
    await asyncio.sleep(0.02)
    assert monitor.snapshot.phone_call_active is True
    assert monitor.snapshot.call_state == "ringing"
    assert monitor.snapshot.call_id == "real-call-1"

    bus.emit_signal(
        SimpleNamespace(
            message_type=MessageType.SIGNAL,
            interface=PROPERTIES_INTERFACE,
            member="PropertiesChanged",
            path=path_phone,
            body=[
                GSCONNECT_TELEPHONY_INTERFACE,
                {"CallState": Variant("s", "talking"), "CallId": Variant("s", "real-call-1")},
                [],
            ],
        )
    )
    await asyncio.sleep(0.02)
    assert monitor.snapshot.phone_call_active is True
    assert monitor.snapshot.call_state == "talking"

    await monitor.stop()


@pytest.mark.asyncio
async def test_gsconnect_in_call_cancel_disconnect_authoritative_idle_and_mutecall_removal() -> (
    None
):
    """Phase 21 GSConnect IN CALL regression: isCancel, end states, disconnect, and stale clear."""
    # 1. KDE Connect / GSConnect isCancel=True packets and call-end tokens ALWAYS clear to idle
    for end_payload in (
        {"event": "ringing", "isCancel": True, "call_id": "c-1"},
        {"event": "talking", "isCancel": Variant("b", True), "call_id": "c-1"},
        {"CallState": "talking", "is_cancel": True},
        {"event": "missedCall", "call_id": "c-2"},
        {"event": "disconnected"},
        {"event": "ended"},
        {"event": "hangup"},
        {"event": "rejected"},
        {"event": "declined"},
        {"event": "cancelled"},
    ):
        assert parse_telephony_state(end_payload) == ("idle", None), (
            f"Expected idle for {end_payload!r}"
        )

    # 2. Disconnected devices NEVER report active call in summarize_mobile_presence or collect_gsconnect_devices
    path_phone = f"{GSCONNECT_OBJECT_PATH}/Device/phone_drop"
    disconnected_snap = summarize_mobile_presence(
        {
            "available": True,
            "connected_count": 0,
            "devices": [
                {
                    "id": "phone_drop",
                    "name": "Pixel 9",
                    "type": "phone",
                    "connected": False,
                    "reachable": False,
                    "paired": True,
                    "call_state": "talking",
                    "call_id": "stale-call",
                }
            ],
        },
        telephony_by_id={"phone_drop": ("talking", "stale-call")},
    )
    assert disconnected_snap.phone_call_active is False
    assert disconnected_snap.call_state == "idle"
    assert disconnected_snap.call_id is None

    bus_offline = _EventFakeSessionBus(
        managed_objects={
            path_phone: {
                **_device_entry(
                    dev_id="phone_drop", name="Pixel 9", dev_type="phone", connected=False
                ),
                GSCONNECT_TELEPHONY_INTERFACE: {
                    "CallState": Variant("s", "talking"),
                    "CallId": Variant("s", "stale-2"),
                },
            }
        }
    )
    collected = await collect_gsconnect_devices(bus=bus_offline, include_telephony=True)
    assert collected["devices"][0]["phone_call_active"] is False
    assert collected["devices"][0]["call_state"] == "idle"

    # 3. Authoritative Describe('telephony')='idle' clears stale call state on monitor.refresh()
    bus = _EventFakeSessionBus(
        managed_objects={
            path_phone: _device_entry(
                dev_id="phone_drop", name="Pixel 9", dev_type="phone", connected=True
            )
        },
        battery_by_path={path_phone: _battery_action(charging=False, level=80)},
        telephony_by_path={path_phone: (True, "s", [Variant("s", "idle")])},
    )
    monitor = GSConnectMonitor()
    await monitor.start(bus=bus)

    # Start talking via signal
    bus.emit_signal(
        SimpleNamespace(
            message_type=MessageType.SIGNAL,
            interface=PROPERTIES_INTERFACE,
            member="PropertiesChanged",
            path=path_phone,
            body=[
                GSCONNECT_TELEPHONY_INTERFACE,
                {"CallState": Variant("s", "talking"), "CallId": Variant("s", "call-99")},
                [],
            ],
        )
    )
    await asyncio.sleep(0.02)
    assert monitor.snapshot.phone_call_active is True
    assert monitor.snapshot.call_state == "talking"

    # Authoritative refresh() reporting idle MUST clear stale talking state
    await monitor.refresh()
    assert monitor.snapshot.phone_call_active is False
    assert monitor.snapshot.call_state == "idle"
    assert monitor.snapshot.call_id is None

    # 4. isCancel signal clears active talking state cleanly
    bus.emit_signal(
        SimpleNamespace(
            message_type=MessageType.SIGNAL,
            interface=PROPERTIES_INTERFACE,
            member="PropertiesChanged",
            path=path_phone,
            body=[
                GSCONNECT_TELEPHONY_INTERFACE,
                {"event": Variant("s", "talking"), "call_id": Variant("s", "call-100")},
                [],
            ],
        )
    )
    await asyncio.sleep(0.02)
    assert monitor.snapshot.phone_call_active is True

    bus.emit_signal(
        SimpleNamespace(
            message_type=MessageType.SIGNAL,
            interface=PROPERTIES_INTERFACE,
            member="PropertiesChanged",
            path=path_phone,
            body=[
                GSCONNECT_TELEPHONY_INTERFACE,
                {
                    "event": Variant("s", "talking"),
                    "isCancel": Variant("b", True),
                    "call_id": Variant("s", "call-100"),
                },
                [],
            ],
        )
    )
    await asyncio.sleep(0.02)
    assert monitor.snapshot.phone_call_active is False
    assert monitor.snapshot.call_state == "idle"

    # 5. muteCall action removal & invalidated CallState property both clear stale call state
    bus.emit_signal(
        SimpleNamespace(
            message_type=MessageType.SIGNAL,
            interface=GTK_ACTIONS_INTERFACE,
            member="Changed",
            path=path_phone,
            body=[[], {"muteCall": True}, {}, {}],
        )
    )
    await asyncio.sleep(0.02)
    assert monitor.snapshot.phone_call_active is True
    assert monitor.snapshot.call_state == "ringing"

    bus.emit_signal(
        SimpleNamespace(
            message_type=MessageType.SIGNAL,
            interface=GTK_ACTIONS_INTERFACE,
            member="Changed",
            path=path_phone,
            body=[["muteCall"], {}, {}, {}],
        )
    )
    await asyncio.sleep(0.02)
    assert monitor.snapshot.phone_call_active is False
    assert monitor.snapshot.call_state == "idle"

    # Invalidated CallState on PropertiesChanged clears active call
    bus.emit_signal(
        SimpleNamespace(
            message_type=MessageType.SIGNAL,
            interface=PROPERTIES_INTERFACE,
            member="PropertiesChanged",
            path=path_phone,
            body=[GSCONNECT_TELEPHONY_INTERFACE, {"CallState": Variant("s", "talking")}, []],
        )
    )
    await asyncio.sleep(0.02)
    assert monitor.snapshot.phone_call_active is True

    bus.emit_signal(
        SimpleNamespace(
            message_type=MessageType.SIGNAL,
            interface=PROPERTIES_INTERFACE,
            member="PropertiesChanged",
            path=path_phone,
            body=[GSCONNECT_TELEPHONY_INTERFACE, {}, ["CallState"]],
        )
    )
    await asyncio.sleep(0.02)
    assert monitor.snapshot.phone_call_active is False
    assert monitor.snapshot.call_state == "idle"

    # Device disconnect clears active call immediately
    bus.emit_signal(
        SimpleNamespace(
            message_type=MessageType.SIGNAL,
            interface=PROPERTIES_INTERFACE,
            member="PropertiesChanged",
            path=path_phone,
            body=[GSCONNECT_TELEPHONY_INTERFACE, {"CallState": Variant("s", "talking")}, []],
        )
    )
    await asyncio.sleep(0.02)
    assert monitor.snapshot.phone_call_active is True

    bus.emit_signal(
        SimpleNamespace(
            message_type=MessageType.SIGNAL,
            interface=PROPERTIES_INTERFACE,
            member="PropertiesChanged",
            path=path_phone,
            body=[GSCONNECT_DEVICE_INTERFACE, {"Connected": Variant("b", False)}, []],
        )
    )
    await asyncio.sleep(0.02)
    assert monitor.snapshot.phone_call_active is False
    assert monitor.snapshot.call_state == "idle"
    await monitor.stop()
