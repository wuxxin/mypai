"""Hermetic unit tests for Gateway WS /ui/voice/realtime authenticated proxy."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from mypai.gateway.config import GatewayConfig
from mypai.gateway.context import GatewayContext
from mypai.gateway.dagu_proxy import DaguReverseProxy
from mypai.gateway.events import UiEventBus
from mypai.gateway.routes.voice import (
    resolve_realtime_upstream_url,
    voice_routes,
)
from mypai.gateway.schemas import PimUiSnapshotResponse
from mypai.gateway.ui_auth import UiAuthManager


class _FakeUpstreamWs:
    """In-memory bidirectional WebSocket double mimicking ``websockets`` client connection."""

    def __init__(self, *, server_messages: list[str] | None = None) -> None:
        self.sent: list[str | bytes] = []
        self.closed: bool = False
        self.close_code: int = 1000
        self._incoming: asyncio.Queue[str | bytes | None] = asyncio.Queue()
        for msg in server_messages or []:
            self._incoming.put_nowait(msg)

    def push_server_message(self, msg: str | bytes) -> None:
        self._incoming.put_nowait(msg)

    def end_stream(self, code: int = 1000) -> None:
        self.close_code = code
        self._incoming.put_nowait(None)

    async def send(self, data: str | bytes) -> None:
        self.sent.append(data)
        if isinstance(data, str):
            try:
                parsed = json.loads(data)
                if parsed.get("type") == "ping.echo":
                    await self._incoming.put(
                        json.dumps({"type": "pong.echo", "value": parsed.get("value")})
                    )
                elif parsed.get("type") == "upstream.close":
                    self.end_stream(1000)
            except json.JSONDecodeError:
                pass

    async def close(self, code: int = 1000) -> None:
        self.closed = True
        self.close_code = code
        await self._incoming.put(None)

    def __aiter__(self) -> AsyncIterator[str | bytes]:
        return self._iterate()

    async def _iterate(self) -> AsyncIterator[str | bytes]:
        while True:
            item = await self._incoming.get()
            if item is None:
                return
            yield item


class _FakeDesktopBridge:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def get_devices(self) -> dict[str, Any]:
        return {
            "devices": [
                {"id": "phone-1", "name": "Pixel", "connected": True},
                {"id": "phone-offline", "name": "Old", "connected": False},
            ]
        }

    async def device_action(self, device_id: str, action: str) -> dict[str, Any]:
        self.calls.append((device_id, action))
        return {"ok": True}


class _FakeRouting:
    def __init__(self, desktop: _FakeDesktopBridge) -> None:
        self.desktop_bridge = desktop


class _FakePim:
    def ui_snapshot(self) -> PimUiSnapshotResponse:
        return PimUiSnapshotResponse(
            configured=True,
            stale=False,
            in_meeting=False,
            next_event={"title": "Design Sync", "start": "2026-12-21T15:00:00Z"},
            next_event_in_minutes=20,
            calendar={"configured": True, "today": [{"title": "Design Sync"}], "upcoming": []},
            mail={"configured": True, "unread_count": 3, "envelopes": []},
        )


class _FakeApprovals:
    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return [{"id": "AP-1"}]


class _FakeAsks:
    async def list_open_asks(self) -> list[dict[str, Any]]:
        return [{"id": "AK-1"}, {"id": "AK-2"}]


def _build_voice_test_app(
    *,
    auto_pause_mobile_media: bool = True,
    upstream: _FakeUpstreamWs | None = None,
    desktop: _FakeDesktopBridge | None = None,
    include_pim: bool = True,
) -> tuple[Starlette, UiAuthManager, list[str]]:
    cfg = GatewayConfig(
        bearer_token="bearer-secret",
        ui_password="ui-secret-password",
        router_base_url="http://127.0.0.1:21080/v1",
    )
    cfg.voice.auto_pause_mobile_media = auto_pause_mobile_media
    auth_mgr = UiAuthManager(db=object(), ui_password=cfg.ui_password)
    bus = UiEventBus()
    dagu_proxy = DaguReverseProxy(cfg, auth_mgr)
    ctx = GatewayContext(
        config=cfg,
        db=cast(Any, object()),
        channel=cast(Any, object()),
        approvals=cast(Any, _FakeApprovals()),
        chat=None,
        asks=cast(Any, _FakeAsks()),
        informs=None,
        attachments=None,
        lifecycle=None,
        sessions=None,
        presence=None,
        routing=cast(Any, _FakeRouting(desktop)) if desktop is not None else None,
        workflows=None,
        media=None,
        event_bus=bus,
        ui_auth=auth_mgr,
        dagu_proxy=dagu_proxy,
        started_at=datetime.now(timezone.utc),
        pim=_FakePim() if include_pim else None,
    )

    connect_urls: list[str] = []
    target_upstream = upstream or _FakeUpstreamWs()

    async def fake_connect(url: str) -> _FakeUpstreamWs:
        connect_urls.append(url)
        return target_upstream

    app = Starlette(routes=voice_routes(ctx, upstream_connect=fake_connect))
    return app, auth_mgr, connect_urls


def test_resolve_realtime_upstream_url() -> None:
    assert (
        resolve_realtime_upstream_url("http://127.0.0.1:21080/v1")
        == "ws://127.0.0.1:21080/v1/realtime"
    )
    assert (
        resolve_realtime_upstream_url("http://127.0.0.1:21080")
        == "ws://127.0.0.1:21080/v1/realtime"
    )
    assert (
        resolve_realtime_upstream_url("https://127.0.0.1:21080/v1/")
        == "wss://127.0.0.1:21080/v1/realtime"
    )


def test_gateway_voice_ws_rejects_unauthenticated_and_cross_origin_before_accept() -> None:
    upstream = _FakeUpstreamWs()
    app, auth_mgr, connect_urls = _build_voice_test_app(upstream=upstream)

    raw_cookie, _session = asyncio.run(auth_mgr.create_session(auth_method="password"))

    with TestClient(app) as client:
        # 1. Missing session cookie -> rejected before accept
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                "/ui/voice/realtime",
                headers={"Origin": "http://testserver"},
            ):
                pass

        # 2. Invalid session cookie -> rejected before accept
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                "/ui/voice/realtime",
                headers={
                    "Origin": "http://testserver",
                    "Cookie": f"{auth_mgr.cookie_name}=invalid-token",
                },
            ):
                pass

        # 3. Valid cookie but cross-origin Origin -> rejected before accept (CSWSH defense)
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                "/ui/voice/realtime",
                headers={
                    "Origin": "https://evil.example",
                    "Cookie": f"{auth_mgr.cookie_name}={raw_cookie}",
                },
            ):
                pass

        # 4. Valid cookie but missing Origin -> rejected before accept
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                "/ui/voice/realtime",
                headers={"Cookie": f"{auth_mgr.cookie_name}={raw_cookie}"},
            ):
                pass

        # 5. Valid cookie + Origin but cross-site Sec-Fetch-Site -> rejected before accept
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                "/ui/voice/realtime",
                headers={
                    "Origin": "http://testserver",
                    "Sec-Fetch-Site": "cross-site",
                    "Cookie": f"{auth_mgr.cookie_name}={raw_cookie}",
                },
            ):
                pass

    # Upstream must NEVER have been connected on any rejected handshake
    assert connect_urls == []


def test_gateway_voice_ws_authenticates_pauses_media_injects_pim_and_relays() -> None:
    upstream = _FakeUpstreamWs(
        server_messages=[json.dumps({"type": "session.created", "session": {"id": "sess_1"}})]
    )
    desktop = _FakeDesktopBridge()
    app, auth_mgr, connect_urls = _build_voice_test_app(
        auto_pause_mobile_media=True,
        upstream=upstream,
        desktop=desktop,
        include_pim=True,
    )
    raw_cookie, _session = asyncio.run(auth_mgr.create_session(auth_method="password"))

    with TestClient(app) as client:
        with client.websocket_connect(
            "/ui/voice/realtime",
            headers={
                "Origin": "http://testserver",
                "Sec-Fetch-Site": "same-origin",
                "Cookie": f"{auth_mgr.cookie_name}={raw_cookie}",
            },
        ) as ws:
            first = ws.receive_json()
            assert first["type"] == "session.created"

            # Client -> upstream -> client bidirectional relay
            ws.send_json({"type": "ping.echo", "value": "hello-voice"})
            reply = ws.receive_json()
            assert reply == {"type": "pong.echo", "value": "hello-voice"}

    assert connect_urls == ["ws://127.0.0.1:21080/v1/realtime"]
    # GSConnect media_pause invoked only on connected phone
    assert desktop.calls == [("phone-1", "media_pause")]

    # First message sent upstream is initial session.update with PIM + Attention context
    assert len(upstream.sent) >= 2
    init_msg = json.loads(str(upstream.sent[0]))
    assert init_msg["type"] == "session.update"
    assert init_msg["session"]["voice"] == "af_heart"
    assert init_msg["session"]["language"] == "en"
    instr = init_msg["session"]["instructions"]
    assert "PIM today: 1 event(s), 3 unread email(s)" in instr
    assert "Design Sync" in instr
    assert "3 pending item(s)" in instr

    # Client disconnect propagated cleanly to upstream close
    assert upstream.closed is True


def test_gateway_voice_ws_respects_auto_pause_false() -> None:
    upstream = _FakeUpstreamWs(server_messages=[json.dumps({"type": "session.created"})])
    desktop = _FakeDesktopBridge()
    app, auth_mgr, _urls = _build_voice_test_app(
        auto_pause_mobile_media=False,
        upstream=upstream,
        desktop=desktop,
        include_pim=False,
    )
    raw_cookie, _session = asyncio.run(auth_mgr.create_session(auth_method="password"))

    with TestClient(app) as client:
        with client.websocket_connect(
            "/ui/voice/realtime",
            headers={
                "Origin": "http://testserver",
                "Cookie": f"{auth_mgr.cookie_name}={raw_cookie}",
            },
        ) as ws:
            assert ws.receive_json()["type"] == "session.created"

    assert desktop.calls == []
    assert upstream.closed is True


def test_gateway_voice_ws_loads_prompt_from_ssot_asset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """routes/voice.py loads voice-assistant.md via mypai.prompts.load_prompt_asset (no inline copy)."""
    custom_prompt = "CUSTOM_VOICE_SSOT_PROMPT_SENTINEL"
    (tmp_path / "voice-assistant.md").write_text(custom_prompt, encoding="utf-8")
    monkeypatch.setenv("MYPAI_PROMPTS_DIR", str(tmp_path))

    upstream = _FakeUpstreamWs(server_messages=[json.dumps({"type": "session.created"})])
    app, auth_mgr, _urls = _build_voice_test_app(
        auto_pause_mobile_media=False,
        upstream=upstream,
        include_pim=False,
    )
    raw_cookie, _session = asyncio.run(auth_mgr.create_session(auth_method="password"))
    with TestClient(app) as client:
        with client.websocket_connect(
            "/ui/voice/realtime",
            headers={
                "Origin": "http://testserver",
                "Cookie": f"{auth_mgr.cookie_name}={raw_cookie}",
            },
        ) as ws:
            assert ws.receive_json()["type"] == "session.created"

    init_msg = json.loads(str(upstream.sent[0]))
    assert custom_prompt in init_msg["session"]["instructions"]
