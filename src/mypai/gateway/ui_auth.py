"""Agent-proof UI authentication, Postgres sessions, one-time launch tickets, and CSRF checks."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

from starlette.requests import Request
from starlette.responses import Response

from mypai.defaults import (
    DEFAULT_UI_COOKIE_NAME,
    DEFAULT_UI_SESSION_TTL_SECONDS,
    DEFAULT_UI_TICKET_TTL_SECONDS,
    DEFAULT_UI_USERNAME,
)


def hash_session_token(raw_token: str) -> str:
    """Return SHA-256 hex digest of an opaque session cookie token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def password_fingerprint(ui_password: str) -> str:
    """Derive a non-reversible fingerprint from the UI password for rotation invalidation."""
    if not ui_password:
        return ""
    return hmac.new(
        ui_password.encode("utf-8"),
        b"mypai-gateway-ui-pw-v1",
        hashlib.sha256,
    ).hexdigest()[:32]


def sanitize_next_path(next_path: str | None) -> str:
    """Allow only safe relative paths under /ui, /dagu, or /pulse (blocks open redirects)."""
    if not next_path:
        return "/ui"
    text = next_path.strip()
    if not text or text.startswith("//") or "\\" in text:
        return "/ui"
    parsed = urlparse(text)
    if parsed.scheme or parsed.netloc:
        return "/ui"
    if not (
        parsed.path == "/ui"
        or parsed.path.startswith("/ui/")
        or parsed.path == "/dagu"
        or parsed.path.startswith("/dagu/")
        or parsed.path == "/pulse"
        or parsed.path.startswith("/pulse/")
    ):
        return "/ui"
    return text


@dataclass(slots=True)
class UiSession:
    """Validated UI session attached to an authenticated browser request."""

    session_hash: str
    csrf_token: str
    auth_method: str
    expires_at: datetime


@dataclass(slots=True)
class _LaunchTicket:
    next_path: str
    expires_monotonic: float


