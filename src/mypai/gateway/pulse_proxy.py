"""Single-origin cookie-only reverse proxy for Pulse (/pulse/* -> loopback Pulse :31337)."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from typing import Any, cast
from urllib.parse import urlencode, urlparse

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.websockets import WebSocket, WebSocketDisconnect

from mypai.defaults import DEFAULT_PULSE_BASE_URL
from mypai.gateway.config import GatewayConfig
from mypai.gateway.ui_auth import UiAuthManager

log = logging.getLogger(__name__)

PULSE_MOUNT_PREFIX = "/pulse"
PULSE_STREAM_IDLE_TIMEOUT_SECONDS = 120.0

_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)

_STRIPPED_REQUEST_HEADERS = frozenset(
    {
        "host",
        "authorization",
        "cookie",
        "content-length",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
        "x-real-ip",
        "forwarded",
        "x-pulse-token",
    }
)

_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

_REWRITABLE_CONTENT_TYPES = (
    "text/html",
    "text/css",
    "application/javascript",
    "text/javascript",
    "application/x-javascript",
    "application/manifest+json",
)

# Next.js root-relative paths that must live under /pulse when served single-origin.
_NEXT_ATTR_PATH_RE = re.compile(
    r"""(?P<prefix>(?:href|src|action|data-href)\s*=\s*["'])/(?!pulse(?:/|$|["'?#]))(?P<rest>(?:_next/|api/|favicon|images/|assets/|manifest|icon|robots))""",
    re.IGNORECASE,
)
_NEXT_QUOTED_PATH_RE = re.compile(
    r"""(?P<quote>["'])/(?!pulse(?:/|$))(?P<rest>(?:_next/|api/))""",
)
_NEXT_CSS_URL_RE = re.compile(
    r"""url\(\s*(?P<quote>["']?)/(?!pulse(?:/|$))(?P<rest>(?:_next/|api/|images/|assets/|fonts/))""",
    re.IGNORECASE,
)


def _pulse_origin_and_host(pulse_url: str) -> tuple[str, str]:
    parsed = urlparse((pulse_url or DEFAULT_PULSE_BASE_URL).strip())
    scheme = parsed.scheme or "http"
    netloc = parsed.netloc or "127.0.0.1:31337"
    return f"{scheme}://{netloc}", netloc


def _resolve_pulse_token(config: GatewayConfig, explicit: str | None) -> str:
    if explicit is not None:
        return explicit.strip()
    cfg_tok = getattr(config, "pulse_token", None)
    if isinstance(cfg_tok, str) and cfg_tok.strip():
        return cfg_tok.strip()
    return (os.environ.get("MYPAI_PULSE_TOKEN") or os.environ.get("PULSE_TOKEN") or "").strip()


def _strip_mount_prefix(path: str, mount_prefix: str = PULSE_MOUNT_PREFIX) -> str:
    prefix = mount_prefix.rstrip("/")
    if path == prefix or path == f"{prefix}/":
        return "/"
    if path.startswith(f"{prefix}/"):
        return path[len(prefix) :]
    return path if path.startswith("/") else f"/{path}"


def rewrite_pulse_location(
    location: str,
    *,
    upstream_origin: str,
    mount_prefix: str = PULSE_MOUNT_PREFIX,
) -> str:
    """Rewrite upstream Location headers strictly under ``/pulse/*`` (blocks open redirects)."""
    raw = location.strip()
    if not raw:
        return ""
    prefix = mount_prefix.rstrip("/") or PULSE_MOUNT_PREFIX
    if "\\" in raw or any(ch in raw for ch in ("\r", "\n", "\x00")):
        return prefix

    parsed = urlparse(raw)
    origin_parsed = urlparse(upstream_origin.rstrip("/"))

    # Same-origin upstream absolute URL (exact scheme + netloc match; rejects userinfo/host suffix tricks)
    if (
        parsed.scheme
        and parsed.netloc
        and parsed.scheme.lower() == origin_parsed.scheme.lower()
        and parsed.netloc.lower() == origin_parsed.netloc.lower()
    ):
        rel = parsed.path or "/"
        if parsed.query:
            rel = f"{rel}?{parsed.query}"
        if parsed.fragment:
            rel = f"{rel}#{parsed.fragment}"
        if (
            rel == prefix
            or rel.startswith(f"{prefix}/")
            or rel.startswith(f"{prefix}?")
            or rel.startswith(f"{prefix}#")
        ):
            return rel
        return f"{prefix}{rel}" if rel.startswith("/") else f"{prefix}/{rel}"

    # Block external URLs, scheme-relative // redirects, and non-HTTP schemes (javascript:, data:, etc.)
    if parsed.scheme or parsed.netloc or raw.startswith("//"):
        return prefix

    if raw.startswith("/"):
        if (
            raw == prefix
            or raw.startswith(f"{prefix}/")
            or raw.startswith(f"{prefix}?")
            or raw.startswith(f"{prefix}#")
        ):
            return raw
        return f"{prefix}{raw}"

    # Relative path without leading slash: confine under /pulse/ unless it tries to traverse up
    if ".." in parsed.path.split("/"):
        return prefix
    return f"{prefix}/{raw.lstrip('/')}"


def rewrite_pulse_body(
    body: bytes,
    *,
    content_type: str,
    upstream_origin: str,
    mount_prefix: str = PULSE_MOUNT_PREFIX,
) -> bytes:
    """Rewrite Next.js ``basePath: '/pulse'`` asset/API references in HTML/CSS/JS responses."""
    ctype_low = (content_type or "").lower()
    if not any(token in ctype_low for token in _REWRITABLE_CONTENT_TYPES):
        return body
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return body

    prefix = mount_prefix.rstrip("/")
    origin = upstream_origin.rstrip("/")

    rewritten = text.replace(f"{origin}/", f"{prefix}/")
    rewritten = _NEXT_ATTR_PATH_RE.sub(rf"\g<prefix>{prefix}/\g<rest>", rewritten)
    rewritten = _NEXT_QUOTED_PATH_RE.sub(rf"\g<quote>{prefix}/\g<rest>", rewritten)
    rewritten = _NEXT_CSS_URL_RE.sub(rf"url(\g<quote>{prefix}/\g<rest>", rewritten)
    return rewritten.encode("utf-8")


def _has_bearer_auth(headers: Any) -> bool:
    raw = str(headers.get("authorization") or "").strip().lower()
    return raw.startswith("bearer ")


def _safe_ws_close_code(code: int | None) -> int:
    if isinstance(code, int) and (code == 1000 or 3000 <= code <= 4999):
        return code
    return 1000


async def _default_pulse_ws_connect(
    url: str,
    *,
    additional_headers: dict[str, str],
) -> Any:
    from websockets.asyncio.client import connect as ws_connect

    return await ws_connect(
        url,
        additional_headers=additional_headers,
        open_timeout=10.0,
        close_timeout=2.0,
        max_size=16 * 1024 * 1024,
    )


class PulseReverseProxy:
    """Cookie-only single-origin reverse proxy for Pulse (``/pulse/*`` -> ``127.0.0.1:31337``)."""

    def __init__(
        self,
        config: GatewayConfig,
        ui_auth: UiAuthManager,
        *,
        pulse_url: str | None = None,
        pulse_token: str | None = None,
        mount_prefix: str = PULSE_MOUNT_PREFIX,
        strip_prefix: bool = True,
        idle_timeout_seconds: float = PULSE_STREAM_IDLE_TIMEOUT_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
        ws_connect: Callable[..., Any] | None = None,
    ) -> None:
        self._cfg = config
        self._ui_auth = ui_auth
        raw_url = pulse_url or getattr(config.ui, "pulse_url", None) or DEFAULT_PULSE_BASE_URL
        self._upstream_origin, self._upstream_host = _pulse_origin_and_host(raw_url)
        self._pulse_token = _resolve_pulse_token(config, pulse_token)
        self._mount_prefix = mount_prefix.rstrip("/") or PULSE_MOUNT_PREFIX
        self._strip_prefix = strip_prefix
        self._idle_timeout_seconds = max(1.0, float(idle_timeout_seconds))
        self._transport = transport
        self._ws_connect = ws_connect or _default_pulse_ws_connect

    @property
    def upstream_origin(self) -> str:
        return self._upstream_origin

    @property
    def upstream_host(self) -> str:
        return self._upstream_host

    @property
    def idle_timeout_seconds(self) -> float:
        return self._idle_timeout_seconds

    def _make_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self._upstream_origin,
            timeout=httpx.Timeout(
                connect=10.0,
                read=self._idle_timeout_seconds,
                write=30.0,
                pool=10.0,
            ),
            follow_redirects=False,
            transport=self._transport,
        )

    def _build_upstream_headers(self, request_headers: Any) -> dict[str, str]:
        fwd_headers: dict[str, str] = {}
        for k, v in request_headers.items():
            lk = k.lower()
            if lk in _HOP_BY_HOP_HEADERS or lk in _STRIPPED_REQUEST_HEADERS:
                continue
            fwd_headers[k] = v
        # Force upstream loopback Host and inject server-side X-Pulse-Token.
        fwd_headers["Host"] = self._upstream_host
        if self._pulse_token:
            fwd_headers["X-Pulse-Token"] = self._pulse_token
        return fwd_headers

    def _target_path(self, path: str, query: str) -> str:
        upstream_path = (
            _strip_mount_prefix(path, self._mount_prefix) if self._strip_prefix else path
        )
        return f"{upstream_path}?{query}" if query else upstream_path

    async def handle(self, request: Request) -> Response:
        """Proxy an authenticated UI-cookie browser request under ``/pulse/*`` to Pulse."""
        if not self._cfg.ui.enabled:
            return JSONResponse({"error": "UI disabled"}, status_code=404)

        if not self._ui_auth.configured:
            return JSONResponse(
                {"error": "Gateway UI password is not configured (fail closed)"},
                status_code=503,
            )

        # Strictly reject Bearer tokens (cloud/agent sandboxes can never access Pulse).
        if _has_bearer_auth(request.headers):
            return JSONResponse(
                {"error": "Bearer authentication is forbidden on /pulse/*; UI session required"},
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )

        session = await self._ui_auth.validate_request_cookie(request)
        if session is None:
            accept = request.headers.get("accept", "")
            has_auth = bool(request.headers.get("authorization", "").strip())
            if request.method == "GET" and "text/html" in accept and not has_auth:
                return RedirectResponse(
                    url=f"/ui/login?{urlencode({'next': request.url.path})}",
                    status_code=303,
                    headers={"Cache-Control": "no-store"},
                )
            return JSONResponse(
                {"error": "UI session required"},
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )

        if request.method.upper() in _MUTATING_METHODS:
            origin_ok, reason = UiAuthManager.verify_same_origin(request)
            if not origin_ok:
                return JSONResponse(
                    {"error": reason},
                    status_code=403,
                    headers={"Cache-Control": "no-store"},
                )

        target_path = self._target_path(request.url.path, request.url.query)
        fwd_headers = self._build_upstream_headers(request.headers)
        body = await request.body() if request.method.upper() not in ("GET", "HEAD") else b""

        client = self._make_client()
        try:
            upstream_req = client.build_request(
                method=request.method,
                url=target_path,
                headers=fwd_headers,
                content=body if body else None,
            )
            upstream_resp = await client.send(upstream_req, stream=True)
        except httpx.HTTPError as exc:
            await client.aclose()
            log.warning("Pulse proxy upstream error for %s: %s", target_path, exc)
            return JSONResponse(
                {"error": f"Pulse upstream unreachable: {type(exc).__name__}"},
                status_code=502,
                headers={"Cache-Control": "no-store"},
            )

        resp_headers: dict[str, str] = {}
        for k, v in upstream_resp.headers.items():
            lk = k.lower()
            if lk in _HOP_BY_HOP_HEADERS or lk in (
                "www-authenticate",
                "content-length",
                "content-encoding",
                "set-cookie",
            ):
                continue
            if lk == "location":
                resp_headers["Location"] = rewrite_pulse_location(
                    v,
                    upstream_origin=self._upstream_origin,
                    mount_prefix=self._mount_prefix,
                )
                continue
            resp_headers[k] = v

        media_type = upstream_resp.headers.get("content-type") or ""
        is_sse = "text/event-stream" in media_type.lower()
        should_rewrite_body = (not is_sse) and any(
            tok in media_type.lower() for tok in _REWRITABLE_CONTENT_TYPES
        )

        if should_rewrite_body:
            try:
                raw_body = await upstream_resp.aread()
            finally:
                await upstream_resp.aclose()
                await client.aclose()
            rewritten = rewrite_pulse_body(
                raw_body,
                content_type=media_type,
                upstream_origin=self._upstream_origin,
                mount_prefix=self._mount_prefix,
            )
            return Response(
                content=rewritten,
                status_code=upstream_resp.status_code,
                headers=resp_headers,
                media_type=media_type or None,
            )

        if is_sse:
            resp_headers["Cache-Control"] = "no-cache"
            resp_headers["X-Accel-Buffering"] = "no"

        async def _stream_body() -> AsyncIterator[bytes]:
            try:
                async for chunk in upstream_resp.aiter_bytes():
                    yield chunk
            except httpx.ReadTimeout:
                log.debug("Pulse proxy stream idle timeout reached for %s", target_path)
            finally:
                await upstream_resp.aclose()
                await client.aclose()

        return StreamingResponse(
            _stream_body(),
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=media_type or None,
        )

    async def handle_websocket(self, websocket: WebSocket) -> None:
        """Proxy an authenticated UI-cookie WebSocket under ``/pulse/*`` to Pulse."""
        if not self._cfg.ui.enabled or not self._ui_auth.configured:
            await websocket.close(code=1008)
            return

        if _has_bearer_auth(websocket.headers):
            await websocket.close(code=1008)
            return

        session = await self._ui_auth.validate_request_cookie(cast(Any, websocket))
        if session is None:
            await websocket.close(code=1008)
            return

        from mypai.gateway.routes.voice import verify_ws_same_origin

        origin_ok, reason = verify_ws_same_origin(websocket)
        if not origin_ok:
            log.warning("Rejected /pulse WebSocket handshake: %s", reason)
            await websocket.close(code=1008)
            return

        await websocket.accept()

        parsed = urlparse(self._upstream_origin)
        ws_scheme = "wss" if parsed.scheme == "https" else "ws"
        target_path = self._target_path(websocket.url.path, websocket.url.query)
        upstream_url = f"{ws_scheme}://{self._upstream_host}{target_path}"
        extra_headers: dict[str, str] = {"Host": self._upstream_host}
        if self._pulse_token:
            extra_headers["X-Pulse-Token"] = self._pulse_token

        try:
            upstream = await self._ws_connect(upstream_url, additional_headers=extra_headers)
        except Exception as exc:
            log.warning("Could not connect Pulse upstream WS %s: %s", upstream_url, exc)
            with suppress(Exception):
                await websocket.close(code=1011)
            return

        client_close_code: int | None = None
        upstream_close_code: int | None = None

        async def _client_to_upstream() -> None:
            nonlocal client_close_code
            try:
                while True:
                    msg = await asyncio.wait_for(
                        websocket.receive(),
                        timeout=self._idle_timeout_seconds,
                    )
                    msg_type = msg.get("type")
                    if msg_type == "websocket.disconnect":
                        client_close_code = _safe_ws_close_code(msg.get("code"))
                        return
                    if msg.get("text") is not None:
                        await upstream.send(msg["text"])
                    elif msg.get("bytes") is not None:
                        await upstream.send(msg["bytes"])
            except asyncio.TimeoutError:
                client_close_code = 1000
            except WebSocketDisconnect as exc:
                client_close_code = _safe_ws_close_code(exc.code)
            except Exception as exc:
                log.debug("Pulse WS client->upstream ended: %s", exc)
                client_close_code = 1000

        async def _upstream_to_client() -> None:
            nonlocal upstream_close_code
            try:
                while True:
                    frame = await asyncio.wait_for(
                        upstream.recv(),
                        timeout=self._idle_timeout_seconds,
                    )
                    if isinstance(frame, str):
                        await websocket.send_text(frame)
                    elif isinstance(frame, (bytes, bytearray)):
                        await websocket.send_bytes(bytes(frame))
            except asyncio.TimeoutError:
                upstream_close_code = 1000
            except StopAsyncIteration:
                upstream_close_code = 1000
            except Exception as exc:
                log.debug("Pulse WS upstream->client ended: %s", exc)
                upstream_close_code = _safe_ws_close_code(getattr(upstream, "close_code", 1000))

        t_c2u = asyncio.create_task(_client_to_upstream())
        t_u2c = asyncio.create_task(_upstream_to_client())
        try:
            done, pending = await asyncio.wait(
                {t_c2u, t_u2c},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                with suppress(Exception):
                    task.result()
        finally:
            if client_close_code is not None:
                with suppress(Exception):
                    await upstream.close(code=_safe_ws_close_code(client_close_code))
            else:
                with suppress(Exception):
                    await upstream.close(code=1000)
                with suppress(Exception):
                    await websocket.close(code=_safe_ws_close_code(upstream_close_code))


__all__ = [
    "PULSE_MOUNT_PREFIX",
    "PULSE_STREAM_IDLE_TIMEOUT_SECONDS",
    "PulseReverseProxy",
    "rewrite_pulse_body",
    "rewrite_pulse_location",
]
