"""Offline unit tests for GSConnect D-Bus collector, bridge /v1/devices, and Gateway wiring."""

from __future__ import annotations

import asyncio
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
    GSCONNECT_BUS_NAME,
    GSCONNECT_DEVICE_INTERFACE,
    GSCONNECT_EXTENSION_UUID,
    GSCONNECT_OBJECT_PATH,
    GTK_ACTIONS_INTERFACE,
    OBJECT_MANAGER_INTERFACE,
    check_gsconnect_setup,
    collect_gsconnect_devices,
    parse_battery_action_state,
    parse_managed_device,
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
        callback_token="cb-tok",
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
    cfg = GatewayConfig(bearer_token="gw-secret")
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