class UiAuthManager:
    """Manages gateway-only UI login, Postgres sessions, 30s one-time tickets, and CSRF/Origin guards."""

    def __init__(
        self,
        *,
        db: Any,
        ui_password: str,
        username: str = DEFAULT_UI_USERNAME,
        session_ttl_seconds: int = DEFAULT_UI_SESSION_TTL_SECONDS,
        ticket_ttl_seconds: int = DEFAULT_UI_TICKET_TTL_SECONDS,
        cookie_name: str = DEFAULT_UI_COOKIE_NAME,
    ) -> None:
        self._db = db
        self._ui_password = ui_password.strip()
        self._username = username.strip() or DEFAULT_UI_USERNAME
        self._session_ttl_seconds = max(60, int(session_ttl_seconds))
        self._ticket_ttl_seconds = max(5, int(ticket_ttl_seconds))
        self._cookie_name = cookie_name
        self._tickets: dict[str, _LaunchTicket] = {}
        # Fallback in-memory session store ONLY when db lacks UI session methods (unit test stubs)
        self._fallback_sessions: dict[str, dict[str, Any]] = {}

    @property
    def configured(self) -> bool:
        return bool(self._ui_password)

    @property
    def cookie_name(self) -> str:
        return self._cookie_name

    @property
    def username(self) -> str:
        return self._username

    @property
    def session_ttl_seconds(self) -> int:
        return self._session_ttl_seconds

    @property
    def ticket_ttl_seconds(self) -> int:
        return self._ticket_ttl_seconds

    def current_pw_fingerprint(self) -> str:
        return password_fingerprint(self._ui_password)

    def verify_credentials(self, username: str, password: str) -> bool:
        """Constant-time verification of login credentials; fails closed when unconfigured."""
        if not self.configured:
            return False
        user_ok = hmac.compare_digest(username.strip(), self._username)
        pass_ok = hmac.compare_digest(password, self._ui_password)
        return user_ok and pass_ok

    def _prune_tickets(self) -> None:
        now = time.monotonic()
        expired = [tok for tok, entry in self._tickets.items() if entry.expires_monotonic <= now]
        for tok in expired:
            self._tickets.pop(tok, None)

    def mint_ticket(self, next_path: str | None = None) -> tuple[str, str, int]:
        """Mint a single-use short-lived launch ticket (issued only via verified token:desktop-bridge)."""
        self._prune_tickets()
        safe_next = sanitize_next_path(next_path)
        token = secrets.token_urlsafe(32)
        self._tickets[token] = _LaunchTicket(
            next_path=safe_next,
            expires_monotonic=time.monotonic() + float(self._ticket_ttl_seconds),
        )
        return token, safe_next, self._ticket_ttl_seconds

    def consume_ticket(self, ticket: str | None) -> str | None:
        """Atomically validate and burn a launch ticket; returns sanitized next_path or None."""
        self._prune_tickets()
        raw = (ticket or "").strip()
        if not raw:
            return None
        entry = self._tickets.pop(raw, None)
        if entry is None:
            return None
        if entry.expires_monotonic <= time.monotonic():
            return None
        return entry.next_path

    async def create_session(self, *, auth_method: str) -> tuple[str, UiSession]:
        """Create and persist a new UI session; returns (raw_cookie_token, UiSession)."""
        if not self.configured:
            raise RuntimeError("Gateway UI password is not configured")
        if auth_method not in ("password", "ticket"):
            raise ValueError(f"Unsupported auth_method: {auth_method!r}")

        raw_token = secrets.token_urlsafe(32)
        session_hash = hash_session_token(raw_token)
        csrf_token = secrets.token_urlsafe(32)
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=self._session_ttl_seconds)
        pw_fp = self.current_pw_fingerprint()

        create_fn = getattr(self._db, "create_ui_session", None)
        if callable(create_fn):
            await create_fn(
                session_hash=session_hash,
                csrf_token=csrf_token,
                pw_fingerprint=pw_fp,
                auth_method=auth_method,
                expires_at=expires_at,
            )
        else:
            self._fallback_sessions[session_hash] = {
                "session_hash": session_hash,
                "csrf_token": csrf_token,
                "pw_fingerprint": pw_fp,
                "auth_method": auth_method,
                "expires_at": expires_at,
            }

        return raw_token, UiSession(
            session_hash=session_hash,
            csrf_token=csrf_token,
            auth_method=auth_method,
            expires_at=expires_at,
        )

    async def validate_request_cookie(self, request: Request) -> UiSession | None:
        """Validate the session cookie against Postgres and current password fingerprint."""
        if not self.configured:
            return None
        raw_token = request.cookies.get(self._cookie_name, "").strip()
        if not raw_token:
            return None
        session_hash = hash_session_token(raw_token)

        get_fn = getattr(self._db, "get_ui_session", None)
        if callable(get_fn):
            try:
                row = await get_fn(session_hash, include_expired=True)
            except TypeError:
                row = await get_fn(session_hash)
        else:
            row = self._fallback_sessions.get(session_hash)
        if not isinstance(row, dict):
            return None

        expires_at = row.get("expires_at")
        if isinstance(expires_at, str):
            expires_at = datetime.fromisoformat(expires_at)
        if not isinstance(expires_at, datetime):
            await self.revoke_session(session_hash)
            return None
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at <= datetime.now(timezone.utc):
            await self.revoke_session(session_hash)
            return None

        stored_fp = str(row.get("pw_fingerprint") or "")
        if not stored_fp or not hmac.compare_digest(stored_fp, self.current_pw_fingerprint()):
            await self.revoke_session(session_hash)
            return None

        csrf_token = str(row.get("csrf_token") or "")
        if not csrf_token:
            await self.revoke_session(session_hash)
            return None

        return UiSession(
            session_hash=session_hash,
            csrf_token=csrf_token,
            auth_method=str(row.get("auth_method") or "password"),
            expires_at=expires_at,
        )

    async def revoke_session(self, session_hash: str) -> None:
        """Permanently revoke a UI session in Postgres."""
        del_fn = getattr(self._db, "delete_ui_session", None)
        if callable(del_fn):
            await del_fn(session_hash)
        self._fallback_sessions.pop(session_hash, None)

    def set_session_cookie(self, response: Response, raw_token: str) -> None:
        """Attach the signed-out-revocable HttpOnly SameSite=Strict session cookie."""
        response.set_cookie(
            key=self._cookie_name,
            value=raw_token,
            max_age=self._session_ttl_seconds,
            path="/",
            httponly=True,
            samesite="strict",
            secure=False,  # Loopback http://127.0.0.1:22085
        )

    def clear_session_cookie(self, response: Response) -> None:
        """Clear the UI session cookie from the browser."""
        response.delete_cookie(
            key=self._cookie_name,
            path="/",
            httponly=True,
            samesite="strict",
        )

    @staticmethod
    def verify_same_origin(request: Request) -> tuple[bool, str]:
        """Enforce strict same-origin via Origin and Sec-Fetch-Site headers."""
        sec_fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()
        origin = request.headers.get("origin", "").strip()

        if sec_fetch_site and sec_fetch_site != "same-origin":
            return False, f"Forbidden Sec-Fetch-Site: {sec_fetch_site}"

        if not origin and not sec_fetch_site:
            return False, "Missing Origin and Sec-Fetch-Site headers"

        if origin:
            parsed_origin = urlparse(origin)
            req_url = request.url
            req_scheme = req_url.scheme.lower()
            req_host = (req_url.hostname or "").lower()
            req_port = req_url.port or (443 if req_scheme == "https" else 80)
            orig_scheme = parsed_origin.scheme.lower()
            orig_host = (parsed_origin.hostname or "").lower()
            orig_port = parsed_origin.port or (443 if orig_scheme == "https" else 80)

            allowed_hosts = {req_host}
            if req_host in ("127.0.0.1", "localhost"):
                allowed_hosts.update(("127.0.0.1", "localhost"))

            if orig_scheme != req_scheme or orig_host not in allowed_hosts or orig_port != req_port:
                return False, f"Cross-origin request rejected ({origin})"

        return True, ""

    @classmethod
    def verify_mutation_guards(
        cls,
        request: Request,
        session: UiSession,
    ) -> tuple[bool, str]:
        """Enforce constant-time X-CSRF-Token + strict Origin / Sec-Fetch-Site: same-origin."""
        origin_ok, reason = cls.verify_same_origin(request)
        if not origin_ok:
            return False, reason

        supplied_csrf = request.headers.get("x-csrf-token", "").strip()
        if not supplied_csrf or not hmac.compare_digest(supplied_csrf, session.csrf_token):
            return False, "Invalid or missing X-CSRF-Token"

        return True, ""
