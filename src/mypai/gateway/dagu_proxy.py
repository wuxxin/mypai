"""Authenticated cookie-only reverse proxy for Dagu (/dagu/* -> configured Dagu upstream)."""

from __future__ import annotations

import base64
import logging
from collections.abc import AsyncIterator
from urllib.parse import urlparse

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response, StreamingResponse

from mypai.gateway.config import GatewayConfig
from mypai.gateway.ui_auth import UiAuthManager

log = logging.getLogger(__name__)

DAGU_MOUNT_PREFIX = "/dagu"
DAGU_STREAM_IDLE_TIMEOUT_SECONDS = 120.0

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
    }
)

_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _build_basic_auth_header(username: str, password: str) -> str:
    raw = f"{username}:{password}".encode()
    return f"Basic {base64.b64encode(raw).decode('ascii')}"


def _dagu_origin(dagu_base_url: str) -> str:
    """Return scheme://netloc of the configured Dagu upstream."""
    parsed = urlparse(dagu_base_url)
    return f"{parsed.scheme}://{parsed.netloc}"


def _dagu_host(dagu_base_url: str) -> str:
    """Return netloc of the configured Dagu upstream."""
    parsed = urlparse(dagu_base_url)
    return parsed.netloc


def _has_bearer_auth(request: Request) -> bool:
    raw = request.headers.get("authorization", "").strip().lower()
    return raw.startswith("bearer ")


def rewrite_dagu_location(
    location: str,
    *,
    upstream_origin: str,
    mount_prefix: str = DAGU_MOUNT_PREFIX,
) -> str:
    """Rewrite upstream Location headers strictly under ``/dagu/*`` (blocks open redirects)."""
    raw = location.strip()
    if not raw:
        return ""
    prefix = mount_prefix.rstrip("/") or DAGU_MOUNT_PREFIX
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
        if ".." in (parsed.path or "").split("/"):
            return prefix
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

    if ".." in parsed.path.split("/"):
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

    return f"{prefix}/{raw.lstrip('/')}"


class DaguReverseProxy:
    """Forwards /dagu/* Principal UI-cookie requests to Dagu with server-side Basic Auth."""

    def __init__(
        self,
        config: GatewayConfig,
        ui_auth: UiAuthManager,
        *,
        idle_timeout_seconds: float = DAGU_STREAM_IDLE_TIMEOUT_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._cfg = config
        self._ui_auth = ui_auth
        self._upstream_origin = _dagu_origin(config.dagu_base_url)
        self._upstream_host = _dagu_host(config.dagu_base_url)
        self._idle_timeout_seconds = max(1.0, float(idle_timeout_seconds))
        self._transport = transport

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

    async def handle(self, request: Request) -> Response:
        """Proxy an authenticated UI-cookie Principal request under /dagu or /dagu/* to Dagu."""
        if not self._cfg.ui.enabled:
            return JSONResponse({"error": "UI disabled"}, status_code=404)

        if not self._ui_auth.configured:
            return JSONResponse(
                {"error": "Gateway UI password is not configured (fail closed)"},
                status_code=503,
            )

        # Strictly reject Bearer tokens (Principal UI-cookie backhatch only).
        if _has_bearer_auth(request):
            return JSONResponse(
                {"error": "Bearer authentication is forbidden on /dagu/*; UI session required"},
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )

        session = await self._ui_auth.validate_request_cookie(request)
        if session is None:
            accept = request.headers.get("accept", "")
            has_auth = bool(request.headers.get("authorization", "").strip())
            if request.method == "GET" and "text/html" in accept and not has_auth:
                return RedirectResponse(url="/ui/login?next=/dagu", status_code=303)
            return JSONResponse(
                {"error": "UI session required"},
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )

        if request.method.upper() in _MUTATING_METHODS:
            origin_ok, reason = UiAuthManager.verify_same_origin(request)
            if not origin_ok:
                return JSONResponse({"error": reason}, status_code=403)

        path = request.url.path
        query = request.url.query
        target_path = f"{path}?{query}" if query else path

        fwd_headers: dict[str, str] = {}
        for k, v in request.headers.items():
            lk = k.lower()
            if lk in _HOP_BY_HOP_HEADERS or lk in _STRIPPED_REQUEST_HEADERS:
                continue
            fwd_headers[k] = v

        if self._upstream_host:
            fwd_headers["Host"] = self._upstream_host

        # Inject server-side Basic Auth; never forward Gateway cookies or agent Bearer tokens.
        if self._cfg.dagu_auth_password:
            fwd_headers["Authorization"] = _build_basic_auth_header(
                self._cfg.dagu_auth_user,
                self._cfg.dagu_auth_password,
            )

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
            log.warning("Dagu proxy upstream error for %s: %s", target_path, type(exc).__name__)
            return JSONResponse(
                {"error": f"Dagu upstream unreachable: {type(exc).__name__}"},
                status_code=502,
            )

        resp_headers: dict[str, str] = {}
        for k, v in upstream_resp.headers.items():
            lk = k.lower()
            # Never forward WWW-Authenticate or upstream Set-Cookie headers
            if lk in _HOP_BY_HOP_HEADERS or lk in (
                "www-authenticate",
                "content-length",
                "content-encoding",
                "set-cookie",
            ):
                continue
            if lk == "location":
                rewritten_loc = rewrite_dagu_location(
                    v,
                    upstream_origin=self._upstream_origin,
                    mount_prefix=DAGU_MOUNT_PREFIX,
                )
                if rewritten_loc:
                    resp_headers["Location"] = rewritten_loc
                continue
            resp_headers[k] = v

        media_type = upstream_resp.headers.get("content-type")
        is_sse = bool(media_type and "text/event-stream" in media_type.lower())
        if is_sse:
            resp_headers["Cache-Control"] = "no-cache"
            resp_headers["X-Accel-Buffering"] = "no"

        async def _stream_body() -> AsyncIterator[bytes]:
            try:
                async for chunk in upstream_resp.aiter_bytes():
                    yield chunk
            except httpx.ReadTimeout:
                log.debug("Dagu proxy stream idle timeout reached for %s", target_path)
            finally:
                await upstream_resp.aclose()
                await client.aclose()

        return StreamingResponse(
            _stream_body(),
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=media_type,
        )


__all__ = [
    "DAGU_MOUNT_PREFIX",
    "DAGU_STREAM_IDLE_TIMEOUT_SECONDS",
    "DaguReverseProxy",
    "rewrite_dagu_location",
]
