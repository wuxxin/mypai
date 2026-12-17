"""Starlette HTTP API and interactive Control Plane Web UI for mypai-principal-gateway (127.0.0.1:22085)."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode, urlparse

from pydantic import BaseModel, Field, ValidationError, field_validator
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Route

from mypai.gateway.approvals import ApprovalService
from mypai.gateway.backends import ChatController, WorkflowTrigger
from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.config import GatewayConfig
from mypai.gateway.dagu_proxy import DaguReverseProxy
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.events import UiEventBus
from mypai.gateway.formatting import (
    format_markdown_for_signal,
    format_spoiler_block,
    format_structured_card,
)
from mypai.gateway.media import MediaPipeline
from mypai.gateway.polls import PollService
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.routing import PrincipalRoutingEngine
from mypai.gateway.sessions import NamedSessionManager, SessionDisabledError
from mypai.gateway.ui import build_overview, render_control_plane_html, render_login_html
from mypai.gateway.ui_auth import UiAuthManager, UiSession, sanitize_next_path

CallerType = Literal["workflow", "interactive-terminal", "headless-harness", "interactive-gui"]
LlmOrigin = Literal["cloud", "local"]

log = logging.getLogger(__name__)

_RESERVED_METADATA_KEYS: frozenset[str] = frozenset(
    {"system_op", "delegation_verdict", "was_parked", "desktop_answers", "approver"}
)
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_BRIDGE_CALLBACK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^/v1/approvals/[^/]+/resolve$"),
    re.compile(r"^/v1/asks/[^/]+/answer$"),
    re.compile(r"^/v1/presence/desktop$"),
    re.compile(r"^/v1/desktop/dismissed$"),
    re.compile(r"^/v1/ui/tickets$"),
)


def _strip_reserved_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in metadata.items() if k not in _RESERVED_METADATA_KEYS}


def _validate_callback_url(url: str | None) -> str | None:
    if url is None:
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme == "dagu":
        parts = [p for p in (parsed.netloc, *parsed.path.split("/")) if p]
        if len(parts) < 3 or any(p in (".", "..") for p in parts):
            raise ValueError("Invalid dagu:// callback_url (expected dagu://<dag>/<run>/<step>)")
        return cleaned
    if parsed.scheme == "http" and (parsed.hostname or "").lower() in _LOOPBACK_HOSTS:
        return cleaned
    raise ValueError("callback_url must use dagu:// or loopback http:// (127.0.0.1/localhost/::1)")


def _validate_notification_attachment(raw_path: str, *, config: GatewayConfig) -> str:
    try:
        resolved = Path(raw_path).expanduser().resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"Attachment not found or unreadable: {raw_path}") from exc
    if not resolved.is_file():
        raise ValueError(f"Attachment is not a regular file: {raw_path}")
    allowed_roots = (
        (Path.home() / "agent-shared").resolve(),
        config.inbox_dir.expanduser().resolve(),
        config.syncthing.inbox_dir.expanduser().resolve(),
    )
    if not any(resolved == root or root in resolved.parents for root in allowed_roots):
        raise ValueError(
            "Attachment path must reside under ~/agent-shared, gateway inbox_dir, or syncthing inbox_dir"
        )
    size = resolved.stat().st_size
    if size > config.max_attachment_bytes:
        raise ValueError(
            f"Attachment exceeds max_attachment_bytes ({size} > {config.max_attachment_bytes})"
        )
    return str(resolved)


class NotificationRequest(BaseModel):
    text: str = ""
    mode: Literal["text", "markdown", "structured"] = "text"
    title: str | None = None
    description: str = ""
    icon: str = ""
    fields: dict[str, str] = Field(default_factory=dict)
    footer: str = ""
    spoiler: str = ""
    markdown: bool = False
    attachments: list[str] = Field(default_factory=list)
    voice_text: str = ""
    voice: str | None = None
    voice_model: str | None = None
    idempotency_key: str | None = None
    source: str = "api"
    priority: Literal["normal", "high"] = "normal"
    a2ui: dict[str, Any] | None = None
    ui_surface: dict[str, Any] | None = None
    caller_type: CallerType | None = None
    llm: LlmOrigin | None = None
    session_id: str | None = None
    session_title: str | None = None


class AskCreateRequest(BaseModel):
    source: str = "api"
    question: str = Field(min_length=1)
    options: list[str] = Field(default_factory=list)
    allow_multiple: bool = False
    free_text: bool = False
    default_option: str | None = None
    mode: Literal["wait", "async"] = "wait"
    ttl_seconds: int | None = Field(default=None, ge=5, le=86400)
    idempotency_key: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    a2ui: dict[str, Any] | None = None
    ui_surface: dict[str, Any] | None = None
    caller_type: CallerType | None = None
    llm: LlmOrigin | None = None
    session_id: str | None = None
    session_title: str | None = None


class ApprovalCreateRequest(BaseModel):
    source: str = "api"
    title: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    risk: Literal["normal", "high"] = "normal"
    mode: Literal["wait", "async"] = "wait"
    ttl_seconds: int | None = Field(default=None, ge=5, le=86400)
    callback_url: str | None = None
    action_hash: str | None = None
    idempotency_key: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    caller_type: CallerType | None = None
    llm: LlmOrigin | None = None
    session_id: str | None = None
    session_title: str | None = None

    @field_validator("callback_url")
    @classmethod
    def _check_callback_url(cls, v: str | None) -> str | None:
        return _validate_callback_url(v)


class ApprovalResolveRequest(BaseModel):
    decision: Literal["approved", "denied", "cancelled"]
    resolved_by: str = "api"
    note: str | None = None


class ConversationStartRequest(BaseModel):
    source: str = "lifeos"
    topic: str = Field(min_length=1)
    message: str = Field(min_length=1)
    markdown: bool = True
    context_ref: dict[str, Any] = Field(default_factory=dict)
    ttl_seconds: int | None = Field(default=None, ge=60, le=604800)
    idempotency_key: str | None = None
    caller_type: CallerType | None = None
    llm: LlmOrigin | None = None
    session_id: str | None = None
    session_title: str | None = None


class ReactionRequest(BaseModel):
    emoji: str = Field(min_length=1)
    target_ts: int | None = None
    remove: bool = False


class SystemRestartRequest(BaseModel):
    unit: str = Field(min_length=1)
    source: str = "agent:/system"
    caller_type: CallerType | None = None
    llm: LlmOrigin | None = None
    session_id: str | None = None
    session_title: str | None = None


class SystemUpgradeRequest(BaseModel):
    target: str = "mypai"
    source: str = "agent:/system"
    caller_type: CallerType | None = None
    llm: LlmOrigin | None = None
    session_id: str | None = None
    session_title: str | None = None


class SessionSendRequest(BaseModel):
    message: str = Field(min_length=1)
    mode: Literal["prompt", "steer", "follow_up"] = "prompt"
    wait_reply: bool = True
    timeout_s: int = Field(default=120, ge=5, le=1800)


class DesktopPresenceUpdateRequest(BaseModel):
    active: bool
    idle_ms: int = Field(default=0, ge=0)
    locked: bool = False
    dnd: bool = False
    connected: bool = True


class ManualDndRequest(BaseModel):
    enabled: bool
    duration_seconds: float | None = Field(default=None, ge=1.0, le=86400.0)


class AskAnswerRequest(BaseModel):
    selected_options: list[str] = Field(default_factory=list)
    answer: str | None = None
    answers: dict[str, Any] = Field(default_factory=dict)
    resolved_by: str = "desktop"


class DesktopDismissedRequest(BaseModel):
    request_id: str = Field(min_length=1)
    kind: Literal["approval", "ask"] = "approval"
    notification_id: int | None = None


_VALID_CALLER_TYPES = frozenset(
    {"workflow", "interactive-terminal", "headless-harness", "interactive-gui"}
)
_VALID_LLM_ORIGINS = frozenset({"cloud", "local"})


def _resolve_caller_meta(
    request: Request,
    *,
    source: str,
    caller_type: str | None,
    llm: str | None,
    default_source: str = "api",
) -> tuple[str, str | None, str | None]:
    eff_source = source
    hdr_source = request.headers.get("x-mypai-caller-source", "").strip()
    if hdr_source and (not eff_source or eff_source == default_source):
        eff_source = hdr_source
    eff_type = caller_type
    if not eff_type:
        hdr_type = request.headers.get("x-mypai-caller-type", "").strip()
        if hdr_type in _VALID_CALLER_TYPES:
            eff_type = hdr_type
    eff_llm = llm
    if not eff_llm:
        hdr_llm = request.headers.get("x-mypai-caller-llm", "").strip()
        if hdr_llm in _VALID_LLM_ORIGINS:
            eff_llm = hdr_llm
    return eff_source, eff_type, eff_llm


def _resolve_session_meta(
    request: Request,
    *,
    session_id: str | None = None,
    session_title: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> tuple[str | None, str | None]:
    raw_sid = session_id or request.headers.get("x-mypai-session-id")
    if not raw_sid and isinstance(metadata, dict):
        meta_sid = metadata.get("session_id")
        if isinstance(meta_sid, str):
            raw_sid = meta_sid
    eff_sid = raw_sid.strip()[:128] if isinstance(raw_sid, str) and raw_sid.strip() else None

    raw_title = session_title or request.headers.get("x-mypai-session-title")
    if not raw_title and isinstance(metadata, dict):
        meta_title = metadata.get("session_title")
        if isinstance(meta_title, str):
            raw_title = meta_title
    eff_title = (
        " ".join(raw_title.split())[:200]
        if isinstance(raw_title, str) and raw_title.strip()
        else None
    )
    return eff_sid, eff_title


def _resolve_ui_surface(
    a2ui: dict[str, Any] | None,
    ui_surface: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if ui_surface is not None:
        return ui_surface
    return a2ui


class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Require Authorization: Bearer <token> on /v1/* routes; bridge callback routes require bridge-only token."""

    def __init__(
        self,
        app: Any,
        *,
        token: str,
        bridge_callback_token: str | None = None,
        bridge_callback_token_path: Path | None = None,
    ) -> None:
        super().__init__(app)
        self._token = token
        self._bridge_token_override = (bridge_callback_token or "").strip()
        self._bridge_token_path = bridge_callback_token_path
        self._cached_bridge_mtime: tuple[int, int] | None = None
        self._cached_bridge_token: str = ""

    def _current_bridge_token(self) -> str:
        if self._bridge_token_override:
            return self._bridge_token_override
        if self._bridge_token_path is None:
            return ""
        try:
            st = self._bridge_token_path.stat()
            sig = (st.st_mtime_ns, st.st_size)
            if sig != self._cached_bridge_mtime:
                self._cached_bridge_token = self._bridge_token_path.read_text(
                    encoding="utf-8"
                ).strip()
                self._cached_bridge_mtime = sig
            return self._cached_bridge_token
        except OSError:
            self._cached_bridge_mtime = None
            self._cached_bridge_token = ""
            return ""

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        path = request.url.path
        if (
            path == "/health"
            or path == "/ui"
            or path.startswith("/ui/")
            or path == "/dagu"
            or path.startswith("/dagu/")
        ):
            return await call_next(request)

        is_bridge_only = request.method == "POST" and any(
            pat.match(path) for pat in _BRIDGE_CALLBACK_PATTERNS
        )
        if is_bridge_only:
            bridge_tok = self._current_bridge_token()
            if not bridge_tok:
                return JSONResponse(
                    {"error": "Desktop bridge callback token is not configured (fail closed)"},
                    status_code=503,
                )
            auth = request.headers.get("authorization", "")
            prefix = "Bearer "
            if not auth.startswith(prefix):
                return JSONResponse({"error": "Missing Bearer token"}, status_code=401)
            supplied = auth[len(prefix) :].strip()
            if not hmac.compare_digest(supplied, bridge_tok):
                return JSONResponse(
                    {"error": "Bridge callback route requires desktop-bridge token"},
                    status_code=403,
                )
            return await call_next(request)

        if not self._token:
            return JSONResponse(
                {"error": "Gateway bearer token is not configured (fail closed)"},
                status_code=503,
            )
        auth = request.headers.get("authorization", "")
        prefix = "Bearer "
        if not auth.startswith(prefix):
            return JSONResponse({"error": "Missing Bearer token"}, status_code=401)
        supplied = auth[len(prefix) :].strip()
        if hmac.compare_digest(supplied, self._token):
            return await call_next(request)
        if path in ("/v1/park", "/v1/unpark") and request.method == "POST":
            bridge_tok = self._current_bridge_token()
            if bridge_tok and hmac.compare_digest(supplied, bridge_tok):
                return await call_next(request)
        return JSONResponse({"error": "Invalid Bearer token"}, status_code=403)


