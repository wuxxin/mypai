"""Async Unix-socket HTTP client for host mypai-desktop-bridge."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import httpx

log = logging.getLogger(__name__)


class DesktopBridgeClient:
    """Async Unix-socket HTTP client for mypai-desktop-bridge (fails gracefully when offline)."""

    def __init__(self, socket_path: Path) -> None:
        self._socket_path = socket_path

    @property
    def socket_path(self) -> Path:
        return self._socket_path

    def is_socket_present(self) -> bool:
        try:
            return self._socket_path.exists()
        except OSError:
            return False

    async def _get(self, path: str, *, timeout: float = 3.0) -> dict[str, Any] | None:
        if not self.is_socket_present():
            return None
        transport = httpx.AsyncHTTPTransport(uds=str(self._socket_path))
        try:
            async with httpx.AsyncClient(
                transport=transport, base_url="http://desktop-bridge", timeout=timeout
            ) as client:
                resp = await client.get(path)
                if resp.status_code >= 400:
                    log.warning(
                        "Desktop bridge GET %s returned HTTP %s: %s",
                        path,
                        resp.status_code,
                        resp.text[:200],
                    )
                    return None
                return resp.json() if resp.content else None
        except Exception as exc:
            log.debug("Desktop bridge GET %s unavailable: %s", path, exc)
            return None

    async def get_presence(self) -> dict[str, Any] | None:
        """Query `GET /v1/presence` on mypai-desktop-bridge to hydrate initial presence on gateway boot."""
        return await self._get("/v1/presence")

    async def get_mobile_presence(self) -> dict[str, Any] | None:
        """Query `GET /v1/presence/mobile` on mypai-desktop-bridge for GSConnect mobile/call state."""
        return await self._get("/v1/presence/mobile")

    async def open_attention(self) -> dict[str, Any] | None:
        """Ask mypai-desktop-bridge (`POST /v1/attention/open`) to launch the Quick-Attention GUI."""
        return await self._post("/v1/attention/open", {})

    async def get_mypai_units(self) -> dict[str, Any] | None:
        """Query `GET /v1/mypai` on mypai-desktop-bridge for `mypai.target` units & timers."""
        return await self._get("/v1/mypai")

    async def get_mypai_procs(self) -> dict[str, Any] | None:
        """Query `GET /v1/proc` on mypai-desktop-bridge for the `mypai.slice` process tree."""
        return await self._get("/v1/proc")

    async def get_devices(self) -> dict[str, Any] | None:
        """Query `GET /v1/devices` on mypai-desktop-bridge for GSConnect mobile devices."""
        return await self._get("/v1/devices")

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        if not self.is_socket_present():
            log.warning("Desktop bridge socket %s missing; skipping %s", self._socket_path, path)
            return None
        transport = httpx.AsyncHTTPTransport(uds=str(self._socket_path))
        try:
            async with httpx.AsyncClient(
                transport=transport, base_url="http://desktop-bridge", timeout=5.0
            ) as client:
                resp = await client.post(path, json=payload)
                if resp.status_code >= 400:
                    log.warning(
                        "Desktop bridge %s returned HTTP %s: %s",
                        path,
                        resp.status_code,
                        resp.text[:200],
                    )
                    return None
                return resp.json() if resp.content else {"ok": True}
        except Exception as exc:
            log.warning("Desktop bridge %s unavailable: %s", path, exc)
            return None

    async def send_notification(
        self,
        *,
        title: str,
        body: str,
        critical: bool = False,
        urgency: Literal["low", "normal", "critical"] | None = None,
        app_icon: str = "dialog-information",
        actions: list[tuple[str, str]] | None = None,
        request_id: str | None = None,
        kind: str = "inform",
        options: list[str] | None = None,
        dialog: dict[str, Any] | None = None,
        attachment_ids: list[str] | None = None,
        preview_attachment_id: str | None = None,
        replaces_id: int = 0,
        resident: bool = False,
        expire_timeout: int | None = None,
    ) -> int | None:
        resolved_urgency: Literal["low", "normal", "critical"] = (
            urgency if urgency is not None else ("critical" if critical else "normal")
        )
        payload: dict[str, Any] = {
            "title": title,
            "body": body,
            "urgency": resolved_urgency,
            "app_icon": app_icon,
            "actions": [{"id": aid, "label": label} for aid, label in (actions or [])],
            "kind": kind,
        }
        if request_id:
            payload["request_id"] = request_id
        if options:
            payload["options"] = list(options)
        if dialog:
            payload["dialog"] = dialog
        if attachment_ids:
            payload["attachment_ids"] = list(attachment_ids)
        if preview_attachment_id:
            payload["preview_attachment_id"] = preview_attachment_id
        if replaces_id:
            payload["replaces_id"] = int(replaces_id)
        if resident:
            payload["resident"] = True
        if expire_timeout is not None:
            payload["expire_timeout"] = int(expire_timeout)
        res = await self._post("/v1/notifications", payload)
        if isinstance(res, dict) and isinstance(res.get("notification_id"), int):
            return int(res["notification_id"])
        return None

    async def close_notification(self, notification_id: int) -> bool:
        res = await self._post(f"/v1/notifications/{notification_id}/close", {})
        return res is not None

    async def close_request(self, request_id: str) -> bool:
        res = await self._post(f"/v1/requests/{request_id}/close", {})
        return res is not None

    async def push_indicator(self, payload: Mapping[str, Any]) -> dict[str, Any] | None:
        """Push strictly non-PII top-bar indicator counters/state to ``POST /v1/indicator``."""
        if not self.is_socket_present():
            return None
        transport = httpx.AsyncHTTPTransport(uds=str(self._socket_path))
        try:
            async with httpx.AsyncClient(
                transport=transport, base_url="http://desktop-bridge", timeout=2.0
            ) as client:
                resp = await client.post("/v1/indicator", json=dict(payload))
                if resp.status_code >= 400:
                    log.debug(
                        "Desktop bridge POST /v1/indicator returned HTTP %s",
                        resp.status_code,
                    )
                    return None
                return resp.json() if resp.content else {"ok": True}
        except Exception as exc:
            log.debug("Desktop bridge POST /v1/indicator unavailable: %s", exc)
            return None

    async def _post_with_status(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        timeout: float = 25.0,
    ) -> tuple[int, dict[str, Any]]:
        if not self.is_socket_present():
            return 503, {"ok": False, "error": f"Desktop bridge socket {self._socket_path} missing"}
        transport = httpx.AsyncHTTPTransport(uds=str(self._socket_path))
        try:
            async with httpx.AsyncClient(
                transport=transport, base_url="http://desktop-bridge", timeout=timeout
            ) as client:
                resp = await client.post(path, json=payload)
                data = resp.json() if resp.content else {}
                if not isinstance(data, dict):
                    data = {"raw": data}
                return resp.status_code, data
        except Exception as exc:
            log.warning("Desktop bridge %s unavailable: %s", path, exc)
            return 503, {"ok": False, "error": f"Desktop bridge unavailable: {exc}"}

    async def system_preflight(
        self,
        action: Literal["restart", "upgrade"],
        target: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        return await self._post_with_status(
            "/v1/system/preflight",
            {"action": action, "target": target or ""},
            timeout=25.0,
        )

    async def system_restart(
        self,
        unit: str,
        *,
        approval_id: str = "",
    ) -> tuple[int, dict[str, Any]]:
        return await self._post_with_status(
            "/v1/system/restart",
            {"unit": unit, "approval_id": approval_id},
            timeout=20.0,
        )

    async def system_upgrade(
        self,
        target: str | None = None,
        *,
        approval_id: str = "",
        expected_digest: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        payload: dict[str, Any] = {"target": target or "mypai", "approval_id": approval_id}
        if expected_digest:
            payload["expected_digest"] = expected_digest
        return await self._post_with_status(
            "/v1/system/upgrade",
            payload,
            timeout=20.0,
        )

    async def capture_screen(self, *, timeout: float = 130.0) -> tuple[int, dict[str, Any]]:
        """Invoke interactive GNOME portal capture via host mypai-desktop-bridge (`POST /v1/capture`)."""
        return await self._post_with_status("/v1/capture", {}, timeout=timeout)

    async def device_action(
        self,
        device_id: str,
        *,
        action: str,
        url: str | None = None,
        text: str | None = None,
        file_path: str | None = None,
        attachment_id: str | None = None,
        timeout: float = 10.0,
    ) -> tuple[int, dict[str, Any]]:
        """Invoke an allowlisted GSConnect Quick Action via host mypai-desktop-bridge."""
        clean_id = device_id.strip()
        if not clean_id or "/" in clean_id or "\\" in clean_id or ".." in clean_id:
            return 400, {"ok": False, "error": f"Invalid device_id: {device_id!r}"}
        payload: dict[str, Any] = {"action": action}
        if url is not None:
            payload["url"] = url
        if text is not None:
            payload["text"] = text
        if file_path is not None:
            payload["file_path"] = file_path
        if attachment_id is not None:
            payload["attachment_id"] = attachment_id
        encoded_id = quote(clean_id, safe="")
        return await self._post_with_status(
            f"/v1/devices/{encoded_id}/action",
            payload,
            timeout=timeout,
        )

    async def run_privileged(
        self,
        *,
        profile: str,
        args: list[str],
        digest: str,
        approval_id: str,
        timeout_seconds: float = 120.0,
    ) -> dict[str, Any]:
        """Execute an approved pre-declared privileged profile via host ``POST /v1/privileged/run``."""
        eff_timeout = max(1.0, float(timeout_seconds))
        status, data = await self._post_with_status(
            "/v1/privileged/run",
            {
                "profile": profile,
                "args": list(args),
                "digest": digest,
                "approval_id": approval_id,
                "timeout_seconds": eff_timeout,
            },
            timeout=eff_timeout + 15.0,
        )
        out = dict(data)
        out.setdefault("status_code", status)
        if status >= 400:
            out["ok"] = False
        return out

    async def media_control(
        self,
        action: str,
        *,
        player: str | None = None,
    ) -> dict[str, Any]:
        """Control desktop MPRIS media playback via host ``POST /v1/media/control``."""
        payload: dict[str, Any] = {"action": action}
        if player is not None and player.strip():
            payload["player"] = player.strip()
        status, data = await self._post_with_status(
            "/v1/media/control",
            payload,
            timeout=10.0,
        )
        out = dict(data)
        out.setdefault("status_code", status)
        if status >= 400:
            out["ok"] = False
        return out

    async def play_sound(
        self,
        *,
        sound: str | None = None,
        file_path: str | None = None,
        volume: float | None = None,
    ) -> dict[str, Any]:
        """Play an allowlisted desktop sound or validated audio file via host ``POST /v1/media/sound``."""
        payload: dict[str, Any] = {}
        if sound is not None:
            payload["sound"] = sound
        if file_path is not None:
            payload["file_path"] = file_path
        if volume is not None:
            payload["volume"] = float(volume)
        status, data = await self._post_with_status(
            "/v1/media/sound",
            payload,
            timeout=15.0,
        )
        out = dict(data)
        out.setdefault("status_code", status)
        if status >= 400:
            out["ok"] = False
        return out

    async def show_banner(
        self,
        text: str,
        *,
        title: str = "",
        level: str = "info",
        duration_ms: int = 4500,
        source: str = "gateway",
    ) -> dict[str, Any]:
        """Dispatch a smooth click-through Bauchbinde lower-third banner via host ``POST /v1/banner``."""
        payload: dict[str, Any] = {
            "text": text,
            "title": title,
            "level": level,
            "duration_ms": int(duration_ms),
            "source": source,
        }
        status, data = await self._post_with_status(
            "/v1/banner",
            payload,
            timeout=5.0,
        )
        out = dict(data)
        out.setdefault("status_code", status)
        if status >= 400:
            out["ok"] = False
            out.setdefault("displayed", False)
        return out

    async def get_media_players(self) -> dict[str, Any]:
        """Enumerate all active MPRIS players via host ``GET /v1/media/players``."""
        res = await self._get("/v1/media/players", timeout=5.0)
        if not isinstance(res, dict):
            return {
                "ok": False,
                "players": [],
                "selected_player": None,
                "default_audio_player": "",
                "status": "stopped",
                "player": "",
                "title": "",
                "artist": "",
            }
        return res

    async def get_media_status(self) -> dict[str, Any]:
        """Query desktop MPRIS playback status via host ``GET /v1/media/status``."""
        res = await self._get("/v1/media/status", timeout=5.0)
        if not isinstance(res, dict):
            return {"status": "stopped", "player": "", "title": "", "artist": ""}
        raw_status = str(res.get("status") or "stopped").strip().lower()
        status = raw_status if raw_status in ("playing", "paused", "stopped") else "stopped"
        return {
            "status": status,
            "player": str(res.get("player") or ""),
            "title": str(res.get("title") or ""),
            "artist": str(res.get("artist") or ""),
        }

    async def get_preferences(self) -> tuple[int, dict[str, Any]]:
        """Query host GSettings & Console preferences via ``GET /v1/preferences``."""
        if not self.is_socket_present():
            return 503, {"ok": False, "error": f"Desktop bridge socket {self._socket_path} missing"}
        transport = httpx.AsyncHTTPTransport(uds=str(self._socket_path))
        try:
            async with httpx.AsyncClient(
                transport=transport, base_url="http://desktop-bridge", timeout=5.0
            ) as client:
                resp = await client.get("/v1/preferences")
                data = resp.json() if resp.content else {}
                if not isinstance(data, dict):
                    data = {"raw": data}
                return resp.status_code, data
        except Exception as exc:
            log.debug("Desktop bridge GET /v1/preferences unavailable: %s", exc)
            return 503, {"ok": False, "error": f"Desktop bridge unavailable: {exc}"}

    async def patch_preferences(
        self,
        updates: Mapping[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        """Update host GSettings & Console preferences via ``PATCH /v1/preferences``."""
        if not self.is_socket_present():
            return 503, {"ok": False, "error": f"Desktop bridge socket {self._socket_path} missing"}
        transport = httpx.AsyncHTTPTransport(uds=str(self._socket_path))
        try:
            async with httpx.AsyncClient(
                transport=transport, base_url="http://desktop-bridge", timeout=5.0
            ) as client:
                resp = await client.patch("/v1/preferences", json=dict(updates))
                data = resp.json() if resp.content else {}
                if not isinstance(data, dict):
                    data = {"raw": data}
                return resp.status_code, data
        except Exception as exc:
            log.debug("Desktop bridge PATCH /v1/preferences unavailable: %s", exc)
            return 503, {"ok": False, "error": f"Desktop bridge unavailable: {exc}"}
