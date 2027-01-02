"""Layer 3 real mypai-console (GTK4 + WebKitGTK 6.0) E2E tests under headless Weston.

Drives the real ``bin/mypai-console`` daemon against the in-process ASGI mock Gateway
inside an isolated ``weston --backend=headless`` compositor and private D-Bus session bus.
Verifies:
- Single-use ticket preload (zero Bearer token leak) over real WebKitGTK 6.0
- D-Bus ``org.mypai.Console`` Toggle / Show / Hide / ToggleHalfFull / SetGeometryMode
- ``401`` silent ticket re-mint recovery
- External link delegation via ``xdg-open``
- Atomic ``0600`` ``console-prefs.json`` persistence across daemon restarts
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from dbus_fast import Message, MessageType
from dbus_fast.aio import MessageBus

from mypai.desktop.console import (
    DROPDOWN_DBUS_INTERFACE,
    DROPDOWN_DBUS_NAME,
    DROPDOWN_DBUS_PATH,
    DropdownController,
    send_dbus_command,
)
from tests.e2e.webui.mock_gateway import (
    DEFAULT_WEB_DIST_DIR,
    MOCK_BRIDGE_TOKEN,
    MockGatewayServer,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
CONSOLE_BIN = REPO_ROOT / "bin" / "mypai-console"


def _check_console_e2e_prereqs() -> list[str]:
    missing: list[str] = []
    if shutil.which("weston") is None:
        missing.append("weston (Arch: weston; Ubuntu: weston)")
    if shutil.which("dbus-daemon") is None:
        missing.append("dbus-daemon (Arch: dbus; Ubuntu: dbus)")
    try:
        gi: Any = importlib.import_module("gi")
        gi.require_version("Gtk", "4.0")
        gi.require_version("WebKit", "6.0")
        gtk_mod: Any = importlib.import_module("gi.repository.Gtk")
        webkit_mod: Any = importlib.import_module("gi.repository.WebKit")

        assert gtk_mod is not None and webkit_mod is not None
    except Exception as exc:
        missing.append(
            f"PyGObject GTK4 + WebKitGTK 6.0 ({exc}; Ubuntu: python3-gi gir1.2-gtk-4.0 gir1.2-webkit-6.0)"
        )
    return missing


def _require_or_skip_prereqs() -> None:
    missing = _check_console_e2e_prereqs()
    if not missing:
        return
    msg = "Layer 3 Console E2E prerequisites missing: " + "; ".join(missing)
    strict = (os.environ.get("MYPAI_E2E_REQUIRE_CONSOLE") or "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    if strict:
        pytest.fail(msg)
    pytest.skip(msg)


def _ensure_web_dist_built() -> Path:
    index_html = DEFAULT_WEB_DIST_DIR / "index.html"
    if index_html.is_file():
        return DEFAULT_WEB_DIST_DIR
    bun = shutil.which("bun")
    webui_dir = REPO_ROOT / "src" / "webui"
    if bun is None:
        pytest.fail("src/webui/dist missing and `bun` unavailable")
    if not (webui_dir / "node_modules").is_dir():
        subprocess.run([bun, "install", "--frozen-lockfile"], cwd=webui_dir, check=True)
    subprocess.run([bun, "run", "build"], cwd=webui_dir, check=True)
    return DEFAULT_WEB_DIST_DIR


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


@dataclass
class ConsoleHarness:
    """Isolated headless Weston + private D-Bus + xdg-open shim runtime for mypai-console."""

    tmp_dir: Path
    runtime_dir: Path
    config_dir: Path
    xdg_open_log: Path
    dbus_address: str
    wayland_socket: str
    child_env: dict[str, str]
    gateway: MockGatewayServer
    _dbus_proc: subprocess.Popen[str]
    _weston_proc: subprocess.Popen[str]
    _console_proc: subprocess.Popen[str] | None = None

    def start_console(self, *, extra_args: list[str] | None = None, timeout: float = 15.0) -> None:
        self.stop_console()
        cmd = [
            sys.executable,
            str(CONSOLE_BIN),
            "--daemon",
            "--gateway-url",
            self.gateway.base_url,
            *(extra_args or []),
        ]
        self._console_proc = subprocess.Popen(
            cmd,
            env=self.child_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self._wait_for_dbus_name(timeout=timeout)

    def stop_console(self) -> None:
        _terminate_proc(self._console_proc)
        self._console_proc = None

    def _wait_for_dbus_name(self, *, timeout: float = 15.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._console_proc is not None and self._console_proc.poll() is not None:
                out, err = self._console_proc.communicate(timeout=2.0)
                raise RuntimeError(
                    f"mypai-console exited early (rc={self._console_proc.returncode}):\n"
                    f"STDOUT: {out}\nSTDERR: {err}"
                )
            ok, val = self.dbus_get_property("Visible")
            if ok and isinstance(val, bool):
                return
            time.sleep(0.1)
        out_err = ""
        if self._console_proc is not None:
            _terminate_proc(self._console_proc)
            with contextlib.suppress(Exception):
                out, err = self._console_proc.communicate(timeout=2.0)
                out_err = f"\nSTDOUT: {out}\nSTDERR: {err}"
        raise TimeoutError(
            f"org.mypai.Console did not register on isolated D-Bus within {timeout}s{out_err}"
        )

    def dbus_call(
        self,
        method: str,
        *,
        focus_target: str = "",
        geometry_mode: str = "",
    ) -> tuple[bool, Any]:
        async def _run() -> tuple[bool, Any]:
            bus = await MessageBus(bus_address=self.dbus_address).connect()
            try:
                return await send_dbus_command(
                    method,
                    focus_target=focus_target,
                    geometry_mode=geometry_mode,
                    bus=bus,
                    timeout=5.0,
                )
            finally:
                bus.disconnect()

        return asyncio.run(_run())

    def dbus_get_property(self, prop_name: str) -> tuple[bool, Any]:
        async def _run() -> tuple[bool, Any]:
            bus = await MessageBus(bus_address=self.dbus_address).connect()
            try:
                msg = Message(
                    destination=DROPDOWN_DBUS_NAME,
                    path=DROPDOWN_DBUS_PATH,
                    interface="org.freedesktop.DBus.Properties",
                    member="Get",
                    signature="ss",
                    body=[DROPDOWN_DBUS_INTERFACE, prop_name],
                )
                reply = await asyncio.wait_for(bus.call(msg), timeout=3.0)
                if reply.message_type != MessageType.METHOD_RETURN or not reply.body:
                    return False, str(getattr(reply, "error_name", "error"))
                variant = reply.body[0]
                return True, getattr(variant, "value", variant)
            except Exception as exc:
                return False, str(exc)
            finally:
                bus.disconnect()

        return asyncio.run(_run())

    def wait_until(self, predicate: Any, *, timeout: float = 10.0, interval: float = 0.1) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(interval)
        return bool(predicate())

    def close(self) -> None:
        self.stop_console()
        _terminate_proc(self._weston_proc)
        _terminate_proc(self._dbus_proc)


@pytest.fixture()
def console_harness() -> Iterator[ConsoleHarness]:
    _require_or_skip_prereqs()
    dist_dir = _ensure_web_dist_built()

    tmp_dir = Path(tempfile.mkdtemp(prefix="mypai-console-e2e-"))
    runtime_dir = tmp_dir / "runtime"
    config_dir = tmp_dir / "config"
    bin_dir = tmp_dir / "bin"
    runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    bin_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    xdg_open_log = tmp_dir / "xdg-open.log"
    xdg_open_shim = bin_dir / "xdg-open"
    xdg_open_shim.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$1" >> "{xdg_open_log}"\n',
        encoding="utf-8",
    )
    xdg_open_shim.chmod(0o755)

    # 1. Start isolated D-Bus session daemon
    dbus_proc = subprocess.Popen(
        ["dbus-daemon", "--session", "--nofork", "--nopidfile", "--print-address=1"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert dbus_proc.stdout is not None
    dbus_address = dbus_proc.stdout.readline().strip()
    if not dbus_address:
        _terminate_proc(dbus_proc)
        pytest.fail("Failed to start isolated dbus-daemon for Layer 3 Console E2E")

    # 2. Start headless Weston Wayland compositor
    wayland_socket = f"mypai-e2e-{os.getpid()}"
    weston_env = {
        **os.environ,
        "XDG_RUNTIME_DIR": str(runtime_dir),
        "DBUS_SESSION_BUS_ADDRESS": dbus_address,
    }
    weston_env.pop("DISPLAY", None)
    weston_env.pop("WAYLAND_DISPLAY", None)
    weston_proc = subprocess.Popen(
        [
            "weston",
            "--backend=headless",
            f"--socket={wayland_socket}",
            "--width=1920",
            "--height=1080",
            "--idle-time=0",
        ],
        env=weston_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    socket_path = runtime_dir / wayland_socket
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and not socket_path.exists():
        if weston_proc.poll() is not None:
            out, err = weston_proc.communicate(timeout=2.0)
            _terminate_proc(dbus_proc)
            pytest.fail(f"weston --backend=headless exited early:\nSTDOUT: {out}\nSTDERR: {err}")
        time.sleep(0.05)
    if not socket_path.exists():
        _terminate_proc(weston_proc)
        _terminate_proc(dbus_proc)
        pytest.fail("Headless weston did not create Wayland socket within 10s")

    # 3. Prepare clean host-style environment for real mypai-console
    child_env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "XDG_RUNTIME_DIR": str(runtime_dir),
        "XDG_CONFIG_HOME": str(config_dir),
        "XDG_DATA_HOME": str(tmp_dir / "data"),
        "DBUS_SESSION_BUS_ADDRESS": dbus_address,
        "GDK_BACKEND": "wayland",
        "WAYLAND_DISPLAY": wayland_socket,
        "MYPAI_TOKEN_DESKTOP_BRIDGE": MOCK_BRIDGE_TOKEN,
        "PYTHONPATH": str(REPO_ROOT / "src"),
        "WEBKIT_DISABLE_COMPOSITING_MODE": "1",
        "WEBKIT_DISABLE_DMABUF_RENDERER": "1",
        # Nested containers (sandbox-ctl / GitHub Actions ubuntu-latest AppArmor) block
        # WebKitGTK's inner bubblewrap /proc mount; test harness disables inner bwrap only.
        "WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS": "1",
        "GSK_RENDERER": "cairo",
    }
    for key in ("SANDBOX", "SANDBOX_NAME", "DISPLAY", "GNOME_SETUP_DISPLAY"):
        child_env.pop(key, None)

    with MockGatewayServer(dist_dir=dist_dir) as gateway:
        harness = ConsoleHarness(
            tmp_dir=tmp_dir,
            runtime_dir=runtime_dir,
            config_dir=config_dir,
            xdg_open_log=xdg_open_log,
            dbus_address=dbus_address,
            wayland_socket=wayland_socket,
            child_env=child_env,
            gateway=gateway,
            _dbus_proc=dbus_proc,
            _weston_proc=weston_proc,
        )
        try:
            yield harness
        finally:
            harness.close()
            shutil.rmtree(tmp_dir, ignore_errors=True)


def test_real_console_dbus_lifecycle_and_prefs_persistence(
    console_harness: ConsoleHarness,
) -> None:
    """Drive real GTK4 + WebKitGTK 6.0 mypai-console over D-Bus and verify prefs persistence."""
    h = console_harness
    h.start_console()

    # 1. Preload minted a single-use ticket and authenticated over real WebKitGTK 6.0
    assert h.wait_until(lambda: len(h.gateway.state.ticket_mints) >= 1, timeout=10.0)
    assert h.wait_until(lambda: len(h.gateway.state.sessions) >= 1, timeout=10.0)
    sess = next(iter(h.gateway.state.sessions.values()))
    assert sess.auth_method == "ticket"

    # 2. D-Bus org.mypai.Console Toggle / Show / Hide / GeometryMode
    ok, vis = h.dbus_get_property("Visible")
    assert ok and vis is False

    ok, res = h.dbus_call("Show", focus_target="board")
    assert ok and res is True
    assert h.dbus_get_property("Visible") == (True, True)
    assert h.dbus_get_property("FocusTarget") == (True, "board")

    ok, res = h.dbus_call("Hide")
    assert ok and res is False
    assert h.dbus_get_property("Visible") == (True, False)

    ok, res = h.dbus_call("Toggle")
    assert ok and res is True
    ok, res = h.dbus_call("Toggle")
    assert ok and res is False

    ok, mode = h.dbus_call("SetGeometryMode", geometry_mode="full")
    assert ok and mode == "full"
    assert h.dbus_get_property("GeometryMode") == (True, "full")

    # 3. Verify console-prefs.json written atomically with mode 0600
    prefs_path = h.config_dir / "mypai" / "console-prefs.json"
    assert h.wait_until(lambda: prefs_path.is_file(), timeout=5.0)
    mode_bits = stat.S_IMODE(prefs_path.stat().st_mode)
    assert mode_bits == 0o600
    saved = json.loads(prefs_path.read_text(encoding="utf-8"))
    assert saved["console_mode"] == "full"

    # 4. Restart daemon without --geometry-mode -> persisted preference reloads cleanly
    h.start_console()
    assert h.dbus_get_property("GeometryMode") == (True, "full")

    # Toggle back to half and verify persistence update
    ok, next_mode = h.dbus_call("ToggleHalfFull")
    assert ok and next_mode == "half"
    saved_after = json.loads(prefs_path.read_text(encoding="utf-8"))
    assert saved_after["console_mode"] == "half"


def test_real_console_401_silent_ticket_remint_recovery(
    console_harness: ConsoleHarness,
) -> None:
    """Verify real WebKitGTK 6.0 mypai-console recovers silently from HTTP 401 via fresh ticket."""
    h = console_harness
    # Force first GET /ui (after initial ticket redirect) to return HTTP 401
    h.gateway.state.force_next_ui_401 = 1
    h.start_console()

    # Initial mint -> /ui/auth -> /ui (401!) -> WebKitGTK decide-policy -> silent re-mint #2 -> 200
    recovered = h.wait_until(lambda: len(h.gateway.state.ticket_mints) >= 2, timeout=15.0)
    assert recovered, (
        f"Expected silent ticket re-mint after HTTP 401; observed mints={h.gateway.state.ticket_mints}"
    )
    assert h.gateway.state.force_next_ui_401 == 0
    assert len(h.gateway.state.sessions) >= 2


def test_console_external_link_handling_with_xdg_open_shim(
    console_harness: ConsoleHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify external link delegation uses xdg-open shim and hides Console cleanly."""
    h = console_harness
    monkeypatch.setenv("PATH", h.child_env["PATH"])

    ctrl = DropdownController(
        gateway_url=h.gateway.base_url,
        token=MOCK_BRIDGE_TOKEN,
    )
    try:
        ctrl.show("chat")
        assert ctrl.visible is True

        # External http(s) URL delegates to xdg-open and hides Console
        decision = ctrl.handle_navigation("https://example.org/mypai-docs")
        assert decision == "open_external"
        assert ctrl.visible is False
        assert h.wait_until(lambda: h.xdg_open_log.is_file(), timeout=5.0)
        opened = h.xdg_open_log.read_text(encoding="utf-8").splitlines()
        assert "https://example.org/mypai-docs" in opened

        # Non-http schemes remain strictly blocked
        assert ctrl.handle_navigation("file:///etc/passwd") == "block"
        assert ctrl.handle_navigation("javascript:alert(1)") == "block"

        # target="_blank" / open_full on loopback gateway mints a single-use launch ticket
        ctrl.show("board")
        before_mints = len(h.gateway.state.ticket_mints)
        assert ctrl.handle_new_window(f"{h.gateway.base_url}/ui#/board") is True
        assert ctrl.visible is False
        assert len(h.gateway.state.ticket_mints) == before_mints + 1
        assert h.wait_until(
            lambda: any(
                "/ui/auth?ticket=" in line for line in h.xdg_open_log.read_text().splitlines()
            ),
            timeout=5.0,
        )
    finally:
        ctrl.close()


def test_console_open_browser_cli_replaces_retired_mypai_ui_open(
    console_harness: ConsoleHarness,
) -> None:
    """Verify ``mypai-console --open-browser`` replaces retired ``bin/mypai-ui-open``."""
    h = console_harness
    assert not (REPO_ROOT / "bin" / "mypai-ui-open").exists()
    assert not (REPO_ROOT / "bin" / "mypai-hotkey-setup").exists()

    proc = subprocess.run(
        [
            sys.executable,
            str(CONSOLE_BIN),
            "--gateway-url",
            h.gateway.base_url,
            "--open-browser",
            "/ui#/board",
        ],
        env=h.child_env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, f"--open-browser failed: {proc.stderr}"
    assert h.wait_until(lambda: h.xdg_open_log.is_file(), timeout=5.0)
    opened = h.xdg_open_log.read_text(encoding="utf-8").splitlines()
    assert any(line.endswith("/ui/login") for line in opened)
