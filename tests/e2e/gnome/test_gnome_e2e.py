"""Layer 4 headless GNOME Shell 51 E2E harness for ``src/gnome-extension/`` (``mypai@mypai``).

Verifies:
- Strict GSettings schema compilation (``glib-compile-schemas --strict``) and runtime schema lookup
- ESM syntax & contract validation of ``extension.js``, ``runtime.js``, and ``prefs.js``
- 3-way Half-GUI dock (left/center/right), ``prefs.js`` bindings, non-PII indicator matrix,
  and ``Bauchbinde`` D-Bus bridge hook readiness
- Live isolated headless ``gnome-shell --headless --no-x11 --virtual-monitor 1920x1080``
  extension discovery, activation, and ``/org/mypai/Shell`` D-Bus verification
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest
from dbus_fast import Message, MessageType
from dbus_fast.aio import MessageBus

REPO_ROOT = Path(__file__).resolve().parents[3]
EXT_SRC_DIR = REPO_ROOT / "src" / "gnome-extension"
EXT_UUID = "mypai@mypai"
SCHEMA_ID = "org.gnome.shell.extensions.mypai"


def _terminate_proc(proc: subprocess.Popen[Any] | None, *, timeout: float = 5.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.send_signal(signal.SIGTERM)
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=2.0)


def test_gnome_schema_strict_compile_and_gsettings_lookup(tmp_path: Path) -> None:
    """Compile GSettings schema with --strict and validate compiled keys via Gio.SettingsSchemaSource."""
    compiler = shutil.which("glib-compile-schemas")
    if compiler is None:
        pytest.skip("glib-compile-schemas not installed on this host")

    schemas_dir = tmp_path / "schemas"
    shutil.copytree(EXT_SRC_DIR / "schemas", schemas_dir)
    proc = subprocess.run(
        [compiler, "--strict", str(schemas_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"glib-compile-schemas --strict failed:\n{proc.stderr}"
    assert (schemas_dir / "gschemas.compiled").is_file()

    # Verify compiled binary loads cleanly through real GLib/Gio
    try:
        gi: Any = importlib.import_module("gi")
        gi.require_version("Gio", "2.0")
        gio_mod: Any = importlib.import_module("gi.repository.Gio")
    except Exception as exc:
        pytest.skip(f"PyGObject Gio not available: {exc}")

    source = gio_mod.SettingsSchemaSource.new_from_directory(str(schemas_dir), None, False)
    assert source is not None
    schema = source.lookup(SCHEMA_ID, False)
    assert schema is not None, f"Compiled schema missing {SCHEMA_ID}"

    expected_keys = {
        "show-myinfo",
        "myinfo-position",
        "show-net-disk",
        "hide-activities-button",
        "mypai-position",
        "default-console-mode",
        "half-console-position",
        "myinfo-refresh-seconds",
        "bauchbinde-enabled",
        "bauchbinde-source-file",
        "bauchbinde-interval-sec",
        "bauchbinde-duration-ms",
        "keybinding-console-toggle",
        "keybinding-inbox-dropdown",
        "keybinding-console-half-full",
        "keybinding-capture-screen",
        "keybinding-dictation",
        "keybinding-voice-note",
        "keybinding-voice-live",
    }
    actual_keys = set(schema.list_keys())
    assert expected_keys.issubset(actual_keys), (
        f"Missing expected schema keys: {sorted(expected_keys - actual_keys)}"
    )

    # Verify 3-way Half-GUI dock enum choices
    half_key = schema.get_key("half-console-position")
    assert half_key.get_default_value().unpack() == "right"


def test_gnome_extension_js_syntax_and_exports() -> None:
    """Validate ESM syntax of extension.js, runtime.js, and prefs.js cleanly."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available for ESM syntax validation")

    # Use node --input-type=module syntax parse check via Function/vm without importing GNOME gi:// URLs
    for rel in ("extension.js", "runtime.js", "prefs.js"):
        js_path = EXT_SRC_DIR / rel
        assert js_path.is_file(), f"Missing {js_path}"
        # Strip ESM import/export keywords only to syntax-check body if node --check rejects gi://
        # First run real `node --check` (Node validates ESM syntax without resolving imports!)
        res = subprocess.run(
            [node, "--check", str(js_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        # Note: without package.json "type": "module", node --check parses as CJS;
        # parse explicitly as ESM using acorn/vm or temp package.json.
        if res.returncode != 0 and "Cannot use import statement" in res.stderr:
            with tempfile.TemporaryDirectory(prefix="mypai-esm-check-") as td:
                td_path = Path(td)
                (td_path / "package.json").write_text('{"type":"module"}\n', encoding="utf-8")
                target = td_path / rel
                shutil.copy2(js_path, target)
                res = subprocess.run(
                    [node, "--check", str(target)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
        assert res.returncode == 0, f"JS syntax error in {rel}:\n{res.stderr}"

    # Verify metadata.json declares GNOME Shell 51 and schema UUID
    meta = json.loads((EXT_SRC_DIR / "metadata.json").read_text(encoding="utf-8"))
    assert meta["uuid"] == EXT_UUID
    assert "51" in meta["shell-version"]
    assert meta["settings-schema"] == SCHEMA_ID


def test_gnome_extension_dock_prefs_indicator_and_bauchbinde_readiness() -> None:
    """Verify 3-way dock, prefs.js controls, non-PII indicator matrix, and Bauchbinde D-Bus seam."""
    runtime_js = (EXT_SRC_DIR / "runtime.js").read_text(encoding="utf-8")
    prefs_js = (EXT_SRC_DIR / "prefs.js").read_text(encoding="utf-8")

    # 3-way Half-GUI dock positions wired in both runtime.js and prefs.js
    for pos in ("left", "center", "right"):
        assert f"'{pos}'" in runtime_js
        assert f"'{pos}'" in prefs_js
    assert "half-console-position" in runtime_js
    assert "half-console-position" in prefs_js

    # Indicator matrix + non-PII DesktopBridge D-Bus seam (where Wave 2 Bauchbinde attaches)
    assert "org.mypai.DesktopBridge" in runtime_js
    assert "/org/mypai/DesktopBridge" in runtime_js
    assert "IndicatorStateChanged" in runtime_js
    assert "org.mypai.Shell" in runtime_js
    assert "/org/mypai/Shell" in runtime_js
    for led in ("indigo", "rose", "amber", "emerald", "slate", "neutral"):
        assert f"'{led}'" in runtime_js

    # Lock-screen / fullscreen awareness hooks required for safe Bauchbinde & myinfo pausing
    assert "sessionMode" in runtime_js
    assert "isLocked" in runtime_js
    assert "in-fullscreen-changed" in runtime_js
    assert "BauchbindeOverlay" in runtime_js
    assert "ShowBanner" in runtime_js
    assert "BannerTriggered" in runtime_js
    assert "BAUCHBINDE_IN_MS = 250" in runtime_js
    assert "BAUCHBINDE_OUT_MS = 350" in runtime_js
    for key in (
        "bauchbinde-enabled",
        "bauchbinde-source-file",
        "bauchbinde-interval-sec",
        "bauchbinde-duration-ms",
    ):
        assert key in runtime_js
        assert key in prefs_js


def test_headless_gnome_shell_51_loads_mypai_extension() -> None:
    """Boot isolated headless GNOME Shell 51 with virtual monitor and verify mypai@mypai loads."""
    gnome_shell = shutil.which("gnome-shell")
    dbus_daemon = shutil.which("dbus-daemon")
    compiler = shutil.which("glib-compile-schemas")
    if not (gnome_shell and dbus_daemon and compiler):
        pytest.skip("gnome-shell, dbus-daemon, and glib-compile-schemas required for Layer 4")

    tmp_dir = Path(tempfile.mkdtemp(prefix="mypai-gnome51-e2e-"))
    runtime_dir = tmp_dir / "runtime"
    data_dir = tmp_dir / "data"
    config_dir = tmp_dir / "config"
    cache_dir = tmp_dir / "cache"
    ext_install_dir = data_dir / "gnome-shell" / "extensions" / EXT_UUID
    for d in (runtime_dir, data_dir, config_dir, cache_dir):
        d.mkdir(mode=0o700, parents=True, exist_ok=True)

    # Install extension copy + compile schemas strictly
    shutil.copytree(EXT_SRC_DIR, ext_install_dir)
    subprocess.run(
        [compiler, "--strict", str(ext_install_dir / "schemas")],
        check=True,
        capture_output=True,
        text=True,
    )

    # Enable extension via isolated GSettings keyfile backend
    keyfile_dir = config_dir / "glib-2.0" / "settings"
    keyfile_dir.mkdir(parents=True, exist_ok=True)
    (keyfile_dir / "keyfile").write_text(
        f"[org/gnome/shell]\ndisable-user-extensions=false\nenabled-extensions=['{EXT_UUID}']\n",
        encoding="utf-8",
    )

    dbus_proc = subprocess.Popen(
        [dbus_daemon, "--session", "--nofork", "--nopidfile", "--print-address=1"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    gs_proc: subprocess.Popen[str] | None = None
    try:
        assert dbus_proc.stdout is not None
        dbus_address = dbus_proc.stdout.readline().strip()
        assert dbus_address, "Failed to obtain isolated D-Bus address"

        gs_env = {
            **os.environ,
            "XDG_RUNTIME_DIR": str(runtime_dir),
            "XDG_DATA_HOME": str(data_dir),
            "XDG_CONFIG_HOME": str(config_dir),
            "XDG_CACHE_HOME": str(cache_dir),
            "DBUS_SESSION_BUS_ADDRESS": dbus_address,
            "GSETTINGS_BACKEND": "keyfile",
        }
        for key in ("DISPLAY", "WAYLAND_DISPLAY", "GNOME_SETUP_DISPLAY"):
            gs_env.pop(key, None)

        wayland_name = f"mypai-gs51-{os.getpid()}"
        gs_proc = subprocess.Popen(
            [
                gnome_shell,
                "--headless",
                "--no-x11",
                "--virtual-monitor",
                "1920x1080",
                "--wayland-display",
                wayland_name,
            ],
            env=gs_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        async def _probe_shell() -> dict[str, Any]:
            deadline = time.monotonic() + 20.0
            bus = await MessageBus(bus_address=dbus_address).connect()
            try:
                ext_info: dict[str, Any] = {}
                while time.monotonic() < deadline:
                    if gs_proc.poll() is not None:
                        raise RuntimeError(f"headless gnome-shell exited rc={gs_proc.returncode}")
                    msg = Message(
                        destination="org.gnome.Shell",
                        path="/org/gnome/Shell",
                        interface="org.gnome.Shell.Extensions",
                        member="GetExtensionInfo",
                        signature="s",
                        body=[EXT_UUID],
                    )
                    try:
                        reply = await asyncio.wait_for(bus.call(msg), timeout=2.0)
                    except Exception:
                        await asyncio.sleep(0.25)
                        continue
                    if reply.message_type == MessageType.METHOD_RETURN and reply.body:
                        raw_map = reply.body[0]
                        ext_info = {k: getattr(v, "value", v) for k, v in dict(raw_map).items()}
                        if ext_info.get("uuid") == EXT_UUID:
                            break
                    await asyncio.sleep(0.25)

                if ext_info.get("uuid") != EXT_UUID:
                    raise TimeoutError(
                        f"GNOME Shell did not discover {EXT_UUID} within 20s (got {ext_info})"
                    )

                # Explicitly request EnableExtension if not already active (state == 1)
                if ext_info.get("state") != 1:
                    en_msg = Message(
                        destination="org.gnome.Shell",
                        path="/org/gnome/Shell",
                        interface="org.gnome.Shell.Extensions",
                        member="EnableExtension",
                        signature="s",
                        body=[EXT_UUID],
                    )
                    await asyncio.wait_for(bus.call(en_msg), timeout=5.0)
                    # Wait briefly for async dynamic import(runtime.js?rev=1) to complete
                    for _ in range(25):
                        check_msg = Message(
                            destination="org.gnome.Shell",
                            path="/org/gnome/Shell",
                            interface="org.gnome.Shell.Extensions",
                            member="GetExtensionInfo",
                            signature="s",
                            body=[EXT_UUID],
                        )
                        chk = await asyncio.wait_for(bus.call(check_msg), timeout=2.0)
                        if chk.message_type == MessageType.METHOD_RETURN and chk.body:
                            ext_info = {
                                k: getattr(v, "value", v) for k, v in dict(chk.body[0]).items()
                            }
                        shell_probe = Message(
                            destination="org.gnome.Shell",
                            path="/org/mypai/Shell",
                            interface="org.mypai.Shell",
                            member="GetGeometryMode",
                        )
                        sp = await asyncio.wait_for(bus.call(shell_probe), timeout=2.0)
                        if sp.message_type == MessageType.METHOD_RETURN and sp.body:
                            ext_info["shell_dbus_mode"] = sp.body[0]
                            break
                        await asyncio.sleep(0.2)

                # Exercise /org/mypai/Shell SetGeometryMode + ToggleHalfFull if exported
                if "shell_dbus_mode" not in ext_info:
                    sp = await asyncio.wait_for(
                        bus.call(
                            Message(
                                destination="org.gnome.Shell",
                                path="/org/mypai/Shell",
                                interface="org.mypai.Shell",
                                member="GetGeometryMode",
                            )
                        ),
                        timeout=3.0,
                    )
                    if sp.message_type == MessageType.METHOD_RETURN and sp.body:
                        ext_info["shell_dbus_mode"] = sp.body[0]

                if "shell_dbus_mode" in ext_info:
                    set_rep = await asyncio.wait_for(
                        bus.call(
                            Message(
                                destination="org.gnome.Shell",
                                path="/org/mypai/Shell",
                                interface="org.mypai.Shell",
                                member="SetGeometryMode",
                                signature="s",
                                body=["full"],
                            )
                        ),
                        timeout=3.0,
                    )
                    if set_rep.message_type == MessageType.METHOD_RETURN and set_rep.body:
                        ext_info["set_full_mode"] = set_rep.body[0]

                    tog_rep = await asyncio.wait_for(
                        bus.call(
                            Message(
                                destination="org.gnome.Shell",
                                path="/org/mypai/Shell",
                                interface="org.mypai.Shell",
                                member="ToggleHalfFull",
                            )
                        ),
                        timeout=3.0,
                    )
                    if tog_rep.message_type == MessageType.METHOD_RETURN and tog_rep.body:
                        ext_info["toggled_mode"] = tog_rep.body[0]

                    banner_rep = await asyncio.wait_for(
                        bus.call(
                            Message(
                                destination="org.gnome.Shell",
                                path="/org/mypai/Shell",
                                interface="org.mypai.Shell",
                                member="ShowBanner",
                                signature="sssus",
                                body=[
                                    "Headless E2E lower-third check",
                                    "MyPAI",
                                    "info",
                                    2000,
                                    "e2e",
                                ],
                            )
                        ),
                        timeout=3.0,
                    )
                    if banner_rep.message_type == MessageType.METHOD_RETURN and banner_rep.body:
                        ext_info["banner_displayed"] = bool(banner_rep.body[0])

                    hide_rep = await asyncio.wait_for(
                        bus.call(
                            Message(
                                destination="org.gnome.Shell",
                                path="/org/mypai/Shell",
                                interface="org.mypai.Shell",
                                member="HideBanner",
                            )
                        ),
                        timeout=3.0,
                    )
                    if hide_rep.message_type == MessageType.METHOD_RETURN and hide_rep.body:
                        ext_info["banner_hidden"] = bool(hide_rep.body[0])

                # Disable cleanly before shutdown
                await asyncio.wait_for(
                    bus.call(
                        Message(
                            destination="org.gnome.Shell",
                            path="/org/gnome/Shell",
                            interface="org.gnome.Shell.Extensions",
                            member="DisableExtension",
                            signature="s",
                            body=[EXT_UUID],
                        )
                    ),
                    timeout=5.0,
                )
                return ext_info
            finally:
                bus.disconnect()

        info = asyncio.run(_probe_shell())
        assert info.get("uuid") == EXT_UUID
        assert not info.get("error"), f"mypai@mypai reported extension error: {info.get('error')}"
        assert info.get("shell_dbus_mode") in ("half", "full"), f"Unexpected shell info: {info}"
        assert info.get("set_full_mode") == "full"
        assert info.get("toggled_mode") == "half"
        assert info.get("banner_displayed") is True
        assert info.get("banner_hidden") is True
    finally:
        _terminate_proc(gs_proc)
        _terminate_proc(dbus_proc)
        shutil.rmtree(tmp_dir, ignore_errors=True)
