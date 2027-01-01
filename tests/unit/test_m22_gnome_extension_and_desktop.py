"""Milestone 22 Wave 2 Track A tests: unified mypai@mypai GNOME 51 extension, host reclaimable metrics, 7 locked hotkeys, pre-bound UDS bridge & Half/Full dropdown."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import shutil
import stat
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from dbus_fast._private.marshaller import Marshaller
from dbus_fast.service import ServiceInterface

from mypai.desktop import bridge as bridge_mod
from mypai.desktop import dropdown as dd_mod
from mypai.desktop.bridge import (
    ALLOWED_DBUS_INDICATOR_KEYS,
    BRIDGE_DBUS_NAME,
    BRIDGE_DBUS_PATH,
    DesktopBridgeService,
    bind_unix_socket,
    compute_top_bar_led_state,
    create_bridge_app,
)
from mypai.desktop.dictation import (
    DictationTranscriptionClient,
    MediaMuteController,
    PipeWireAudioRecorder,
    SandboxForbiddenError,
)
from mypai.desktop.dropdown import (
    DropdownController,
    DropdownError,
    build_geometry_mode_dispatch_js,
    compute_dropdown_geometry,
    normalize_geometry_mode,
)
from mypai.desktop.gsconnect import GSConnectMonitor
from mypai.desktop.inspector import (
    classify_remaining_percent,
    collect_cpu_metrics,
    collect_gpu_remaining_metrics,
    collect_host_metrics,
    collect_net_disk_rates,
    collect_reclaimable_memory,
)
from mypai.desktop.voice_note import (
    DesktopVoiceNoteController,
    format_voice_note_receipt,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
EXT_DIR = REPO_ROOT / "desktop" / "gnome-extension" / "mypai@mypai"
SCHEMA_PATH = EXT_DIR / "schemas" / "org.gnome.shell.extensions.mypai.gschema.xml"


def test_mandatory_legacy_deletions_complete() -> None:
    assert not (REPO_ROOT / "src" / "mypai" / "desktop" / "tray.py").exists()
    assert not (REPO_ROOT / "desktop" / "gnome-extension" / "mypai-dropdown@mypai").exists()
    bridge_src = inspect.getsource(bridge_mod)
    assert "StatusNotifierTray" not in bridge_src
    assert "_chmod_when_ready" not in bridge_src
    assert "mypai.desktop.tray" not in bridge_src


def test_mypai_gschema_defaults_enums_and_7_keybindings() -> None:
    assert SCHEMA_PATH.is_file()
    compiler = shutil.which("glib-compile-schemas")
    assert compiler is not None
    proc = subprocess.run(
        [compiler, "--strict", "--dry-run", str(SCHEMA_PATH.parent)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    tree = ET.parse(SCHEMA_PATH)
    root = tree.getroot()
    enums = {
        e.attrib["id"]: [v.attrib["nick"] for v in e.findall("value")] for e in root.findall("enum")
    }
    assert enums["org.gnome.shell.extensions.mypai.PanelPosition"] == ["left", "center", "right"]
    assert enums["org.gnome.shell.extensions.mypai.ConsoleMode"] == ["half", "full"]
    assert enums["org.gnome.shell.extensions.mypai.HalfConsolePosition"] == [
        "left",
        "center",
        "right",
    ]

    schema = root.find("schema")
    assert schema is not None
    assert schema.attrib["id"] == "org.gnome.shell.extensions.mypai"
    keys = {k.attrib["name"]: (k.findtext("default") or "").strip() for k in schema.findall("key")}
    assert keys["show-myinfo"] == "true"
    assert keys["myinfo-position"] == "'left'"
    assert keys["show-net-disk"] == "true"
    assert keys["hide-activities-button"] == "true"
    assert keys["mypai-position"] == "'right'"
    assert keys["default-console-mode"] == "'half'"
    assert keys["half-console-position"] == "'right'"

    assert keys["keybinding-console-toggle"] == "['<Super>greater', '<Super><Shift>less']"
    assert keys["keybinding-inbox-dropdown"] == "['<Super><Shift>a']"
    assert keys["keybinding-console-half-full"] == "['<Super><Shift>y']"
    assert keys["keybinding-capture-screen"] == "['<Super><Shift>s']"
    assert keys["keybinding-dictation"] == "['<Control><Alt>space']"
    assert keys["keybinding-voice-note"] == "['<Super><Shift>e']"
    assert keys["keybinding-voice-live"] == "['<Super><Shift>c']"


def test_mypai_extension_activities_restore_lock_pause_and_prefs() -> None:
    ext_js = (EXT_DIR / "runtime.js").read_text(encoding="utf-8")
    prefs_js = (EXT_DIR / "prefs.js").read_text(encoding="utf-8")

    # Activities hide + clean restore on toggle off and disable()
    assert "_applyActivitiesButtonVisibility()" in ext_js
    assert "_restoreActivitiesButton()" in ext_js
    assert "Main.panel?.statusArea?.activities" in ext_js

    # Active-only myinfo sampling pauses on screen lock and cleans up in disable()
    assert "Main.sessionMode.connect('updated'" in ext_js
    assert "Main.sessionMode?.isLocked" in ext_js
    assert "_stopMyinfoTimer()" in ext_js

    # Native Shell D-Bus geometry methods
    for method_name in ("ToggleHalfFull", "SetGeometryMode", "ToggleConsole", "FocusConsole"):
        assert method_name in ext_js

    # Adw/Gtk4 prefs exposes all required GSettings keys
    for key in (
        "hide-activities-button",
        "show-myinfo",
        "myinfo-position",
        "show-net-disk",
        "mypai-position",
        "default-console-mode",
        "half-console-position",
    ):
        assert key in prefs_js


def test_inspector_reclaimable_ram_gpu_remaining_and_net_disk_rates(tmp_path: Path) -> None:
    # 1. Inverse remaining-% color ramp
    assert classify_remaining_percent(None) == "neutral"
    assert classify_remaining_percent(65.0) == "calm"
    assert classify_remaining_percent(30.1) == "calm"
    assert classify_remaining_percent(30.0) == "amber"
    assert classify_remaining_percent(15.0) == "amber"
    assert classify_remaining_percent(10.0) == "rose"
    assert classify_remaining_percent(2.5) == "rose"

    proc_root = tmp_path / "proc"
    (proc_root / "net").mkdir(parents=True)
    zfs_dir = proc_root / "spl" / "kstat" / "zfs"
    zfs_dir.mkdir(parents=True)
    hwmon_root = tmp_path / "hwmon"
    drm_root = tmp_path / "drm"

    # 64 GiB total, 16 GiB MemAvailable, ZFS ARC size=20 GiB c_min=4 GiB -> +16 GiB reclaimable -> 32 GiB (50% calm)
    gib = 1024**3
    (proc_root / "meminfo").write_text(
        f"MemTotal:       {64 * 1024 * 1024} kB\n"
        f"MemFree:        {4 * 1024 * 1024} kB\n"
        f"MemAvailable:   {16 * 1024 * 1024} kB\n",
        encoding="utf-8",
    )
    (zfs_dir / "arcstats").write_text(
        f"name type data\nsize 4 {20 * gib}\nc_min 4 {4 * gib}\n",
        encoding="utf-8",
    )

    ram_zfs = collect_reclaimable_memory(proc_root=proc_root)
    assert ram_zfs["zfs_present"] is True
    assert ram_zfs["zfs_arc_reclaimable_bytes"] == 16 * gib
    assert ram_zfs["reclaimable_free_gib"] == 32.0
    assert ram_zfs["remaining_pct"] == 50.0
    assert ram_zfs["color_class"] == "calm"

    # Fail-soft when ZFS arcstats is absent -> 16/64 = 25% amber
    (zfs_dir / "arcstats").unlink()
    ram_no_zfs = collect_reclaimable_memory(proc_root=proc_root)
    assert ram_no_zfs["zfs_present"] is False
    assert ram_no_zfs["zfs_arc_reclaimable_bytes"] == 0
    assert ram_no_zfs["reclaimable_free_gib"] == 16.0
    assert ram_no_zfs["remaining_pct"] == 25.0
    assert ram_no_zfs["color_class"] == "amber"

    # 2. CPU delta % and hwmon k10temp Tctl
    k10 = hwmon_root / "hwmon1"
    k10.mkdir(parents=True)
    (k10 / "name").write_text("k10temp\n", encoding="utf-8")
    (k10 / "temp1_label").write_text("Tctl\n", encoding="utf-8")
    (k10 / "temp1_input").write_text("58500\n", encoding="utf-8")

    cpu_cache: dict[str, tuple[int, int]] = {}
    (proc_root / "stat").write_text("cpu  100 0 50 850 0 0 0 0 0 0\n", encoding="utf-8")
    c1 = collect_cpu_metrics(proc_root=proc_root, hwmon_root=hwmon_root, sample_cache=cpu_cache)
    assert c1["cpu_percent"] is None
    assert c1["temp_c"] == 58.5

    (proc_root / "stat").write_text("cpu  140 0 60 900 0 0 0 0 0 0\n", encoding="utf-8")
    c2 = collect_cpu_metrics(proc_root=proc_root, hwmon_root=hwmon_root, sample_cache=cpu_cache)
    # delta total=100, delta idle=50 -> 50.0%
    assert c2["cpu_percent"] == 50.0
    assert c2["temp_c"] == 58.5

    # 3. iGPU (amber 25% left) & dGPU (rose 8.3% left)
    dgpu = drm_root / "card1" / "device"
    (dgpu / "hwmon" / "hwmon2").mkdir(parents=True)
    (dgpu / "vendor").write_text("0x1002\n", encoding="utf-8")
    (dgpu / "device").write_text("0x744c\n", encoding="utf-8")
    (dgpu / "mem_info_vram_total").write_text(f"{24 * gib}\n", encoding="utf-8")
    (dgpu / "mem_info_vram_used").write_text(f"{22 * gib}\n", encoding="utf-8")
    (dgpu / "gpu_busy_percent").write_text("88\n", encoding="utf-8")
    (dgpu / "hwmon" / "hwmon2" / "temp1_label").write_text("edge\n", encoding="utf-8")
    (dgpu / "hwmon" / "hwmon2" / "temp1_input").write_text("68000\n", encoding="utf-8")

    igpu = drm_root / "card2" / "device"
    (igpu / "hwmon" / "hwmon3").mkdir(parents=True)
    (igpu / "vendor").write_text("0x1002\n", encoding="utf-8")
    (igpu / "device").write_text("0x164e\n", encoding="utf-8")
    (igpu / "mem_info_vram_total").write_text(f"{8 * gib}\n", encoding="utf-8")
    (igpu / "mem_info_vram_used").write_text(f"{6 * gib}\n", encoding="utf-8")
    (igpu / "gpu_busy_percent").write_text("12\n", encoding="utf-8")
    (igpu / "hwmon" / "hwmon3" / "temp1_label").write_text("edge\n", encoding="utf-8")
    (igpu / "hwmon" / "hwmon3" / "temp1_input").write_text("41000\n", encoding="utf-8")

    gpu_rem = collect_gpu_remaining_metrics(drm_root=drm_root)
    assert gpu_rem["dgpu"]["remaining_gib"] == 2.0
    assert gpu_rem["dgpu"]["color_class"] == "rose"
    assert gpu_rem["dgpu"]["temp_c"] == 68.0
    assert gpu_rem["igpu"]["remaining_gib"] == 2.0
    assert gpu_rem["igpu"]["remaining_pct"] == 25.0
    assert gpu_rem["igpu"]["color_class"] == "amber"

    # 4. Net & Disk delta rates (skipping lo, docker0, partitions like nvme0n1p1)
    io_cache: dict[str, tuple[float, int, int]] = {}
    (proc_root / "net" / "dev").write_text(
        "Inter-|   Receive | Transmit\n"
        " lo: 999999 0 0 0 0 0 0 0 999999 0 0 0 0 0 0 0\n"
        " docker0: 888888 0 0 0 0 0 0 0 888888 0 0 0 0 0 0 0\n"
        " enp4s0: 10000 0 0 0 0 0 0 0 5000 0 0 0 0 0 0 0\n",
        encoding="utf-8",
    )
    (proc_root / "diskstats").write_text(
        " 259 0 nvme0n1 0 0 100 0 0 0 200 0 0 0 0\n"
        " 259 1 nvme0n1p1 0 0 99999 0 0 0 99999 0 0 0 0\n",
        encoding="utf-8",
    )
    io1 = collect_net_disk_rates(proc_root=proc_root, now=100.0, sample_cache=io_cache)
    assert io1["net_rx_bps"] == 0.0
    assert io1["disk_read_bps"] == 0.0

    (proc_root / "net" / "dev").write_text(
        "Inter-|   Receive | Transmit\n"
        " lo: 9999999 0 0 0 0 0 0 0 9999999 0 0 0 0 0 0 0\n"
        " enp4s0: 30000 0 0 0 0 0 0 0 9000 0 0 0 0 0 0 0\n",
        encoding="utf-8",
    )
    (proc_root / "diskstats").write_text(
        " 259 0 nvme0n1 0 0 120 0 0 0 240 0 0 0 0\n"
        " 259 1 nvme0n1p1 0 0 199999 0 0 0 199999 0 0 0 0\n",
        encoding="utf-8",
    )
    io2 = collect_net_disk_rates(proc_root=proc_root, now=102.0, sample_cache=io_cache)
    assert io2["net_rx_bps"] == 10000.0
    assert io2["net_tx_bps"] == 2000.0
    # 20 sectors * 512 / 2s = 5120 B/s read; 40 sectors * 512 / 2s = 10240 B/s write
    assert io2["disk_read_bps"] == 5120.0
    assert io2["disk_write_bps"] == 10240.0

    full = collect_host_metrics(
        proc_root=proc_root,
        drm_root=drm_root,
        hwmon_root=hwmon_root,
        now=104.0,
        cpu_sample_cache=cpu_cache,
        io_sample_cache=io_cache,
    )
    assert full["ok"] is True
    assert full["ram"]["reclaimable_free_gib"] == 16.0
    assert full["dgpu"]["color_class"] == "rose"


def test_dropdown_half_full_geometry_modes_dbus_and_cli() -> None:
    assert normalize_geometry_mode(None) == "half"
    assert normalize_geometry_mode("FULL") == "full"
    assert normalize_geometry_mode("invalid") == "half"

    # Right-docked 50% Half-GUI geometry
    half = compute_dropdown_geometry(0, 0, 2560, 1440, panel_height=32, geometry_mode="half")
    assert half.x == 1280
    assert half.y == 32
    assert half.width == 1280
    assert half.height == 1408
    assert half.geometry_mode == "half"

    # Full-GUI 100% geometry
    full = compute_dropdown_geometry(0, 0, 2560, 1440, panel_height=32, geometry_mode="full")
    assert full.x == 0
    assert full.width == 2560
    assert full.geometry_mode == "full"

    modes_seen: list[str] = []
    ctrl = DropdownController(
        gateway_url="http://127.0.0.1:22085",
        token="tok",
        on_geometry_mode_changed=modes_seen.append,
    )
    assert ctrl.geometry_mode == "half"
    assert ctrl.get_dbus_property("GeometryMode") == "half"
    assert ctrl.dispatch_dbus_method("ToggleHalfFull") == "full"
    assert ctrl.geometry_mode == "full"
    assert ctrl.dispatch_dbus_method("SetGeometryMode", ("half",)) == "half"
    assert ctrl.dispatch_dbus_method("FocusConsole", ("host",)) is True
    assert ctrl.focus_target == "host"
    assert modes_seen == ["full", "half"]

    with pytest.raises(DropdownError):
        ctrl.set_geometry_mode("quarter")

    js = build_geometry_mode_dispatch_js("full")
    assert "mypai:geometry-mode" in js
    assert '"full"' in js

    parser = dd_mod.build_arg_parser()
    assert parser.parse_args(["--toggle-mode"]).toggle_mode is True
    assert parser.parse_args(["--mode", "full"]).mode == "full"
    ctrl.close()


def test_bridge_prebind_uds_socket_chmod_0600_before_serve(tmp_path: Path) -> None:
    sock_path = tmp_path / "rt" / "desktop-bridge.sock"
    sock = bind_unix_socket(sock_path, mode=0o600)
    try:
        assert sock_path.exists()
        st = os.lstat(sock_path)
        assert stat.S_ISSOCK(st.st_mode)
        assert stat.S_IMODE(st.st_mode) == 0o600
        assert stat.S_IMODE(os.stat(sock_path.parent).st_mode) == 0o700
    finally:
        sock.close()


@pytest.mark.asyncio
async def test_bridge_dbus_telemetry_phone_call_signal_and_force_opened_attachment_cleanup(
    tmp_path: Path,
) -> None:
    mobile_pushes: list[dict[str, Any]] = []

    def _gw_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/presence/mobile":
            mobile_pushes.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True})
        if request.url.path == "/v1/attachments/AT-close1":
            return httpx.Response(
                200,
                content=b"PDF-DATA",
                headers={
                    "content-type": "application/pdf",
                    "content-disposition": 'attachment; filename="report.pdf"',
                },
            )
        return httpx.Response(200, json={"ok": True})

    gw_client = httpx.AsyncClient(transport=httpx.MockTransport(_gw_handler), base_url="http://gw")

    class _ExportBus:
        def __init__(self) -> None:
            self.exported: dict[str, Any] = {}
            self.requested: list[str] = []

        def export(self, path: str, iface: Any) -> None:
            self.exported[path] = iface

        def unexport(self, path: str, iface: Any = None) -> None:
            del iface
            self.exported.pop(path, None)

        async def request_name(self, name: str) -> int:
            self.requested.append(name)
            return 1

        async def release_name(self, name: str) -> int:
            del name
            return 1

    class _StubDbus:
        def __init__(self, bus: Any) -> None:
            self.bus = bus
            self.connected = True
            self._nid = 0
            self.closed: list[int] = []

        def set_callbacks(self, **_kw: Any) -> None:
            return None

        async def connect(self) -> bool:
            return True

        async def disconnect(self) -> None:
            self.connected = False

        async def refresh_presence(self) -> Any:
            return bridge_mod.DesktopPresenceSnapshot(connected=True, active=True)

        async def notify(self, **_kw: Any) -> int:
            self._nid += 1
            return self._nid

        async def close_notification(self, nid: int) -> None:
            self.closed.append(nid)

    export_bus = _ExportBus()
    dbus = _StubDbus(export_bus)
    dd_calls: list[tuple[str, str]] = []

    async def _fake_dd(method: str, arg: str) -> dict[str, Any]:
        dd_calls.append((method, arg))
        return {"ok": True}

    svc = DesktopBridgeService(
        gateway_url="http://gw",
        desktop_bridge_token="bridge-tok",
        dbus_backend=cast(Any, dbus),
        gsconnect_monitor=GSConnectMonitor(enable_fallback_poll=False),
        dropdown_caller=_fake_dd,
        http_client=gw_client,
        attachments_dir=tmp_path / "att",
        enable_shortcuts=False,
        presence_refresh_interval_seconds=0.0,
    )
    await svc.start()

    assert BRIDGE_DBUS_PATH in export_bus.exported
    assert BRIDGE_DBUS_NAME in export_bus.requested
    iface = export_bus.exported[BRIDGE_DBUS_PATH]

    # 1. Update live tok/s and active_agents -> exposed over D-Bus & marshals cleanly
    svc.update_indicator_state(ap_count=3, ak_count=2, tok_per_sec=94.2, active_agents=2)
    assert iface.TokPerSec == 94.2
    assert iface.ActiveAgents == 2
    assert iface.ApCount == 3
    assert iface.AkCount == 2

    methods = {m.name: m for m in ServiceInterface._get_methods(iface)}
    state_variants = methods["GetIndicatorState"].fn(iface)
    assert len(Marshaller("a{sv}", [state_variants]).marshall()) > 0
    assert set(state_variants.keys()).issubset(ALLOWED_DBUS_INDICATOR_KEYS)
    assert state_variants["tok_per_sec"].value == 94.2
    assert state_variants["active_agents"].value == 2

    # 2. D-Bus ToggleHalfFull, SetGeometryMode, ToggleConsole, FocusConsole
    assert methods["ToggleHalfFull"].fn(iface) is True
    assert methods["SetGeometryMode"].fn(iface, "full") is True
    assert methods["SetGeometryMode"].fn(iface, "invalid") is False
    assert methods["ToggleConsole"].fn(iface) is True
    assert methods["FocusConsole"].fn(iface, "host") is True

    # 3. Non-PII phone_call_active signal from mypai@mypai Main.messageTray
    assert methods["ReportPhoneCallState"].fn(iface, True, "ringing") is True
    await asyncio.sleep(0.02)
    assert iface.PhoneCallActive is True
    assert iface.CallState == "ringing"
    assert svc.mobile_presence.phone_call_active is True
    assert svc.mobile_presence.call_id is None
    assert any(p.get("phone_call_active") is True for p in mobile_pushes)

    assert methods["ReportPhoneCallState"].fn(iface, False, "idle") is True
    await asyncio.sleep(0.02)
    assert iface.PhoneCallActive is False
    assert iface.CallState == "idle"
    assert svc.mobile_presence.phone_call_active is False

    assert ("ToggleHalfFull", "") in dd_calls
    assert ("SetGeometryMode", "full") in dd_calls
    assert ("Toggle", "") in dd_calls
    assert ("Show", "host") in dd_calls

    # 4. Tracked attachment file is unlinked on notification close even if marked opened (force_opened=True)
    nid = await svc.send_notification(
        title="Doc",
        body="Attached",
        request_id="IN-ATT-CLOSE",
        kind="inform",
        attachment_ids=["AT-close1"],
    )
    tracked = svc.active_notifications[nid]
    att_file = tracked.local_attachments["AT-close1"]
    assert att_file.is_file()
    tracked.opened_attachment_paths.add(att_file)
    await svc.handle_notification_closed(nid, 1)
    assert not att_file.exists(), (
        "Notification close must unlink tracked attachment (force_opened=True)"
    )

    # 5. HTTP /v1/indicator & /v1/host-metrics routes work cleanly
    app = create_bridge_app(svc)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bridge"
    ) as api:
        r_ind = await api.post(
            "/v1/indicator",
            json={"tok_per_sec": 77.5, "active_agents": 1, "ap_count": 1, "ak_count": 0},
        )
        assert r_ind.status_code == 200
        assert r_ind.json()["led_state"]["tok_per_sec"] == 77.5
        assert r_ind.json()["led_state"]["active_agents"] == 1

    # Verify compute_top_bar_led_state strictly excludes PII & promotes working when tok_per_sec > 0
    led = compute_top_bar_led_state(tok_per_sec=42.0, active_agents=1)
    assert led["led_color"] == "emerald"
    assert led["working"] is True
    assert led["tok_per_sec"] == 42.0
    assert led["active_agents"] == 1

    await svc.stop()
    await gw_client.aclose()


@pytest.mark.asyncio
async def test_desktop_voice_note_controller_host_only_cleanup_and_routing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SANDBOX", raising=False)
    monkeypatch.delenv("SANDBOX_NAME", raising=False)

    monkeypatch.setenv("SANDBOX", "antigravity")
    ctrl_sb = DesktopVoiceNoteController()
    with pytest.raises(SandboxForbiddenError):
        await ctrl_sb.start()
    monkeypatch.delenv("SANDBOX", raising=False)

    runtime_dir = tmp_path / "dictation-rt"
    mute_events: list[str] = []
    submitted: list[dict[str, Any]] = []
    notices: list[tuple[str, str]] = []
    states: list[bool] = []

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

    async def _spawn(*cmd: str, **_kw: Any) -> _FakeProc:
        return _FakeProc(Path(cmd[-1]))

    class _TrackMute(MediaMuteController):
        async def mute_and_pause(self) -> Any:
            mute_events.append("mute")
            return await super().mute_and_pause()

        async def restore(self) -> Any:
            mute_events.append("restore")
            return await super().restore()

    router_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(
                200,
                json={
                    "text": "Add header spacing polish to wish queue.",
                    "raw_text": "uh add header",
                },
            )
        ),
        base_url="http://127.0.0.1:21080",
    )

    async def _submit(payload: dict[str, Any]) -> dict[str, Any]:
        submitted.append(payload)
        return {
            "ok": True,
            "route": "wish",
            "confidence": "high",
            "auto_filed": True,
            "target_entity_id": "FB-0199vn1",
        }

    async def _notify(title: str, body: str) -> None:
        notices.append((title, body))

    rec = PipeWireAudioRecorder(
        runtime_dir=runtime_dir,
        which=lambda n: "/usr/bin/pw-record" if n == "pw-record" else None,
        process_spawner=_spawn,
    )
    ctrl = DesktopVoiceNoteController(
        media_mute=_TrackMute(which=lambda _n: None),
        recorder=rec,
        transcriber=DictationTranscriptionClient(
            router_base_url="http://127.0.0.1:21080/v1",
            http_client=router_client,
        ),
        on_submit=_submit,
        on_state_changed=states.append,
        on_notify=_notify,
    )

    r1 = await ctrl.toggle()
    assert r1.ok is True
    assert r1.recording is True
    assert stat.S_IMODE(os.stat(runtime_dir).st_mode) == 0o700
    wav_path = rec.wav_path
    assert wav_path is not None and wav_path.exists()
    assert stat.S_IMODE(os.stat(wav_path).st_mode) == 0o600

    r2 = await ctrl.toggle()
    assert r2.ok is True
    assert r2.recording is False
    assert r2.route == "wish"
    assert r2.target_entity_id == "FB-0199vn1"
    assert not wav_path.exists()
    assert mute_events == ["mute", "restore"]
    assert states == [True, False]
    assert len(submitted) == 1
    assert submitted[0]["source"] == "desktop"
    assert "UI Wish Queue (FB-0199vn1)" in format_voice_note_receipt(r2)
    assert notices[-1][0] == "Voice note"

    await router_client.aclose()


@pytest.mark.asyncio
async def test_gateway_event_bus_pushes_non_pii_indicator_payload() -> None:
    """Gateway computes strictly non-PII indicator counters, routing mode & active agents for desktop-bridge."""
    from types import SimpleNamespace

    from mypai.gateway.api import _compute_non_pii_indicator_payload

    class _FakeApprovals:
        async def list_open_approvals(self) -> list[dict[str, Any]]:
            return [
                {
                    "id": "AP-1",
                    "status": "pending",
                    "risk": "high",
                    "urgency": "urgent",
                    "title": "Secret private title that must never leak",
                }
            ]

    class _FakeAsks:
        async def list_open_asks(self) -> list[dict[str, Any]]:
            return [
                {
                    "id": "AK-1",
                    "status": "pending",
                    "urgency": "normal",
                    "title": "Question text that must never leak",
                }
            ]

    class _FakeDb:
        async def list_turn_telemetry(self, *, limit: int = 50) -> list[dict[str, Any]]:
            del limit
            return [
                {"call_id": "CL-root", "parent_call_id": None, "status": "running"},
                {"call_id": "CL-root-t1", "parent_call_id": "CL-root", "status": "running"},
                {"call_id": "CL-done", "parent_call_id": None, "status": "done"},
            ]

    class _FakePresence:
        def snapshot(self) -> dict[str, Any]:
            return {"routing_mode": "mobile", "preferred_channel": "messenger"}

    ctx = SimpleNamespace(
        approvals=_FakeApprovals(),
        asks=_FakeAsks(),
        informs=None,
        board=None,
        db=_FakeDb(),
        presence=_FakePresence(),
        chat=None,
        sessions=None,
        inference_bridge=SimpleNamespace(live_tok_per_sec=42.6),
    )

    from typing import cast

    payload = await _compute_non_pii_indicator_payload(cast(Any, ctx))
    assert payload == {
        "ap_count": 1,
        "ak_count": 1,
        "in_count": 0,
        "attention_count": 2,
        "urgent_count": 1,
        "active_agents": 1,
        "tok_per_sec": 42.6,
        "routing_mode": "mobile",
        "preferred_channel": "messenger",
        "working": True,
    }
    assert "Secret private title" not in str(payload)
    assert "Question text" not in str(payload)
