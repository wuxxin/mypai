"""mypai-desktop-bridge: host GNOME presence sensor, CRITICAL D-Bus notifier & opt-in GTK4 dialog launcher.

Runs on the host (zero GNOME Keyring / org.freedesktop.secrets access), exposing a
0600 Unix domain socket at `$XDG_RUNTIME_DIR/mypai/desktop-bridge/desktop-bridge.sock` mounted into
`mypai-gateway`. Maintains a single persistent `dbus_fast` session bus connection so
GNOME Shell 51.1 unicasts `ActionInvoked` and `NotificationClosed` reliably.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import secrets
import subprocess
import sys
import tempfile
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mypai.defaults import (
    DEFAULT_DESKTOP_IDLE_AFK_SECONDS,
    DEFAULT_DESKTOP_POLL_SECONDS,
    DEFAULT_GATEWAY_URL,
    default_desktop_bridge_socket,
)
from mypai.desktop.inspector import collect_mypai_procs, collect_mypai_units
from mypai.desktop.system_ops import SystemOpsManager

log = logging.getLogger("mypai.desktop.bridge")


@dataclass
class DesktopPresenceSnapshot:
    """Host GNOME desktop presence reading."""

    active: bool = False
    idle_ms: int = 0
    locked: bool = False
    dnd: bool = False
    connected: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "idle_ms": self.idle_ms,
            "locked": self.locked,
            "dnd": self.dnd,
            "connected": self.connected,
        }


@dataclass
class TrackedNotification:
    """Active GNOME desktop notification correlated with a gateway request."""

    notification_id: int
    request_id: str | None
    kind: str = "notify"
    title: str = ""
    body: str = ""
    options: list[str] = field(default_factory=list)
    dialog: dict[str, Any] | None = None
    acted: bool = False


class DesktopDbusBackend:
    """Persistent single-connection D-Bus client for GNOME Shell 51.1.

    Uses ONLY:
      - org.gnome.Mutter.IdleMonitor (/org/gnome/Mutter/IdleMonitor/Core)
      - org.gnome.ScreenSaver (/org/gnome/ScreenSaver)
      - org.freedesktop.Notifications (/org/freedesktop/Notifications)
      - gsettings org.gnome.desktop.notifications show-banners (DND)
    Never touches org.freedesktop.secrets or org.gnome.keyring.
    """

    def __init__(
        self,
        *,
        on_action: Callable[[int, str], Coroutine[Any, Any, None]] | None = None,
        on_closed: Callable[[int, int], Coroutine[Any, Any, None]] | None = None,
        on_lock_changed: Callable[[bool], Coroutine[Any, Any, None]] | None = None,
    ) -> None:
        self._on_action = on_action
        self._on_closed = on_closed
        self._on_lock_changed = on_lock_changed
        self._bus: Any = None
        self._notif_iface: Any = None
        self._idle_iface: Any = None
        self._screensaver_iface: Any = None
        self._connected: bool = False

    @property
    def connected(self) -> bool:
        if not self._connected:
            return False
        if self._bus is not None and not bool(getattr(self._bus, "connected", True)):
            self._connected = False
            return False
        return True

    def _mark_disconnected_if_broken(self, exc: Exception) -> None:
        if self._bus is not None and not bool(getattr(self._bus, "connected", True)):
            self._connected = False
        elif isinstance(exc, (OSError, EOFError, ConnectionError)):
            self._connected = False

    async def connect(self) -> bool:
        """Connect to the host session D-Bus and subscribe to GNOME signals."""
        try:
            from dbus_fast.aio import MessageBus
        except Exception as exc:
            log.warning("dbus_fast unavailable: %s", exc)
            self._connected = False
            return False

        try:
            bus = await MessageBus().connect()
            self._bus = bus

            # Notifications (persistent connection for unicast ActionInvoked/NotificationClosed)
            n_intro = await bus.introspect(
                "org.freedesktop.Notifications", "/org/freedesktop/Notifications"
            )
            n_proxy = bus.get_proxy_object(
                "org.freedesktop.Notifications", "/org/freedesktop/Notifications", n_intro
            )
            self._notif_iface = cast(Any, n_proxy.get_interface("org.freedesktop.Notifications"))
            self._notif_iface.on_action_invoked(self._handle_action_invoked)
            self._notif_iface.on_notification_closed(self._handle_notification_closed)

            # GNOME Mutter IdleMonitor
            try:
                i_intro = await bus.introspect(
                    "org.gnome.Mutter.IdleMonitor", "/org/gnome/Mutter/IdleMonitor/Core"
                )
                i_proxy = bus.get_proxy_object(
                    "org.gnome.Mutter.IdleMonitor", "/org/gnome/Mutter/IdleMonitor/Core", i_intro
                )
                self._idle_iface = cast(Any, i_proxy.get_interface("org.gnome.Mutter.IdleMonitor"))
            except Exception as exc:
                log.warning("GNOME Mutter IdleMonitor unavailable: %s", exc)
                self._idle_iface = None

            # GNOME ScreenSaver
            try:
                s_intro = await bus.introspect("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver")
                s_proxy = bus.get_proxy_object(
                    "org.gnome.ScreenSaver", "/org/gnome/ScreenSaver", s_intro
                )
                self._screensaver_iface = cast(Any, s_proxy.get_interface("org.gnome.ScreenSaver"))
                self._screensaver_iface.on_active_changed(self._handle_lock_changed)
            except Exception as exc:
                log.warning("GNOME ScreenSaver unavailable: %s", exc)
                self._screensaver_iface = None

            self._connected = True
            log.info("Connected to host GNOME session D-Bus")
            return True
        except Exception as exc:
            log.warning("Failed to connect to host session D-Bus: %s", exc)
            self._connected = False
            return False

    async def disconnect(self) -> None:
        self._connected = False
        if self._bus is not None:
            with contextlib.suppress(Exception):
                self._bus.disconnect()
        self._bus = None
        self._notif_iface = None
        self._idle_iface = None
        self._screensaver_iface = None

    def _handle_action_invoked(self, nid: int, action_key: str) -> None:
        if self._on_action is not None:
            asyncio.create_task(self._on_action(int(nid), str(action_key)))

    def _handle_notification_closed(self, nid: int, reason: int) -> None:
        if self._on_closed is not None:
            asyncio.create_task(self._on_closed(int(nid), int(reason)))

    def _handle_lock_changed(self, active: bool) -> None:
        if self._on_lock_changed is not None:
            asyncio.create_task(self._on_lock_changed(bool(active)))

    async def get_idle_ms(self) -> int:
        if self._idle_iface is None:
            return 0
        try:
            val = await self._idle_iface.call_get_idletime()
            return max(0, int(val))
        except Exception as exc:
            self._mark_disconnected_if_broken(exc)
            log.debug("GetIdletime failed: %s", exc)
            return 0

    async def is_locked(self) -> bool:
        if self._screensaver_iface is None:
            return False
        try:
            val = await self._screensaver_iface.call_get_active()
            return bool(val)
        except Exception as exc:
            self._mark_disconnected_if_broken(exc)
            log.debug("ScreenSaver.GetActive failed: %s", exc)
            return False

    async def is_dnd(self) -> bool:
        """Read GNOME Do-Not-Disturb (`show-banners == false`)."""
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                "gsettings",
                "get",
                "org.gnome.desktop.notifications",
                "show-banners",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=2.0)
            if proc.returncode == 0:
                return stdout.decode("utf-8", errors="ignore").strip().lower() == "false"
        except TimeoutError:
            if proc is not None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
        except Exception:
            pass
        return False

    async def notify(
        self,
        *,
        title: str,
        body: str,
        urgency: str = "normal",
        app_icon: str = "dialog-information",
        actions: list[tuple[str, str]] | None = None,
        replaces_id: int = 0,
    ) -> int:
        if self._notif_iface is None:
            raise RuntimeError("D-Bus Notifications interface not connected")
        from dbus_fast import Variant

        flat_actions: list[str] = []
        for aid, label in actions or []:
            flat_actions.extend([str(aid), str(label)])

        urg_byte = 2 if urgency == "critical" else (0 if urgency == "low" else 1)
        hints: dict[str, Any] = {
            "urgency": Variant("y", urg_byte),
            "desktop-entry": Variant("s", "mypai"),
        }
        if urgency == "critical":
            hints["resident"] = Variant("b", True)

        expire_timeout = 0 if urgency == "critical" else 5000
        try:
            nid = await self._notif_iface.call_notify(
                "MyPAI",
                int(replaces_id),
                app_icon or "dialog-information",
                title,
                body,
                flat_actions,
                hints,
                expire_timeout,
            )
        except Exception as exc:
            self._mark_disconnected_if_broken(exc)
            raise
        return int(nid)

    async def close_notification(self, notification_id: int) -> None:
        if self._notif_iface is None:
            return
        with contextlib.suppress(Exception):
            await self._notif_iface.call_close_notification(int(notification_id))


def write_callback_token(socket_path: Path) -> tuple[Path, str]:
    """Generate and atomically write a 0600 bridge callback token next to desktop-bridge.sock."""
    token = secrets.token_urlsafe(32)
    token_path = socket_path.parent / "callback.token"
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".callback.token.", dir=str(socket_path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, token_path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    return token_path, token


class DesktopBridgeService:
    """Core bridge state machine: presence polling, notifications, opt-in dialogs, gateway sync."""

    def __init__(
        self,
        *,
        gateway_url: str = DEFAULT_GATEWAY_URL,
        gateway_token: str = "",
        callback_token: str = "",
        afk_threshold_ms: int = DEFAULT_DESKTOP_IDLE_AFK_SECONDS * 1000,
        poll_interval_s: float = DEFAULT_DESKTOP_POLL_SECONDS,
        dbus_backend: DesktopDbusBackend | None = None,
        dialog_launcher: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]] | None = None,
        http_client: httpx.AsyncClient | None = None,
        system_ops: SystemOpsManager | None = None,
    ) -> None:
        self._gateway_url = gateway_url.rstrip("/")
        self._gateway_token = gateway_token
        self._callback_token = callback_token or gateway_token
        self._afk_threshold_ms = max(10_000, int(afk_threshold_ms))
        self._poll_interval_s = max(0.5, float(poll_interval_s))
        self._dbus = dbus_backend or DesktopDbusBackend(
            on_action=self.handle_action_invoked,
            on_closed=self.handle_notification_closed,
            on_lock_changed=self._on_lock_changed,
        )
        self._dialog_launcher = dialog_launcher
        self._url_opener: Callable[[str], Any] | None = None
        self._http_client = http_client
        self._owns_http = http_client is None
        self.system_ops = system_ops or SystemOpsManager(
            enabled=False, gateway_url=self._gateway_url
        )

        self._presence = DesktopPresenceSnapshot(connected=False)
        self._last_pushed: dict[str, Any] | None = None
        self._notifications: dict[int, TrackedNotification] = {}
        self._req_to_nid: dict[str, int] = {}
        self._open_dialog_procs: dict[str, asyncio.subprocess.Process] = {}
        self._open_dialog_tasks: dict[str, asyncio.Task[None]] = {}
        self._poll_task: asyncio.Task[None] | None = None

    @property
    def presence(self) -> DesktopPresenceSnapshot:
        return self._presence

    @property
    def active_notifications(self) -> dict[int, TrackedNotification]:
        return self._notifications

    async def start(self) -> None:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(base_url=self._gateway_url, timeout=5.0)
        connected = await self._dbus.connect()
        self._presence.connected = connected
        await self.poll_presence_once(force_push=True)
        self._poll_task = asyncio.create_task(self._presence_loop(), name="desktop-presence-poll")

    async def stop(self) -> None:
        if self._poll_task is not None and not self._poll_task.done():
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poll_task
        self._poll_task = None

        for req_id in list(self._open_dialog_procs):
            await self.close_dialog(req_id)

        self._presence.connected = False
        self._presence.active = False
        with contextlib.suppress(Exception):
            await self._push_presence(force=True)

        await self._dbus.disconnect()
        if self._owns_http and self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

    async def _gateway_post(self, path: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        if self._http_client is None:
            return None
        token = self._callback_token or self._gateway_token
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            resp = await self._http_client.post(path, json=payload, headers=headers)
            if resp.status_code >= 400:
                log.warning("Gateway POST %s returned %s", path, resp.status_code)
                return None
            return resp.json() if resp.content else {"ok": True}
        except Exception as exc:
            log.warning("Gateway POST %s failed: %s", path, exc)
            return None

    async def _on_lock_changed(self, locked: bool) -> None:
        self._presence.locked = locked
        self._presence.active = (
            self._presence.connected
            and not locked
            and not self._presence.dnd
            and self._presence.idle_ms < self._afk_threshold_ms
        )
        await self._push_presence(force=True)

    async def poll_presence_once(self, *, force_push: bool = False) -> DesktopPresenceSnapshot:
        if not self._dbus.connected:
            await self._dbus.connect()
        connected = self._dbus.connected
        if connected:
            idle_ms = await self._dbus.get_idle_ms()
            locked = await self._dbus.is_locked()
            dnd = await self._dbus.is_dnd()
            active = (not locked) and (not dnd) and (idle_ms < self._afk_threshold_ms)
        else:
            idle_ms = 0
            locked = False
            dnd = False
            active = False

        self._presence = DesktopPresenceSnapshot(
            active=active,
            idle_ms=idle_ms,
            locked=locked,
            dnd=dnd,
            connected=connected,
        )
        await self._push_presence(force=force_push)
        return self._presence

    async def _push_presence(self, *, force: bool = False) -> None:
        snap = self._presence.to_dict()
        # Push on state change or every tick when active so gateway last_desktop_active_at stays fresh
        changed = self._last_pushed is None or (
            snap["active"] != self._last_pushed.get("active")
            or snap["locked"] != self._last_pushed.get("locked")
            or snap["dnd"] != self._last_pushed.get("dnd")
            or snap["connected"] != self._last_pushed.get("connected")
        )
        if force or changed or snap["active"]:
            res = await self._gateway_post("/v1/presence/desktop", snap)
            if res is not None:
                self._last_pushed = snap

    async def _presence_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(self._poll_interval_s)
                await self.poll_presence_once()
            except asyncio.CancelledError:
                return
            except Exception:
                log.warning("Presence poll iteration failed", exc_info=True)

    async def send_notification(
        self,
        *,
        title: str,
        body: str,
        urgency: str = "normal",
        app_icon: str = "dialog-information",
        actions: list[tuple[str, str]] | None = None,
        request_id: str | None = None,
        kind: str = "notify",
        options: list[str] | None = None,
        dialog: dict[str, Any] | None = None,
    ) -> int:
        nid = await self._dbus.notify(
            title=title,
            body=body,
            urgency=urgency,
            app_icon=app_icon,
            actions=actions,
        )
        tracked = TrackedNotification(
            notification_id=nid,
            request_id=request_id,
            kind=kind,
            title=title,
            body=body,
            options=list(options or []),
            dialog=dialog,
        )
        self._notifications[nid] = tracked
        if request_id:
            self._req_to_nid[request_id] = nid
        return nid

    async def close_notification(self, notification_id: int) -> bool:
        tracked = self._notifications.pop(notification_id, None)
        if tracked is not None and tracked.request_id:
            self._req_to_nid.pop(tracked.request_id, None)
            await self.close_dialog(tracked.request_id)
        await self._dbus.close_notification(notification_id)
        return tracked is not None

    async def close_request(self, request_id: str) -> bool:
        """Close both the GNOME notification and any open GTK4 dialog for request_id."""
        closed = await self.close_dialog(request_id)
        nid = self._req_to_nid.pop(request_id, None)
        if nid is not None:
            self._notifications.pop(nid, None)
            await self._dbus.close_notification(nid)
            closed = True
        return closed

    async def close_dialog(self, request_id: str) -> bool:
        """Terminate any open GTK4/Libadwaita dialog subprocess for request_id."""
        proc = self._open_dialog_procs.pop(request_id, None)
        task = self._open_dialog_tasks.pop(request_id, None)
        closed = False
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            closed = True
        if task is not None and not task.done():
            task.cancel()
        return closed

    async def handle_action_invoked(self, notification_id: int, action_key: str) -> None:
        tracked = self._notifications.get(notification_id)
        if tracked is not None:
            tracked.acted = True

        if action_key.startswith("approve:"):
            req_id = action_key.split(":", 1)[1]
            await self._gateway_post(
                f"/v1/approvals/{req_id}/resolve",
                {"decision": "approved", "resolved_by": "desktop"},
            )
            await self.close_request(req_id)
            return

        if action_key.startswith("deny:"):
            req_id = action_key.split(":", 1)[1]
            await self._gateway_post(
                f"/v1/approvals/{req_id}/resolve",
                {"decision": "denied", "resolved_by": "desktop"},
            )
            await self.close_request(req_id)
            return

        if action_key.startswith("defer:"):
            req_id = action_key.split(":", 1)[1]
            await self._gateway_post(
                "/v1/park",
                {"request_id": req_id, "reason": "desktop_defer"},
            )
            await self.close_request(req_id)
            return

        if action_key.startswith("pick:"):
            parts = action_key.split(":", 2)
            if len(parts) == 3:
                req_id, idx_str = parts[1], parts[2]
                opt_label = idx_str
                if tracked is not None and idx_str.isdigit():
                    idx = int(idx_str)
                    if 0 <= idx < len(tracked.options):
                        opt_label = tracked.options[idx]
                await self._gateway_post(
                    f"/v1/asks/{req_id}/answer",
                    {
                        "selected_options": [opt_label],
                        "answer": opt_label,
                        "resolved_by": "desktop",
                    },
                )
                await self.close_request(req_id)
            return

        if action_key.startswith("open_ui:"):
            next_path = action_key.split(":", 1)[1].strip() or "/ui"
            await self.open_control_plane_ui(next_path)
            return

        if action_key.startswith("unpark:"):
            sub = action_key.split(":", 1)[1].strip()
            self._notifications.pop(notification_id, None)
            await self._dbus.close_notification(notification_id)
            if sub == "start":
                await self.open_control_plane_ui("/ui")
            elif sub == "later":
                await self._gateway_post(
                    "/v1/park",
                    {"reason": "desktop_later"},
                )
            return

        if action_key.startswith(("details:", "answer:")):
            req_id = action_key.split(":", 1)[1]
            spec = dict(tracked.dialog) if (tracked and tracked.dialog) else {}
            if not spec:
                spec = {
                    "kind": "approval" if action_key.startswith("details:") else "ask",
                    "request_id": req_id,
                    "title": tracked.title if tracked else req_id,
                    "summary": tracked.body if tracked else "",
                    "options": tracked.options if tracked else [],
                }
            spec.setdefault("request_id", req_id)
            self._spawn_dialog_task(req_id, spec)

    async def open_control_plane_ui(self, next_path: str = "/ui") -> dict[str, Any]:
        """Mint a 30s one-time UI launch ticket via gateway callback.token and open in browser."""
        clean_next = (
            next_path.strip() if isinstance(next_path, str) and next_path.strip() else "/ui"
        )
        res = await self._gateway_post("/v1/ui/tickets", {"next": clean_next})
        if not isinstance(res, dict) or not res.get("url"):
            return {"ok": False, "error": "Failed to mint UI launch ticket from gateway"}
        url = str(res["url"])
        try:
            opener = getattr(self, "_url_opener", None)
            if callable(opener):
                opener(url)
            else:
                await asyncio.create_subprocess_exec(
                    "xdg-open",
                    url,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    start_new_session=True,
                )
        except Exception as exc:
            log.warning("Failed to launch browser via xdg-open: %s", exc)
            return {"ok": False, "error": f"xdg-open failed: {exc}", "url": url}
        return {"ok": True, "url": url, "expires_in": res.get("expires_in")}

    async def handle_notification_closed(self, notification_id: int, reason: int) -> None:
        tracked = self._notifications.pop(notification_id, None)
        if tracked is None:
            return
        if tracked.request_id and self._req_to_nid.get(tracked.request_id) == notification_id:
            self._req_to_nid.pop(tracked.request_id, None)
        # reason == 2 -> explicitly dismissed by user without clicking an action -> Signal fallback
        if (
            reason == 2
            and not tracked.acted
            and tracked.request_id
            and tracked.kind in ("approval", "ask", "poll")
        ):
            await self._gateway_post(
                "/v1/desktop/dismissed",
                {
                    "request_id": tracked.request_id,
                    "kind": tracked.kind,
                    "notification_id": notification_id,
                },
            )

    def _spawn_dialog_task(self, request_id: str, spec: dict[str, Any]) -> None:
        if request_id in self._open_dialog_tasks and not self._open_dialog_tasks[request_id].done():
            return

        async def _runner() -> None:
            try:
                if self._dialog_launcher is not None:
                    result = await self._dialog_launcher(spec)
                else:
                    result = await self._run_dialog_subprocess(request_id, spec)
                if not result or not result.get("submitted"):
                    return
                if result.get("action") == "defer" or result.get("decision") == "defer":
                    park_payload: dict[str, Any] = {
                        "request_id": request_id,
                        "reason": "desktop_defer",
                    }
                    if result.get("note"):
                        park_payload["note"] = result["note"]
                    delivered = await self._gateway_post("/v1/park", park_payload)
                elif result.get("kind") == "approval":
                    delivered = await self._gateway_post(
                        f"/v1/approvals/{request_id}/resolve",
                        {
                            "decision": result.get("decision", "denied"),
                            "resolved_by": "desktop",
                            "note": result.get("note"),
                        },
                    )
                else:
                    delivered = await self._gateway_post(
                        f"/v1/asks/{request_id}/answer",
                        {
                            "selected_options": result.get("selected_options") or [],
                            "answer": result.get("answer") or "",
                            "answers": result.get("answers") or {},
                            "resolved_by": "desktop",
                        },
                    )
                if delivered is not None:
                    await self.close_request(request_id)
                else:
                    log.warning(
                        "Failed to deliver desktop dialog response for %s; leaving notification open",
                        request_id,
                    )
            except asyncio.CancelledError:
                return
            except Exception:
                log.warning("Desktop dialog task failed for %s", request_id, exc_info=True)
            finally:
                self._open_dialog_tasks.pop(request_id, None)

        self._open_dialog_tasks[request_id] = asyncio.create_task(
            _runner(), name=f"desktop-dialog-{request_id}"
        )

    async def _run_dialog_subprocess(
        self, request_id: str, spec: dict[str, Any]
    ) -> dict[str, Any] | None:
        env = dict(os.environ)
        src_dir = str(Path(__file__).resolve().parent.parent.parent)
        existing_py = env.get("PYTHONPATH", "")
        if src_dir not in existing_py.split(":"):
            env["PYTHONPATH"] = f"{src_dir}:{existing_py}" if existing_py else src_dir

        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "mypai.desktop.dialog",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self._open_dialog_procs[request_id] = proc
        try:
            stdout, stderr = await proc.communicate(json.dumps(spec).encode("utf-8"))
            if proc.returncode != 0:
                if stderr:
                    log.debug(
                        "Dialog %s exited rc=%s: %s", request_id, proc.returncode, stderr[:200]
                    )
                return None
            text = stdout.decode("utf-8", errors="ignore").strip()
            return json.loads(text) if text else None
        finally:
            self._open_dialog_procs.pop(request_id, None)


def create_bridge_app(service: DesktopBridgeService) -> Starlette:
    """Create Starlette HTTP app served over $XDG_RUNTIME_DIR/mypai/desktop-bridge/desktop-bridge.sock."""

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        await service.start()
        try:
            yield
        finally:
            await service.stop()

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "ok": True,
                "dbus_connected": service.presence.connected,
                "active_notifications": len(service.active_notifications),
                "system_ops_enabled": service.system_ops.enabled,
                "presence": service.presence.to_dict(),
            }
        )

    async def get_presence(_request: Request) -> JSONResponse:
        return JSONResponse(service.presence.to_dict())

    async def get_mypai(_request: Request) -> JSONResponse:
        return JSONResponse(await collect_mypai_units())

    async def get_proc(_request: Request) -> JSONResponse:
        return JSONResponse(await asyncio.to_thread(collect_mypai_procs))

    async def _json_object(request: Request) -> tuple[dict[str, Any] | None, JSONResponse | None]:
        try:
            body = await request.json()
        except Exception:
            return None, JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return None, JSONResponse(
                {"ok": False, "error": "JSON body must be an object"}, status_code=400
            )
        return body, None

    async def post_notify(request: Request) -> JSONResponse:
        body, err_resp = await _json_object(request)
        if err_resp is not None or body is None:
            return err_resp or JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        title = str(body.get("title") or "MyPAI")
        text = str(body.get("body") or "")
        urgency = str(body.get("urgency") or "normal").lower()
        raw_actions = body.get("actions") or []
        actions: list[tuple[str, str]] = []
        for item in raw_actions:
            if isinstance(item, dict) and item.get("id") and item.get("label"):
                actions.append((str(item["id"]), str(item["label"])))
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                actions.append((str(item[0]), str(item[1])))
        try:
            nid = await service.send_notification(
                title=title,
                body=text,
                urgency=urgency,
                app_icon=str(body.get("app_icon") or "dialog-information"),
                actions=actions,
                request_id=str(body["request_id"]) if body.get("request_id") else None,
                kind=str(body.get("kind") or "notify"),
                options=[str(o) for o in (body.get("options") or [])],
                dialog=body.get("dialog") if isinstance(body.get("dialog"), dict) else None,
            )
            return JSONResponse({"ok": True, "notification_id": nid})
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)

    async def post_close_notification(request: Request) -> JSONResponse:
        nid = int(request.path_params["nid"])
        closed = await service.close_notification(nid)
        return JSONResponse({"ok": True, "closed": closed})

    async def post_close_request(request: Request) -> JSONResponse:
        req_id = str(request.path_params["request_id"])
        closed = await service.close_request(req_id)
        return JSONResponse({"ok": True, "closed": closed})

    async def post_system_preflight(request: Request) -> JSONResponse:
        body, err_resp = await _json_object(request)
        if err_resp is not None or body is None:
            return err_resp or JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        action = str(body.get("action") or "").strip().lower()
        target = str(body.get("target") or "").strip() or None
        if action not in ("restart", "upgrade"):
            return JSONResponse(
                {"ok": False, "error": "action must be 'restart' or 'upgrade'"},
                status_code=400,
            )
        try:
            res = await service.system_ops.preflight(action, target)  # type: ignore[arg-type]
            return JSONResponse(res)
        except PermissionError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def post_system_restart(request: Request) -> JSONResponse:
        body, err_resp = await _json_object(request)
        if err_resp is not None or body is None:
            return err_resp or JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        unit = str(body.get("unit") or "").strip()
        approval_id = str(body.get("approval_id") or "").strip()
        try:
            res = await service.system_ops.execute_restart(unit, approval_id=approval_id)
            return JSONResponse(res, status_code=202)
        except PermissionError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def post_system_upgrade(request: Request) -> JSONResponse:
        body, err_resp = await _json_object(request)
        if err_resp is not None or body is None:
            return err_resp or JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        target = str(body.get("target") or "").strip() or None
        approval_id = str(body.get("approval_id") or "").strip()
        expected_digest = str(body.get("expected_digest") or "").strip() or None
        try:
            res = await service.system_ops.execute_upgrade(
                target,
                approval_id=approval_id,
                expected_digest=expected_digest,
            )
            return JSONResponse(res, status_code=202)
        except PermissionError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    async def post_ui_open(request: Request) -> JSONResponse:
        next_path = "/ui"
        try:
            raw_body = await request.body()
            if raw_body.strip():
                parsed = json.loads(raw_body)
                if isinstance(parsed, dict) and isinstance(parsed.get("next"), str):
                    next_path = parsed["next"]
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        res = await service.open_control_plane_ui(next_path)
        status = 200 if res.get("ok") else 502
        return JSONResponse(res, status_code=status)

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/v1/presence", get_presence, methods=["GET"]),
        Route("/v1/mypai", get_mypai, methods=["GET"]),
        Route("/v1/proc", get_proc, methods=["GET"]),
        Route("/v1/notifications", post_notify, methods=["POST"]),
        Route("/v1/notifications/{nid:int}/close", post_close_notification, methods=["POST"]),
        Route("/v1/requests/{request_id}/close", post_close_request, methods=["POST"]),
        Route("/v1/ui/open", post_ui_open, methods=["POST"]),
        Route("/v1/system/preflight", post_system_preflight, methods=["POST"]),
        Route("/v1/system/restart", post_system_restart, methods=["POST"]),
        Route("/v1/system/upgrade", post_system_upgrade, methods=["POST"]),
    ]
    return Starlette(routes=routes, lifespan=lifespan)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MyPAI GNOME Desktop Bridge")
    parser.add_argument("--socket", default=str(default_desktop_bridge_socket()))
    parser.add_argument(
        "--gateway-url", default=os.environ.get("PRINCIPAL_GATEWAY_URL", DEFAULT_GATEWAY_URL)
    )
    parser.add_argument("--afk-seconds", type=int, default=DEFAULT_DESKTOP_IDLE_AFK_SECONDS)
    parser.add_argument("--poll-seconds", type=float, default=DEFAULT_DESKTOP_POLL_SECONDS)
    parser.add_argument(
        "--enable-system-ops",
        action="store_true",
        default=False,
        help="Opt-in: allow allowlisted /v1/system/{preflight,restart,upgrade} host operations (default OFF)",
    )
    parser.add_argument(
        "--upgrade-source",
        default=None,
        help="Fixed host repo directory used for allowlisted /v1/system/upgrade operations",
    )
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    sock_path = Path(args.socket)
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(sock_path.parent, 0o700)
    if sock_path.exists():
        sock_path.unlink()

    token = os.environ.get("PRINCIPAL_GATEWAY_TOKEN", "").strip()
    _cb_path, cb_token = write_callback_token(sock_path)
    sys_ops = SystemOpsManager(
        enabled=bool(args.enable_system_ops),
        upgrade_source=Path(args.upgrade_source) if args.upgrade_source else None,
        gateway_url=args.gateway_url,
    )
    service = DesktopBridgeService(
        gateway_url=args.gateway_url,
        gateway_token=token,
        callback_token=cb_token,
        afk_threshold_ms=args.afk_seconds * 1000,
        poll_interval_s=args.poll_seconds,
        system_ops=sys_ops,
    )
    app = create_bridge_app(service)

    async def _serve() -> None:
        config = uvicorn.Config(
            app,
            uds=str(sock_path),
            log_level=args.log_level.lower(),
            access_log=False,
        )
        server = uvicorn.Server(config)

        async def _chmod_when_ready() -> None:
            for _ in range(50):
                if sock_path.exists():
                    with contextlib.suppress(OSError):
                        os.chmod(sock_path, 0o600)
                    return
                await asyncio.sleep(0.1)

        chmod_task = asyncio.create_task(_chmod_when_ready())
        try:
            await server.serve()
        finally:
            chmod_task.cancel()
            with contextlib.suppress(OSError):
                if sock_path.exists():
                    sock_path.unlink()

    asyncio.run(_serve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
