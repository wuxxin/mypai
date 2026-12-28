"""Unit tests for single-origin cookie-only PulseReverseProxy (/pulse/* -> :31337)."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from mypai.gateway.config import GatewayConfig
from mypai.gateway.pulse_proxy import (
    PULSE_STREAM_IDLE_TIMEOUT_SECONDS,
    PulseReverseProxy,
    rewrite_pulse_body,
    rewrite_pulse_location,
)
from mypai.gateway.ui_auth import UiAuthManager


class _FakeWebSocketUpstream:
    """In-memory bidirectional fake upstream WS matching websockets.asyncio client API."""

    def __init__(self, initial_frames: list[str | bytes]) -> None:
        self.received: list[str | bytes] = []
        self._incoming: asyncio.Queue[str | bytes] = asyncio.Queue()
        for frame in initial_frames:
            self._incoming.put_nowait(frame)
        self.closed = False
        self.close_code = 1000

    async def send(self, data: str | bytes) -> None:
        self.received.append(data)
        if isinstance(data, str):
            await self._incoming.put(f"echo:{data}")
        else:
            await self._incoming.put(b"bin:" + data)

    async def recv(self) -> str | bytes:
        return await self._incoming.get()

    async def close(self, code: int = 1000) -> None:
        self.closed = True
        self.close_code = code


def _make_pulse_client(
    handler: Any,
    *,
    ui_password: str = "pulse-ui-secret",
    pulse_token: str = "secret-pulse-tok",
    ws_connect: Any = None,
) -> tuple[TestClient, UiAuthManager, PulseReverseProxy]:
    cfg = GatewayConfig(ui_password=ui_password)
    ui_auth = UiAuthManager(db=object(), ui_password=ui_password)
    proxy = PulseReverseProxy(
        cfg,
        ui_auth,
        pulse_url="http://127.0.0.1:31337",
        pulse_token=pulse_token,
        transport=httpx.MockTransport(handler),
        ws_connect=ws_connect,
    )
    methods = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
    app = Starlette(
        routes=[
            Route("/pulse", proxy.handle, methods=methods),
            Route("/pulse/{path:path}", proxy.handle, methods=methods),
            WebSocketRoute("/pulse", proxy.handle_websocket),
            WebSocketRoute("/pulse/{path:path}", proxy.handle_websocket),
        ]
    )
    return TestClient(app), ui_auth, proxy


def _set_valid_cookie(client: TestClient, ui_auth: UiAuthManager) -> None:
    raw_token, _session = asyncio.run(ui_auth.create_session(auth_method="password"))
    client.cookies.set(ui_auth.cookie_name, raw_token)


def test_pulse_rewrite_helpers_avoid_double_prefixing() -> None:
    origin = "http://127.0.0.1:31337"
    assert rewrite_pulse_location("/dashboard", upstream_origin=origin) == "/pulse/dashboard"
    assert rewrite_pulse_location("/pulse/dashboard", upstream_origin=origin) == "/pulse/dashboard"
    assert (
        rewrite_pulse_location("http://127.0.0.1:31337/api/telos", upstream_origin=origin)
        == "/pulse/api/telos"
    )
    assert (
        rewrite_pulse_location("http://127.0.0.1:31337/pulse/telos", upstream_origin=origin)
        == "/pulse/telos"
    )
    # External and scheme-relative redirects are strictly confined to /pulse (anti open-redirect)
    assert rewrite_pulse_location("https://external.example/ok", upstream_origin=origin) == "/pulse"
    assert rewrite_pulse_location("//external.example/phish", upstream_origin=origin) == "/pulse"
    assert (
        rewrite_pulse_location("http://127.0.0.1:31337@evil.example/pwn", upstream_origin=origin)
        == "/pulse"
    )
    assert (
        rewrite_pulse_location("http://127.0.0.1:31337.evil.example/pwn", upstream_origin=origin)
        == "/pulse"
    )
    assert rewrite_pulse_location("javascript:alert(1)", upstream_origin=origin) == "/pulse"

    html = (
        b'<link href="/_next/static/app.css" />'
        b'<script src="/_next/static/chunk.js"></script>'
        b'<script src="/pulse/_next/static/already.js"></script>'
        b'<a href="/api/telos">API</a>'
        b'<img src="http://127.0.0.1:31337/logo.png" />'
    )
    rewritten = rewrite_pulse_body(html, content_type="text/html", upstream_origin=origin).decode(
        "utf-8"
    )
    assert 'href="/pulse/_next/static/app.css"' in rewritten
    assert 'src="/pulse/_next/static/chunk.js"' in rewritten
    assert 'src="/pulse/_next/static/already.js"' in rewritten
    assert "/pulse/pulse/" not in rewritten
    assert 'href="/pulse/api/telos"' in rewritten
    assert 'src="/pulse/logo.png"' in rewritten


def test_pulse_proxy_cookie_auth_and_bearer_rejection() -> None:
    upstream_hits = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal upstream_hits
        upstream_hits += 1
        return httpx.Response(200, json={"ok": True})

    client, ui_auth, _proxy = _make_pulse_client(handler)

    # Unauthenticated API call -> 401
    assert client.get("/pulse/api/telos").status_code == 401
    # Unauthenticated browser HTML GET -> 303 redirect to login
    r_html = client.get("/pulse/telos", headers={"Accept": "text/html"}, follow_redirects=False)
    assert r_html.status_code == 303
    assert r_html.headers["location"].startswith("/ui/login?next=")

    # Bearer token rejected with 401 (no redirect)
    r_bearer = client.get(
        "/pulse/api/telos",
        headers={"Authorization": "Bearer tok-admin", "Accept": "text/html"},
        follow_redirects=False,
    )
    assert r_bearer.status_code == 401
    assert upstream_hits == 0

    # Even with a valid UI cookie, Bearer Authorization header is rejected with 401
    _set_valid_cookie(client, ui_auth)
    assert (
        client.get("/pulse/api/telos", headers={"Authorization": "Bearer tok-admin"}).status_code
        == 401
    )
    assert upstream_hits == 0

    # Valid UI cookie alone succeeds
    assert client.get("/pulse/api/telos").status_code == 200
    assert upstream_hits == 1


def test_pulse_proxy_header_sanitization_token_injection_and_asset_rewrite() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if request.url.path == "/redirect-me":
            return httpx.Response(302, headers={"Location": "/telos/home"})
        if request.url.path == "/events":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content=b'event: tick\ndata: {"ok":true}\n\n',
            )
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html; charset=utf-8", "WWW-Authenticate": "Basic"},
            content=b'<html><script src="/_next/static/main.js"></script></html>',
        )

    client, ui_auth, proxy = _make_pulse_client(handler, pulse_token="server-pulse-secret")
    assert proxy.idle_timeout_seconds == PULSE_STREAM_IDLE_TIMEOUT_SECONDS == 120.0
    _set_valid_cookie(client, ui_auth)

    resp = client.get(
        "/pulse/dashboard?tab=telos",
        headers={
            "X-Forwarded-For": "203.0.113.99",
            "X-Real-IP": "203.0.113.99",
            "X-Pulse-Token": "spoofed-client-token",
        },
    )
    assert resp.status_code == 200
    assert 'src="/pulse/_next/static/main.js"' in resp.text
    assert "www-authenticate" not in {k.lower() for k in resp.headers}

    req = captured[0]
    assert req.url.path == "/dashboard"
    assert req.url.query == b"tab=telos"
    assert req.headers["host"] == "127.0.0.1:31337"
    assert req.headers["x-pulse-token"] == "server-pulse-secret"
    assert "x-forwarded-for" not in req.headers
    assert "x-real-ip" not in req.headers
    assert "cookie" not in req.headers
    assert "authorization" not in req.headers

    # Redirect rewriting keeps browser single-origin under /pulse
    r_redir = client.get("/pulse/redirect-me", follow_redirects=False)
    assert r_redir.status_code == 302
    assert r_redir.headers["location"] == "/pulse/telos/home"

    # SSE response disables buffering
    r_sse = client.get("/pulse/events")
    assert r_sse.status_code == 200
    assert r_sse.headers.get("x-accel-buffering") == "no"
    assert r_sse.headers.get("cache-control") == "no-cache"
    assert 'data: {"ok":true}' in r_sse.text

    # Mutating POST requires same-origin headers
    assert client.post("/pulse/api/ask", json={"q": "hi"}).status_code == 403
    assert (
        client.post(
            "/pulse/api/ask",
            json={"q": "hi"},
            headers={"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/pulse/api/ask",
            json={"q": "hi"},
            headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
        ).status_code
        == 200
    )


def test_pulse_proxy_websocket_cookie_same_origin_and_relay() -> None:
    ws_calls: list[tuple[str, dict[str, str]]] = []
    fake_upstream = _FakeWebSocketUpstream(["welcome"])

    async def fake_ws_connect(url: str, *, additional_headers: dict[str, str]) -> Any:
        ws_calls.append((url, dict(additional_headers)))
        return fake_upstream

    def http_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    client, ui_auth, _proxy = _make_pulse_client(
        http_handler,
        pulse_token="ws-pulse-secret",
        ws_connect=fake_ws_connect,
    )

    # Unauthenticated WS rejected before accept
    with pytest.raises(WebSocketDisconnect) as exc_unauth:
        with client.websocket_connect("/pulse/ws/live"):
            pass
    assert exc_unauth.value.code == 1008

    _set_valid_cookie(client, ui_auth)

    # Bearer token rejected on WS even with valid cookie
    with pytest.raises(WebSocketDisconnect) as exc_bearer:
        with client.websocket_connect(
            "/pulse/ws/live",
            headers={
                "Authorization": "Bearer tok-admin",
                "Origin": "http://testserver",
                "Sec-Fetch-Site": "same-origin",
            },
        ):
            pass
    assert exc_bearer.value.code == 1008

    # Cross-origin WS rejected
    with pytest.raises(WebSocketDisconnect) as exc_origin:
        with client.websocket_connect(
            "/pulse/ws/live",
            headers={"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"},
        ):
            pass
    assert exc_origin.value.code == 1008

    # Valid cookie + same-origin relays text & binary with forced Host + X-Pulse-Token
    with client.websocket_connect(
        "/pulse/ws/live?stream=1",
        headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
    ) as ws:
        assert ws.receive_text() == "welcome"
        ws.send_text("ping")
        assert ws.receive_text() == "echo:ping"
        ws.send_bytes(b"\x01\x02")
        assert ws.receive_bytes() == b"bin:\x01\x02"

    assert len(ws_calls) == 1
    assert ws_calls[0][0] == "ws://127.0.0.1:31337/ws/live?stream=1"
    assert ws_calls[0][1] == {
        "Host": "127.0.0.1:31337",
        "X-Pulse-Token": "ws-pulse-secret",
    }