def create_http_app(
    *,
    config: GatewayConfig,
    db: GatewayDatabase,
    channel: ChannelAdapter,
    approvals: ApprovalService,
    chat: ChatController,
    polls: PollService | None = None,
    sessions: NamedSessionManager | None = None,
    presence: PrincipalPresenceState | None = None,
    routing: PrincipalRoutingEngine | None = None,
    workflows: WorkflowTrigger | None = None,
    media: MediaPipeline | None = None,
    event_bus: UiEventBus | None = None,
    ui_auth: UiAuthManager | None = None,
    dagu_proxy_transport: Any = None,
    probe_external_overview: bool = True,
    bridge_callback_token: str | None = None,
    bridge_callback_token_path: Path | None = None,
    lifespan: Any = None,
) -> Starlette:
    """Build the Starlette ASGI app wired to gateway components."""
    started_at = datetime.now(timezone.utc)
    bus = event_bus or UiEventBus()
    auth_mgr = ui_auth or UiAuthManager(
        db=db,
        ui_password=config.ui_password,
        username=config.ui.username,
        session_ttl_seconds=config.ui.session_ttl_seconds,
        ticket_ttl_seconds=config.ui.ticket_ttl_seconds,
        cookie_name=config.ui.cookie_name,
    )
    dagu_proxy = DaguReverseProxy(config, auth_mgr, transport=dagu_proxy_transport)
    if db is not None and hasattr(db, "set_on_gateway_event"):
        db.set_on_gateway_event(lambda topic, data: bus.publish(topic, data))

    effective_bridge_token_path = (
        bridge_callback_token_path
        if bridge_callback_token_path is not None
        else (config.presence.desktop_bridge_socket.parent / "callback.token")
    )

    _ui_sec_headers = {
        "Cache-Control": "no-store",
        "X-Frame-Options": "DENY",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
    }

    async def _require_ui_session(
        request: Request,
        *,
        allow_html_redirect: bool = False,
    ) -> tuple[UiSession | None, Response | None]:
        if not config.ui.enabled:
            return None, JSONResponse({"error": "Control-plane UI is disabled"}, status_code=404)
        if not auth_mgr.configured:
            return None, JSONResponse(
                {"error": "Gateway UI password is not configured (fail closed)"},
                status_code=503,
            )
        session = await auth_mgr.validate_request_cookie(request)
        if session is not None:
            return session, None
        accept = request.headers.get("accept", "")
        has_auth = bool(request.headers.get("authorization", "").strip())
        if allow_html_redirect and "text/html" in accept and not has_auth:
            next_q = sanitize_next_path(request.url.path)
            return None, RedirectResponse(
                url=f"/ui/login?{urlencode({'next': next_q})}",
                status_code=303,
                headers={"Cache-Control": "no-store"},
            )
        return None, JSONResponse({"error": "UI authentication required"}, status_code=401)

    async def _require_ui_mutation(request: Request) -> tuple[UiSession | None, Response | None]:
        session, err = await _require_ui_session(request, allow_html_redirect=False)
        if err is not None or session is None:
            return None, err
        ok, reason = UiAuthManager.verify_mutation_guards(request, session)
        if not ok:
            return None, JSONResponse({"error": reason}, status_code=403)
        return session, None

    async def _log_ui_mutation(
        action: str,
        summary: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        if db is None or not hasattr(db, "insert_gateway_event"):
            return
        try:
            await db.insert_gateway_event(
                event_kind="ui_action",
                source="ui",
                channel="ui",
                summary=f"[ui:{action}] {summary}",
                payload={"action": action, **(payload or {})},
                ttl_seconds=config.gateway_event_ttl_seconds,
            )
        except Exception:
            log.debug("Could not log UI mutation event", exc_info=True)

    async def health(_request: Request) -> JSONResponse:
        db_ok = await db.ping()
        sse_ok = bool(getattr(channel, "sse_connected", True))
        return JSONResponse(
            {
                "ok": db_ok,
                "db": db_ok,
                "channel": channel.name,
                "sse_connected": sse_ok,
                "chat_state": chat.state.lower(),
            },
            status_code=200 if db_ok else 503,
        )

    async def ui_login_get(request: Request) -> Response:
        if not config.ui.enabled:
            return JSONResponse({"error": "Control-plane UI is disabled"}, status_code=404)
        if not auth_mgr.configured:
            return JSONResponse(
                {"error": "Gateway UI password is not configured (fail closed)"},
                status_code=503,
            )
        next_path = sanitize_next_path(request.query_params.get("next"))
        existing = await auth_mgr.validate_request_cookie(request)
        if existing is not None:
            return RedirectResponse(url=next_path, status_code=303, headers=_ui_sec_headers)
        err_code = request.query_params.get("error", "").strip()
        err_msg = {
            "invalid": "Invalid username or password.",
            "ticket_expired": "Launch ticket expired or already used. Please sign in.",
        }.get(err_code)
        return HTMLResponse(
            render_login_html(
                error=err_msg,
                next_path=next_path,
                default_username=auth_mgr.username,
            ),
            headers=_ui_sec_headers,
        )

    async def ui_login_post(request: Request) -> Response:
        if not config.ui.enabled:
            return JSONResponse({"error": "Control-plane UI is disabled"}, status_code=404)
        if not auth_mgr.configured:
            return JSONResponse(
                {"error": "Gateway UI password is not configured (fail closed)"},
                status_code=503,
            )
        content_type = request.headers.get("content-type", "").lower()
        username = ""
        password = ""
        next_path = "/ui"
        if "application/json" in content_type:
            try:
                body = await request.json()
                if isinstance(body, dict):
                    username = str(body.get("username") or "")
                    password = str(body.get("password") or "")
                    next_path = sanitize_next_path(str(body.get("next") or "/ui"))
            except Exception:
                return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        else:
            form = await request.form()
            username = str(form.get("username") or "")
            password = str(form.get("password") or "")
            next_path = sanitize_next_path(str(form.get("next") or "/ui"))

        if not auth_mgr.verify_credentials(username, password):
            if "application/json" in content_type:
                return JSONResponse({"error": "Invalid credentials"}, status_code=401)
            return HTMLResponse(
                render_login_html(
                    error="Invalid username or password.",
                    next_path=next_path,
                    default_username=auth_mgr.username,
                ),
                status_code=401,
                headers=_ui_sec_headers,
            )

        raw_token, session = await auth_mgr.create_session(auth_method="password")
        await _log_ui_mutation("login", f"UI login via password ({auth_mgr.username})")
        if "application/json" in content_type:
            resp: Response = JSONResponse(
                {"ok": True, "csrf_token": session.csrf_token, "next": next_path},
                headers=_ui_sec_headers,
            )
        else:
            resp = RedirectResponse(url=next_path, status_code=303, headers=_ui_sec_headers)
        auth_mgr.set_session_cookie(resp, raw_token)
        return resp

    async def ui_auth_ticket(request: Request) -> Response:
        if not config.ui.enabled:
            return JSONResponse({"error": "Control-plane UI is disabled"}, status_code=404)
        if not auth_mgr.configured:
            return JSONResponse(
                {"error": "Gateway UI password is not configured (fail closed)"},
                status_code=503,
            )
        ticket = request.query_params.get("ticket", "")
        next_path = auth_mgr.consume_ticket(ticket)
        if next_path is None:
            accept = request.headers.get("accept", "")
            if "text/html" in accept:
                return RedirectResponse(
                    url="/ui/login?error=ticket_expired",
                    status_code=303,
                    headers=_ui_sec_headers,
                )
            return JSONResponse(
                {"error": "Invalid or expired launch ticket"},
                status_code=401,
                headers=_ui_sec_headers,
            )
        raw_token, _session = await auth_mgr.create_session(auth_method="ticket")
        await _log_ui_mutation("login", "UI login via desktop-bridge one-time ticket")
        resp = RedirectResponse(url=next_path, status_code=303, headers=_ui_sec_headers)
        auth_mgr.set_session_cookie(resp, raw_token)
        return resp

    async def ui_logout(request: Request) -> Response:
        session, err = await _require_ui_mutation(request)
        if err is not None or session is None:
            return err or JSONResponse({"error": "Unauthorized"}, status_code=401)
        await auth_mgr.revoke_session(session.session_hash)
        await _log_ui_mutation("logout", "UI session signed out")
        resp = JSONResponse({"ok": True}, headers=_ui_sec_headers)
        auth_mgr.clear_session_cookie(resp)
        return resp

    async def create_ui_ticket(request: Request) -> JSONResponse:
        if not config.ui.enabled:
            return JSONResponse({"error": "Control-plane UI is disabled"}, status_code=404)
        if not auth_mgr.configured:
            return JSONResponse(
                {"error": "Gateway UI password is not configured (fail closed)"},
                status_code=503,
            )
        next_path = "/ui"
        try:
            raw_body = await request.body()
            if raw_body.strip():
                parsed = json.loads(raw_body)
                if isinstance(parsed, dict) and isinstance(parsed.get("next"), str):
                    next_path = parsed["next"]
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        token, safe_next, ttl = auth_mgr.mint_ticket(next_path)
        base_url = f"http://{config.host}:{config.port}"
        launch_url = f"{base_url}/ui/auth?{urlencode({'ticket': token})}"
        return JSONResponse(
            {
                "ok": True,
                "ticket": token,
                "url": launch_url,
                "next": safe_next,
                "expires_in": ttl,
            },
            headers={"Cache-Control": "no-store"},
        )

    async def ui_page(request: Request) -> Response:
        session, err = await _require_ui_session(request, allow_html_redirect=True)
        if err is not None or session is None:
            return err or JSONResponse({"error": "Unauthorized"}, status_code=401)
        return HTMLResponse(
            render_control_plane_html(session.csrf_token),
            headers=_ui_sec_headers,
        )

    async def _overview_response(*, include_host: bool = True) -> JSONResponse:
        payload = await build_overview(
            config=config,
            db=db,
            channel=channel,
            approvals=approvals,
            polls=polls,
            chat=chat,
            sessions=sessions,
            presence=presence,
            routing=routing,
            workflows=workflows,
            started_at=started_at,
            probe_external=probe_external_overview,
            include_host=include_host,
            last_event_ts=bus.last_event_ts,
        )
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    async def ui_overview(request: Request) -> Response:
        _session, err = await _require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        include_host_raw = request.query_params.get("include_host", "1").strip().lower()
        include_host = include_host_raw not in ("0", "false", "no")
        return await _overview_response(include_host=include_host)

    async def ui_events(request: Request) -> Response:
        _session, err = await _require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err

        async def _stream() -> AsyncIterator[str]:
            init_payload = json.dumps(
                {
                    "seq": bus.last_seq,
                    "ts": bus.last_event_ts or datetime.now(timezone.utc).isoformat(),
                },
                separators=(",", ":"),
            )
            yield f"event: connected\ndata: {init_payload}\n\n"
            async with bus.subscribe() as queue:
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        evt = await asyncio.wait_for(queue.get(), timeout=25.0)
                        yield evt.format_sse()
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"

        return StreamingResponse(
            _stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    async def _execute_ui_action(body: dict[str, Any]) -> JSONResponse:
        action = str(body.get("action") or "").strip().lower()
        req_id = str(body.get("request_id") or "").strip()
        note = str(body.get("note")).strip() if body.get("note") is not None else None
        if note == "":
            note = None

        if action in ("approve", "deny", "cancel_approval"):
            if not req_id:
                return JSONResponse({"error": "request_id is required"}, status_code=422)
            decision = (
                "approved" if action == "approve" else "denied" if action == "deny" else "cancelled"
            )
            resolved = await approvals.resolve_approval(
                req_id,
                decision=decision,
                resolved_by="ui",
                note=note,
            )
            if resolved is None:
                existing = await approvals.get_approval(req_id)
                if existing is None:
                    return JSONResponse({"error": "Approval not found"}, status_code=404)
                return JSONResponse(
                    {"error": "Approval already finalized", "approval": existing},
                    status_code=409,
                )
            if routing is not None:
                try:
                    await routing.desktop_bridge.close_request(req_id)
                except Exception:
                    pass
            await _log_ui_mutation(
                action,
                f"{decision} approval {req_id}",
                {"request_id": req_id, "decision": decision, "note": note},
            )
            bus.publish("approvals", {"request_id": req_id, "status": decision})
            return JSONResponse({"ok": True, "action": action, "approval": resolved})

        if action == "answer_ask":
            if polls is None:
                return JSONResponse({"error": "Ask service not configured"}, status_code=503)
            if not req_id:
                return JSONResponse({"error": "request_id is required"}, status_code=422)
            raw_opts = body.get("selected_options")
            selected_options = [str(x) for x in raw_opts] if isinstance(raw_opts, list) else None
            answer_text = (
                str(body.get("answer")).strip() if body.get("answer") is not None else None
            )
            if answer_text == "":
                answer_text = None
            raw_answers = body.get("answers")
            answers_dict = raw_answers if isinstance(raw_answers, dict) else None
            if not selected_options and not answer_text and not answers_dict:
                return JSONResponse(
                    {"error": "Provide answer, selected_options, or answers"},
                    status_code=422,
                )
            res = await polls.answer_poll(
                req_id,
                selected_options=selected_options,
                answer=answer_text,
                answers=answers_dict,
                resolved_by="ui",
            )
            if res is None:
                existing = await polls.get_poll(req_id)
                if existing is None:
                    return JSONResponse({"error": "Ask not found"}, status_code=404)
                return JSONResponse(
                    {"error": "Ask already finalized", "ask": existing},
                    status_code=409,
                )
            if routing is not None:
                try:
                    await routing.desktop_bridge.close_request(req_id)
                except Exception:
                    pass
            await _log_ui_mutation(
                action,
                f"answered ask {req_id}",
                {"request_id": req_id, "answer": answer_text, "selected_options": selected_options},
            )
            bus.publish("asks", {"request_id": req_id, "status": "answered"})
            return JSONResponse({"ok": True, "action": action, "ask": res})

        if action == "cancel_ask":
            if polls is None:
                return JSONResponse({"error": "Ask service not configured"}, status_code=503)
            if not req_id:
                return JSONResponse({"error": "request_id is required"}, status_code=422)
            closed = await polls.close_poll(req_id, status="cancelled", resolved_by="ui")
            if closed is None:
                existing = await polls.get_poll(req_id)
                if existing is None:
                    return JSONResponse({"error": "Ask not found"}, status_code=404)
                return JSONResponse(
                    {"error": "Ask already finalized", "ask": existing},
                    status_code=409,
                )
            if routing is not None:
                try:
                    await routing.desktop_bridge.close_request(req_id)
                except Exception:
                    pass
            await _log_ui_mutation(action, f"cancelled ask {req_id}", {"request_id": req_id})
            bus.publish("asks", {"request_id": req_id, "status": "cancelled"})
            return JSONResponse({"ok": True, "action": action, "ask": closed})

        if action == "park":
            if routing is not None:
                res = await routing.park_pending(
                    request_id=req_id or None,
                    reason="ui_park",
                    note=note,
                )
            else:
                p_app = await approvals.park_pending(request_id=req_id or None)
                p_ask = await polls.park_pending(request_id=req_id or None) if polls else []
                res = {
                    "ok": True,
                    "request_id": req_id or None,
                    "parked_approvals": len(p_app),
                    "parked_polls": len(p_ask),
                }
            await _log_ui_mutation(
                action,
                f"parked {req_id or 'all pending requests'}",
                {"request_id": req_id or None},
            )
            bus.publish("approvals", {"action": "park", "request_id": req_id or None})
            bus.publish("asks", {"action": "park", "request_id": req_id or None})
            return JSONResponse({"ok": True, "action": action, "result": res})

        if action == "unpark":
            if routing is not None:
                res = await routing.unpark_all(trigger="ui")
            else:
                u_app = await approvals.unpark_all()
                u_ask = await polls.unpark_all() if polls else []
                res = {"unparked_approvals": len(u_app), "unparked_polls": len(u_ask)}
            await _log_ui_mutation(
                action, "resumed parked requests", res if isinstance(res, dict) else {}
            )
            bus.publish("approvals", {"action": "unpark"})
            bus.publish("asks", {"action": "unpark"})
            return JSONResponse({"ok": True, "action": action, "result": res})

        if action == "set_dnd":
            if presence is None:
                return JSONResponse({"error": "Presence state not configured"}, status_code=503)
            enabled = bool(body.get("enabled"))
            dur_raw = body.get("duration_seconds")
            duration_s = int(dur_raw) if dur_raw is not None else None
            snap = presence.set_manual_dnd(enabled, duration_seconds=duration_s)
            await _log_ui_mutation(
                action,
                f"manual DND {'enabled' if enabled else 'disabled'}",
                {"enabled": enabled, "duration_seconds": duration_s},
            )
            bus.publish("presence", snap)
            return JSONResponse({"ok": True, "action": action, "presence": snap})

        if action in ("deliver_digest", "mark_digest_read"):
            if routing is None:
                return JSONResponse({"error": "Routing engine not configured"}, status_code=503)
            items = await routing.consume_deferred_digest()
            delivered_count = len(items)
            if action == "deliver_digest" and items:
                lines = [f"📬 **Deferred Digest ({delivered_count})**"]
                for item in items[:25]:
                    src = item.get("source") or "gateway"
                    title = item.get("title") or ""
                    body_txt = (item.get("body") or "").strip()
                    label = f"**{title}** — {body_txt}" if title else body_txt
                    lines.append(f"• `[{src}]` {label[:220]}")
                digest_text = "\n".join(lines)
                try:
                    await channel.send_message(digest_text, text_mode="styled")
                except Exception as exc:
                    log.warning("UI deliver_digest Signal send failed: %s", exc)
            await _log_ui_mutation(
                action,
                f"{'delivered' if action == 'deliver_digest' else 'marked read'} {delivered_count} deferred item(s)",
                {"count": delivered_count},
            )
            bus.publish("digest", {"action": action, "count": delivered_count})
            return JSONResponse({"ok": True, "action": action, "count": delivered_count})

        return JSONResponse({"error": f"Unsupported UI action: {action!r}"}, status_code=422)

    async def ui_actions(request: Request) -> Response:
        _session, err = await _require_ui_mutation(request)
        if err is not None:
            return err
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "JSON body must be an object"}, status_code=400)
        return await _execute_ui_action(body)

    async def ui_presence(request: Request) -> Response:
        _session, err = await _require_ui_mutation(request)
        if err is not None:
            return err
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "JSON body must be an object"}, status_code=400)
        return await _execute_ui_action({"action": "set_dnd", **body})

    async def ui_digest_deliver(request: Request) -> Response:
        _session, err = await _require_ui_mutation(request)
        if err is not None:
            return err
        return await _execute_ui_action({"action": "deliver_digest"})

    async def ui_digest_mark_read(request: Request) -> Response:
        _session, err = await _require_ui_mutation(request)
        if err is not None:
            return err
        return await _execute_ui_action({"action": "mark_digest_read"})

    async def dagu_proxy_handler(request: Request) -> Response:
        return await dagu_proxy.handle(request)

    async def api_overview(_request: Request) -> JSONResponse:
        return await _overview_response(include_host=True)

    async def api_mypai_units(_request: Request) -> JSONResponse:
        if routing is None:
            return JSONResponse(
                {"ok": False, "error": "Routing engine not configured"}, status_code=503
            )
        data = await routing.desktop_bridge.get_mypai_units()
        if data is None:
            return JSONResponse(
                {"ok": False, "error": "mypai-desktop-bridge unavailable"}, status_code=503
            )
        return JSONResponse(data)

    async def api_mypai_procs(_request: Request) -> JSONResponse:
        if routing is None:
            return JSONResponse(
                {"ok": False, "error": "Routing engine not configured"}, status_code=503
            )
        data = await routing.desktop_bridge.get_mypai_procs()
        if data is None:
            return JSONResponse(
                {"ok": False, "error": "mypai-desktop-bridge unavailable"}, status_code=503
            )
        return JSONResponse(data)

    async def create_notification(request: Request) -> JSONResponse:
        try:
            body = NotificationRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        eff_source, eff_type, eff_llm = _resolve_caller_meta(
            request,
            source=body.source,
            caller_type=body.caller_type,
            llm=body.llm,
        )
        ui_surface = _resolve_ui_surface(body.a2ui, body.ui_surface)

        effective_mode = body.mode
        if effective_mode == "text" and body.title:
            effective_mode = "structured"
        elif effective_mode == "text" and body.markdown:
            effective_mode = "markdown"

        has_voice = bool(body.voice_text.strip())
        if effective_mode == "structured":
            if not body.title or not body.title.strip():
                return JSONResponse(
                    {"error": "title is required when mode='structured'"}, status_code=422
                )
            rendered = format_structured_card(
                title=body.title,
                description=body.description or body.text,
                icon=body.icon,
                fields=body.fields,
                footer=body.footer,
                spoiler=body.spoiler,
                render_markdown=body.markdown,
            )
            text_mode = "styled"
        elif effective_mode == "markdown":
            if not body.text.strip() and not has_voice:
                return JSONResponse(
                    {"error": "text or voice_text is required when mode='markdown'"},
                    status_code=422,
                )
            rendered = format_markdown_for_signal(body.text) if body.text.strip() else ""
            spoiler_block = format_spoiler_block(body.spoiler)
            if spoiler_block:
                rendered = f"{rendered}\n\n{spoiler_block}" if rendered else spoiler_block
            text_mode = "styled" if rendered else "normal"
        else:
            if not body.text.strip() and not has_voice:
                return JSONResponse({"error": "text or voice_text is required"}, status_code=422)
            rendered = body.text
            spoiler_block = format_spoiler_block(body.spoiler)
            if spoiler_block:
                rendered = f"{rendered}\n\n{spoiler_block}" if rendered else spoiler_block
                text_mode = "styled"
            else:
                text_mode = "normal"

        tts_path = None
        all_attachments: list[str] = []
        for raw_att in body.attachments:
            try:
                all_attachments.append(_validate_notification_attachment(raw_att, config=config))
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=422)
        if has_voice:
            if media is None:
                return JSONResponse(
                    {"error": "TTS synthesis is unavailable (media pipeline not configured)"},
                    status_code=503,
                )
            try:
                tts_path = await media.synthesize_tts(
                    body.voice_text.strip(),
                    voice=body.voice,
                    model=body.voice_model,
                )
            except Exception as exc:
                return JSONResponse(
                    {"error": f"TTS synthesis failed: {exc}"},
                    status_code=502,
                )
            all_attachments.insert(0, str(tts_path))

        idem = body.idempotency_key or request.headers.get("idempotency-key")
        summary_text = rendered or f"[voice note] {body.voice_text.strip()}"
        attributed = chat.is_busy and chat.note_outbound_reply(summary_text, source=eff_source)
        event_payload: dict[str, Any] = {"mode": effective_mode}
        if has_voice:
            event_payload["voice"] = True
        if ui_surface is not None:
            event_payload["ui_surface"] = ui_surface

        eff_sid, eff_title = _resolve_session_meta(
            request,
            session_id=body.session_id,
            session_title=body.session_title,
        )
        try:
            if routing is not None:
                out = await routing.route_notification(
                    rendered_text=rendered,
                    title=body.title,
                    source=eff_source,
                    mode=effective_mode,
                    text_mode=text_mode,
                    attachments=all_attachments,
                    idempotency_key=idem,
                    priority=body.priority,
                    # Active Signal chat replies and TTS audio notes always route to Signal
                    force_signal=attributed or has_voice,
                    ui_surface=ui_surface,
                    caller_type=eff_type,
                    llm=eff_llm,
                    session_id=eff_sid,
                    session_title=eff_title,
                    icon=body.icon,
                    description=body.description or body.text,
                    fields=body.fields,
                    footer=body.footer,
                )
                if has_voice:
                    out["voice"] = True
                if not attributed and not out.get("deferred") and db is not None:
                    try:
                        await db.insert_gateway_event(
                            event_kind="notify",
                            source=eff_source,
                            channel=str(out.get("channel") or channel.name),
                            summary=f"[notify:{eff_source}] {summary_text[:400]}",
                            payload={**event_payload, "sent_ts": out.get("sent_ts")},
                            caller_type=eff_type,
                            llm=eff_llm,
                            session_id=eff_sid,
                            session_title=eff_title,
                            ttl_seconds=config.gateway_event_ttl_seconds,
                        )
                    except Exception:
                        log.debug("Failed to record notify gateway event", exc_info=True)
                return JSONResponse(out)

            res = await channel.send_message(
                rendered,
                attachments=all_attachments,
                idempotency_key=idem,
                text_mode=text_mode,
            )
            if not attributed and db is not None:
                try:
                    await db.insert_gateway_event(
                        event_kind="notify",
                        source=eff_source,
                        channel=channel.name,
                        summary=f"[notify:{eff_source}] {summary_text[:400]}",
                        payload={**event_payload, "sent_ts": res.sent_ts},
                        caller_type=eff_type,
                        llm=eff_llm,
                        session_id=eff_sid,
                        session_title=eff_title,
                        ttl_seconds=config.gateway_event_ttl_seconds,
                    )
                except Exception:
                    log.debug("Failed to record notify gateway event", exc_info=True)
            out_plain: dict[str, Any] = {
                "ok": True,
                "mode": effective_mode,
                "channel": res.channel,
                "sent_ts": res.sent_ts,
                "chunks": res.chunks,
                "deduplicated": res.deduplicated,
            }
            if has_voice:
                out_plain["voice"] = True
            if ui_surface is not None:
                out_plain["ui_surface"] = ui_surface
            return JSONResponse(out_plain)
        finally:
            if tts_path is not None:
                try:
                    tts_path.unlink(missing_ok=True)
                except OSError:
                    pass

    async def list_notifications(request: Request) -> JSONResponse:
        if routing is None:
            return JSONResponse({"notifications": []})
        include_all = request.query_params.get("all", "").lower() in ("1", "true", "yes")
        items = await routing.list_deferred_notifications(include_delivered=include_all)
        return JSONResponse({"notifications": items})

    async def send_reaction(request: Request) -> JSONResponse:
        try:
            body = ReactionRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        target_ts = body.target_ts
        if target_ts is None:
            target_ts = chat.last_inbound_envelope_ts
        if target_ts is None:
            return JSONResponse(
                {"error": "target_ts is required when no recent inbound message exists"},
                status_code=400,
            )
        if body.remove:
            await channel.remove_reaction(body.emoji, int(target_ts))
            return JSONResponse(
                {"ok": True, "emoji": body.emoji, "target_ts": int(target_ts), "removed": True}
            )
        await channel.send_reaction(body.emoji, int(target_ts))
        return JSONResponse({"ok": True, "emoji": body.emoji, "target_ts": int(target_ts)})

    async def create_approval(request: Request) -> JSONResponse:
        try:
            body = ApprovalCreateRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        eff_source, eff_type, eff_llm = _resolve_caller_meta(
            request,
            source=body.source,
            caller_type=body.caller_type,
            llm=body.llm,
        )
        idem = body.idempotency_key or request.headers.get("idempotency-key")
        clean_metadata = _strip_reserved_metadata(body.metadata)
        eff_sid, eff_title = _resolve_session_meta(
            request,
            session_id=body.session_id,
            session_title=body.session_title,
            metadata=clean_metadata,
        )
        if routing is not None:
            approval = await routing.route_approval(
                source=eff_source,
                title=body.title,
                summary=body.summary,
                risk=body.risk,
                mode=body.mode,
                ttl_seconds=body.ttl_seconds,
                callback_url=body.callback_url,
                action_hash=body.action_hash,
                idempotency_key=idem,
                metadata=clean_metadata,
                caller_type=eff_type,
                llm=eff_llm,
                session_id=eff_sid,
                session_title=eff_title,
            )
        else:
            approval = await approvals.create_approval(
                source=eff_source,
                title=body.title,
                summary=body.summary,
                risk=body.risk,
                mode=body.mode,
                ttl_seconds=body.ttl_seconds,
                callback_url=body.callback_url,
                action_hash=body.action_hash,
                idempotency_key=idem,
                metadata=clean_metadata,
                session_id=eff_sid,
                session_title=eff_title,
            )

        if approval.get("status") == "pending" and db is not None:
            try:
                await db.insert_gateway_event(
                    event_kind="approval",
                    source=eff_source,
                    channel=str(approval.get("routing_target") or channel.name),
                    summary=(
                        f"[approval:{approval['id']} pending] {body.title} "
                        f"(source={eff_source}, risk={approval.get('risk', body.risk)})"
                    ),
                    payload={
                        "approval_id": approval["id"],
                        "risk": approval.get("risk", body.risk),
                        "status": "pending",
                    },
                    caller_type=eff_type,
                    llm=eff_llm,
                    session_id=eff_sid,
                    session_title=eff_title,
                    ttl_seconds=config.gateway_event_ttl_seconds,
                )
            except Exception:
                log.debug("Failed to record approval gateway event", exc_info=True)

        # Already resolved (e.g. controller auto-approve/deny) or PARKED (TTL paused)
        bus.publish(
            "approvals", {"request_id": approval.get("id"), "status": approval.get("status")}
        )
        if approval.get("status") != "pending":
            status_code = 202 if approval.get("status") == "parked" else 200
            return JSONResponse(approval, status_code=status_code)

        if body.mode == "wait":
            ttl = (
                body.ttl_seconds
                if body.ttl_seconds is not None
                else config.approval_default_ttl_seconds
            )
            final = await approvals.wait_for_resolution(
                approval["id"],
                timeout_seconds=float(ttl) + 2.0,
            )
            return JSONResponse(final, status_code=200)
        return JSONResponse(approval, status_code=202)

    async def list_approvals(request: Request) -> JSONResponse:
        status = request.query_params.get("status")
        items = await approvals.list_approvals(status=status)
        return JSONResponse({"approvals": items})

    async def get_approval(request: Request) -> JSONResponse:
        approval_id = request.path_params["approval_id"]
        item = await approvals.get_approval(approval_id)
        if item is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        return JSONResponse(item)

    async def resolve_approval(request: Request) -> JSONResponse:
        approval_id = request.path_params["approval_id"]
        try:
            body = ApprovalResolveRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        resolved = await approvals.resolve_approval(
            approval_id,
            decision=body.decision,
            resolved_by=body.resolved_by,
            note=body.note,
        )
        if resolved is None:
            existing = await approvals.get_approval(approval_id)
            if existing is None:
                return JSONResponse({"error": "Not found"}, status_code=404)
            return JSONResponse(
                {"error": "Approval already finalized", "approval": existing},
                status_code=409,
            )
        bus.publish("approvals", {"request_id": approval_id, "status": resolved.get("status")})
        return JSONResponse(resolved)

    async def cancel_approval(request: Request) -> JSONResponse:
        approval_id = request.path_params["approval_id"]
        resolved = await approvals.resolve_approval(
            approval_id,
            decision="cancelled",
            resolved_by="api:cancel",
        )
        if resolved is None:
            existing = await approvals.get_approval(approval_id)
            if existing is None:
                return JSONResponse({"error": "Not found"}, status_code=404)
            return JSONResponse(
                {"error": "Approval already finalized", "approval": existing},
                status_code=409,
            )
        bus.publish("approvals", {"request_id": approval_id, "status": "cancelled"})
        return JSONResponse(resolved)

    async def create_ask(request: Request) -> JSONResponse:
        try:
            body = AskCreateRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        eff_source, eff_type, eff_llm = _resolve_caller_meta(
            request,
            source=body.source,
            caller_type=body.caller_type,
            llm=body.llm,
        )
        ui_surface = _resolve_ui_surface(body.a2ui, body.ui_surface)
        idem = body.idempotency_key or request.headers.get("idempotency-key")
        meta = _strip_reserved_metadata(body.metadata)
        eff_sid, eff_title = _resolve_session_meta(
            request,
            session_id=body.session_id,
            session_title=body.session_title,
            metadata=meta,
        )
        if ui_surface is not None:
            meta["ui_surface"] = ui_surface

        if routing is not None:
            res = await routing.route_ask(
                source=eff_source,
                question=body.question,
                options=body.options,
                allow_multiple=body.allow_multiple,
                free_text=body.free_text,
                default_option=body.default_option,
                mode=body.mode,
                ttl_seconds=body.ttl_seconds,
                idempotency_key=idem,
                metadata=meta,
                ui_surface=ui_surface,
                caller_type=eff_type,
                llm=eff_llm,
                session_id=eff_sid,
                session_title=eff_title,
            )
            if chat.is_busy:
                chat.note_outbound_reply(f"[Question] {body.question}", source=eff_source)
            code = 202 if res.get("status") in ("parked", "pending") else 200
            return JSONResponse(res, status_code=code)

        if polls is None:
            return JSONResponse({"error": "Ask service not configured"}, status_code=503)
        try:
            ask = await polls.create_poll(
                source=eff_source,
                question=body.question,
                options=body.options,
                allow_multiple=body.allow_multiple,
                default_option=body.default_option,
                ttl_seconds=body.ttl_seconds,
                idempotency_key=idem,
                metadata={**meta, "mode": body.mode},
                ui_surface=ui_surface,
                session_id=eff_sid,
                session_title=eff_title,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        attributed = chat.is_busy and chat.note_outbound_reply(
            f"[Question] {body.question}", source=eff_source
        )
        if not attributed and db is not None:
            try:
                await db.insert_gateway_event(
                    event_kind="ask",
                    source=eff_source,
                    channel=channel.name,
                    summary=f"[ask:{ask['id']}] {body.question} ({', '.join(body.options)})",
                    payload={"ask_id": ask["id"], "options": body.options},
                    caller_type=eff_type,
                    llm=eff_llm,
                    session_id=eff_sid,
                    session_title=eff_title,
                    ttl_seconds=config.gateway_event_ttl_seconds,
                )
            except Exception:
                log.debug("Failed to record approval gateway event", exc_info=True)

        if body.mode == "wait":
            ttl = (
                body.ttl_seconds
                if body.ttl_seconds is not None
                else config.approval_default_ttl_seconds
            )
            final = await polls.wait_for_resolution(
                ask["id"],
                timeout_seconds=float(ttl) + 2.0,
            )
            return JSONResponse(final, status_code=200)
        return JSONResponse(ask, status_code=202)

    async def list_asks(request: Request) -> JSONResponse:
        if polls is None:
            return JSONResponse({"asks": []})
        status = request.query_params.get("status")
        items = await polls.list_polls(status=status)
        return JSONResponse({"asks": items})

    async def get_ask(request: Request) -> JSONResponse:
        if polls is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        ask_id = request.path_params["ask_id"]
        item = await polls.get_poll(ask_id)
        if item is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        return JSONResponse(item)

    async def cancel_ask(request: Request) -> JSONResponse:
        if polls is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        ask_id = request.path_params["ask_id"]
        closed = await polls.close_poll(ask_id, status="cancelled", resolved_by="api:cancel")
        if closed is None:
            existing = await polls.get_poll(ask_id)
            if existing is None:
                return JSONResponse({"error": "Not found"}, status_code=404)
            return JSONResponse(
                {"error": "Ask already finalized", "ask": existing},
                status_code=409,
            )
        bus.publish("asks", {"request_id": ask_id, "status": "cancelled"})
        return JSONResponse(closed)

    async def list_conversations(_request: Request) -> JSONResponse:
        if db is None or not hasattr(db, "list_open_conversation_seeds"):
            return JSONResponse({"conversations": []})
        rows = await db.list_open_conversation_seeds()
        items: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            for key in ("created_at", "expires_at"):
                val = item.get(key)
                if isinstance(val, datetime):
                    item[key] = val.astimezone(timezone.utc).isoformat()
            items.append(item)
        return JSONResponse({"conversations": items})

    async def start_conversation(request: Request) -> JSONResponse:
        try:
            body = ConversationStartRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        eff_source, eff_type, eff_llm = _resolve_caller_meta(
            request,
            source=body.source,
            caller_type=body.caller_type,
            llm=body.llm,
            default_source="lifeos",
        )
        eff_sid, eff_title = _resolve_session_meta(
            request,
            session_id=body.session_id,
            session_title=body.session_title,
        )
        idem = body.idempotency_key or request.headers.get("idempotency-key")
        rendered_msg = format_markdown_for_signal(body.message) if body.markdown else body.message
        res = await channel.send_message(
            rendered_msg,
            idempotency_key=idem,
            text_mode="styled" if body.markdown else "normal",
        )
        ttl = body.ttl_seconds if body.ttl_seconds is not None else config.seed_default_ttl_seconds

        seed_id: int | None = None
        if res.sent_ts is not None:
            seed_id = await db.insert_conversation_seed(
                sent_ts=res.sent_ts,
                channel=res.channel,
                source=eff_source,
                topic=body.topic,
                message=body.message,
                context_ref=body.context_ref,
                ttl_seconds=float(ttl),
            )
            if not res.deduplicated:
                try:
                    await db.insert_gateway_event(
                        event_kind="conversation_start",
                        source=eff_source,
                        channel=res.channel,
                        summary=f"[conversation:{eff_source}] {body.topic}: {body.message[:240]}",
                        payload={"seed_id": seed_id, "topic": body.topic, "sent_ts": res.sent_ts},
                        caller_type=eff_type,
                        llm=eff_llm,
                        session_id=eff_sid,
                        session_title=eff_title,
                        ttl_seconds=config.gateway_event_ttl_seconds,
                    )
                except Exception:
                    pass
        return JSONResponse(
            {
                "ok": True,
                "seed_id": seed_id,
                "sent_ts": res.sent_ts,
                "topic": body.topic,
                "deduplicated": res.deduplicated,
            },
            status_code=201,
        )

    async def get_presence(_request: Request) -> JSONResponse:
        if presence is None:
            return JSONResponse({"error": "Presence state not configured"}, status_code=503)
        return JSONResponse(presence.snapshot())

    async def update_desktop_presence(request: Request) -> JSONResponse:
        if presence is None:
            return JSONResponse({"error": "Presence state not configured"}, status_code=503)
        try:
            body = DesktopPresenceUpdateRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        before = presence.routing_signature()
        returned = presence.update_desktop_state(
            active=body.active,
            idle_ms=body.idle_ms,
            locked=body.locked,
            dnd=body.dnd,
            connected=body.connected,
        )
        snap = presence.snapshot()
        snap["returned_from_afk"] = returned
        # Only a real transition fans out: the bridge polls every few seconds and an
        # unchanged report must not push every :22085/ui client into a full re-render.
        if presence.routing_signature() != before:
            bus.publish("presence", snap)
        return JSONResponse(snap)

    async def set_dnd(request: Request) -> JSONResponse:
        if presence is None:
            return JSONResponse({"error": "Presence state not configured"}, status_code=503)
        try:
            body = ManualDndRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        snap = presence.set_manual_dnd(body.enabled, duration_seconds=body.duration_seconds)
        bus.publish("presence", snap)
        return JSONResponse(snap)

    async def answer_ask(request: Request) -> JSONResponse:
        if polls is None:
            return JSONResponse({"error": "Ask service not configured"}, status_code=503)
        ask_id = request.path_params["ask_id"]
        try:
            body = AskAnswerRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        res = await polls.answer_poll(
            ask_id,
            selected_options=body.selected_options,
            answer=body.answer,
            answers=body.answers,
            resolved_by=body.resolved_by,
        )
        if res is None:
            return JSONResponse(
                {"error": f"Ask {ask_id} not found or already resolved"}, status_code=409
            )
        bus.publish("asks", {"request_id": ask_id, "status": res.get("status")})
        return JSONResponse(res)

    async def desktop_dismissed(request: Request) -> JSONResponse:
        if routing is None:
            return JSONResponse({"error": "Routing engine not configured"}, status_code=503)
        try:
            body = DesktopDismissedRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        return JSONResponse(
            await routing.handle_desktop_dismissed(request_id=body.request_id, kind=body.kind)
        )

    async def park_requests(request: Request) -> JSONResponse:
        if routing is None:
            return JSONResponse({"error": "Routing engine not configured"}, status_code=503)
        request_id: str | None = None
        reason = "api"
        note: str | None = None
        raw = await request.body()
        if raw.strip():
            try:
                data = json.loads(raw.decode("utf-8"))
                if not isinstance(data, dict):
                    return JSONResponse({"error": "Expected JSON object"}, status_code=422)
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=422)
            if data.get("request_id"):
                request_id = str(data["request_id"]).strip() or None
            if data.get("reason"):
                reason = str(data["reason"]).strip() or "api"
            if data.get("note"):
                note = str(data["note"]).strip() or None
        return JSONResponse(
            await routing.park_pending(reason=reason, request_id=request_id, note=note)
        )

    async def unpark_requests(request: Request) -> JSONResponse:
        if routing is None:
            return JSONResponse({"error": "Routing engine not configured"}, status_code=503)
        trigger = "api"
        try:
            body = await request.json()
            if isinstance(body, dict) and isinstance(body.get("trigger"), str):
                cleaned = body["trigger"].strip()
                if cleaned:
                    trigger = cleaned[:64]
        except Exception:
            pass
        return JSONResponse(await routing.unpark_all(trigger=trigger))

    async def list_deferred(request: Request) -> JSONResponse:
        if routing is None:
            return JSONResponse({"deferred": []})
        include_all = request.query_params.get("all", "").lower() in ("1", "true", "yes")
        items = await routing.list_deferred_notifications(include_delivered=include_all)
        return JSONResponse({"deferred": items})

    async def list_sessions(_request: Request) -> JSONResponse:
        items = sessions.status() if sessions is not None else [chat.status()]
        return JSONResponse({"sessions": items})

    async def get_session(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        if sessions is None:
            chat_st = chat.status()
            if chat_st.get("name") == name:
                return JSONResponse(chat_st)
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)
        item = sessions.get_status(name)
        if item is None:
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)
        return JSONResponse(item)

    async def start_session(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        if sessions is None:
            return JSONResponse({"error": "Session manager not configured"}, status_code=503)
        try:
            res = await sessions.start_session(name)
            return JSONResponse(res)
        except KeyError:
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)
        except SessionDisabledError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def stop_session(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        if sessions is None:
            return JSONResponse({"error": "Session manager not configured"}, status_code=503)
        try:
            res = await sessions.stop_session(name, reason="api")
            return JSONResponse(res)
        except KeyError:
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)

    async def send_session(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        if sessions is None:
            return JSONResponse({"error": "Session manager not configured"}, status_code=503)
        try:
            body = SessionSendRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        try:
            res = await sessions.send_session(
                name,
                message=body.message,
                mode=body.mode,
                wait_reply=body.wait_reply,
                timeout_s=float(body.timeout_s),
            )
            return JSONResponse(res)
        except KeyError:
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)
        except SessionDisabledError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except (RuntimeError, TimeoutError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def abort_session(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        if sessions is None:
            return JSONResponse({"error": "Session manager not configured"}, status_code=503)
        try:
            res = await sessions.abort_session(name)
            return JSONResponse(res)
        except KeyError:
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)

    async def _handle_agent_system_op(
        request: Request,
        *,
        action: Literal["restart", "upgrade"],
        target: str,
        source: str,
        caller_type: CallerType | None,
        llm: LlmOrigin | None,
    ) -> JSONResponse:
        if not config.system_ops.allow_agent_requests:
            return JSONResponse(
                {
                    "ok": False,
                    "error": (
                        "Agent system-op requests are disabled "
                        "(set system_ops.allow_agent_requests: true in gateway.yml)"
                    ),
                },
                status_code=403,
            )
        eff_role = (request.headers.get("x-mypai-peers-role") or "").strip().lower()
        if eff_role != "admin":
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Only admin-role callers (X-MyPAI-Peers-Role: admin) may request /v1/system operations",
                },
                status_code=403,
            )
        if routing is None:
            return JSONResponse(
                {"ok": False, "error": "Routing engine is not configured"}, status_code=503
            )
        eff_source, eff_type, eff_llm = _resolve_caller_meta(
            request,
            source=source,
            caller_type=caller_type,
            llm=llm,
            default_source="agent:/system",
        )
        rc, res = await routing.request_system_op(
            action=action,
            target=target,
            source=eff_source,
            caller_type=eff_type,
            llm=eff_llm,
        )
        return JSONResponse(res, status_code=rc)

    async def request_system_restart(request: Request) -> JSONResponse:
        try:
            body = SystemRestartRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        return await _handle_agent_system_op(
            request,
            action="restart",
            target=body.unit,
            source=body.source,
            caller_type=body.caller_type,
            llm=body.llm,
        )

    async def request_system_upgrade(request: Request) -> JSONResponse:
        try:
            raw = await request.json() if await request.body() else {}
            body = SystemUpgradeRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        return await _handle_agent_system_op(
            request,
            action="upgrade",
            target=body.target,
            source=body.source,
            caller_type=body.caller_type,
            llm=body.llm,
        )

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/ui", ui_page, methods=["GET"]),
        Route("/ui/login", ui_login_get, methods=["GET"]),
        Route("/ui/login", ui_login_post, methods=["POST"]),
        Route("/ui/auth", ui_auth_ticket, methods=["GET"]),
        Route("/ui/logout", ui_logout, methods=["POST"]),
        Route("/ui/overview", ui_overview, methods=["GET"]),
        Route("/ui/events", ui_events, methods=["GET"]),
        Route("/ui/actions", ui_actions, methods=["POST"]),
        Route("/ui/presence", ui_presence, methods=["POST"]),
        Route("/ui/digest/deliver", ui_digest_deliver, methods=["POST"]),
        Route("/ui/digest/mark-read", ui_digest_mark_read, methods=["POST"]),
        Route(
            "/dagu",
            dagu_proxy_handler,
            methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        ),
        Route(
            "/dagu/{path:path}",
            dagu_proxy_handler,
            methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        ),
        Route("/v1/ui/tickets", create_ui_ticket, methods=["POST"]),
        Route("/v1/overview", api_overview, methods=["GET"]),
        Route("/v1/mypai", api_mypai_units, methods=["GET"]),
        Route("/v1/proc", api_mypai_procs, methods=["GET"]),
        Route("/v1/system/restart", request_system_restart, methods=["POST"]),
        Route("/v1/system/upgrade", request_system_upgrade, methods=["POST"]),
        Route("/v1/notifications", create_notification, methods=["POST"]),
        Route("/v1/notifications", list_notifications, methods=["GET"]),
        Route("/v1/reactions", send_reaction, methods=["POST"]),
        Route("/v1/approvals", create_approval, methods=["POST"]),
        Route("/v1/approvals", list_approvals, methods=["GET"]),
        Route("/v1/approvals/{approval_id}", get_approval, methods=["GET"]),
        Route("/v1/approvals/{approval_id}/resolve", resolve_approval, methods=["POST"]),
        Route("/v1/approvals/{approval_id}", cancel_approval, methods=["DELETE"]),
        Route("/v1/asks", create_ask, methods=["POST"]),
        Route("/v1/asks", list_asks, methods=["GET"]),
        Route("/v1/asks/{ask_id}", get_ask, methods=["GET"]),
        Route("/v1/asks/{ask_id}/answer", answer_ask, methods=["POST"]),
        Route("/v1/asks/{ask_id}", cancel_ask, methods=["DELETE"]),
        Route("/v1/desktop/dismissed", desktop_dismissed, methods=["POST"]),
        Route("/v1/conversations", list_conversations, methods=["GET"]),
        Route("/v1/conversations/start", start_conversation, methods=["POST"]),
        Route("/v1/presence", get_presence, methods=["GET"]),
        Route("/v1/presence/desktop", update_desktop_presence, methods=["POST"]),
        Route("/v1/presence/dnd", set_dnd, methods=["POST"]),
        Route("/v1/park", park_requests, methods=["POST"]),
        Route("/v1/unpark", unpark_requests, methods=["POST"]),
        Route("/v1/deferred", list_deferred, methods=["GET"]),
        Route("/v1/sessions", list_sessions, methods=["GET"]),
        Route("/v1/sessions/{name}", get_session, methods=["GET"]),
        Route("/v1/sessions/{name}/start", start_session, methods=["POST"]),
        Route("/v1/sessions/{name}/stop", stop_session, methods=["POST"]),
        Route("/v1/sessions/{name}/send", send_session, methods=["POST"]),
        Route("/v1/sessions/{name}/abort", abort_session, methods=["POST"]),
    ]
    middleware = [
        Middleware(
            BearerAuthMiddleware,
            token=config.bearer_token,
            bridge_callback_token=bridge_callback_token,
            bridge_callback_token_path=effective_bridge_token_path,
        )
    ]
    app = Starlette(routes=routes, middleware=middleware, lifespan=lifespan)
    app.state.event_bus = bus
    app.state.ui_auth = auth_mgr
    return app
