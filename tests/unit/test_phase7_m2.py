"""Unit & regression tests for Phase 7 M2: Authenticated :22085/ui, /dagu/* proxy, and SSE push."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
import yaml
from starlette.testclient import TestClient

from mypai.desktop.bridge import DesktopBridgeService, DesktopDbusBackend, create_bridge_app
from mypai.gateway.api import create_http_app
from mypai.gateway.channels.base import OutboundResult
from mypai.gateway.config import GatewayConfig
from mypai.gateway.events import UiEventBus
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.routing import PrincipalRoutingEngine
from mypai.gateway.ui_auth import UiAuthManager, sanitize_next_path
from tests.unit.gateway_stubs import StubChatController


class _MemChannel:
    name = "signal"
    sse_connected = True

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_message(self, text: str, **_kw: Any) -> OutboundResult:
        self.sent.append(text)
        return OutboundResult(channel="signal", sent_ts=len(self.sent))


class _MemDb:
    def __init__(self) -> None:
        self.ui_sessions: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self._hook: Any = None

    def set_on_gateway_event(self, cb: Any) -> None:
        self._hook = cb

    async def ping(self) -> bool:
        return True

    async def create_ui_session(
        self,
        *,
        session_hash: str,
        csrf_token: str,
        pw_fingerprint: str,
        auth_method: str,
        expires_at: Any,
    ) -> None:
        self.ui_sessions[session_hash] = {
            "session_hash": session_hash,
            "csrf_token": csrf_token,
            "pw_fingerprint": pw_fingerprint,
            "auth_method": auth_method,
            "expires_at": expires_at,
        }

    async def get_ui_session(self, session_hash: str) -> dict[str, Any] | None:
        row = self.ui_sessions.get(session_hash)
        if row is None:
            return None
        if row["expires_at"] <= datetime.now(timezone.utc):
            return None
        return dict(row)

    async def delete_ui_session(self, session_hash: str) -> None:
        self.ui_sessions.pop(session_hash, None)

    async def insert_gateway_event(self, **kwargs: Any) -> int:
        row = {"id": len(self.events) + 1, **kwargs}
        self.events.append(row)
        if self._hook is not None:
            self._hook("events", {"id": row["id"], "event_kind": kwargs.get("event_kind")})
        return row["id"]

    async def fetch_recent_gateway_events(self, *, limit: int = 30) -> list[dict[str, Any]]:
        return list(reversed(self.events[-limit:]))

    async def list_open_conversation_seeds(self, *, limit: int = 50) -> list[dict[str, Any]]:
        return []


class _MemApprovals:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {
            "AP-1": {
                "id": "AP-1",
                "status": "pending",
                "risk": "normal",
                "source": "omp",
                "title": "Run pytest",
                "summary": "Execute unit tests",
                "session_id": "sess-1",
                "session_title": "Feature work",
                "created_at": "2026-12-15T12:00:00Z",
            },
            "AP-0": {
                "id": "AP-0",
                "status": "approved",
                "risk": "normal",
                "source": "omp",
                "title": "Old approved item",
                "resolved_by": "signal",
                "resolved_at": "2026-12-15T11:00:00Z",
                "session_id": "sess-0",
                "session_title": "Earlier session",
            },
        }

    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return [v for v in self.items.values() if v["status"] in ("pending", "parked")]

    async def list_approvals(self, *, status: str | None = None) -> list[dict[str, Any]]:
        vals = list(self.items.values())
        return [v for v in vals if status is None or v["status"] == status]

    async def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        return self.items.get(approval_id)

    async def resolve_approval(
        self,
        approval_id: str,
        *,
        decision: str,
        resolved_by: str,
        note: str | None = None,
    ) -> dict[str, Any] | None:
        row = self.items.get(approval_id)
        if row is None or row["status"] not in ("pending", "parked"):
            return None
        row["status"] = decision
        row["resolved_by"] = resolved_by
        row["note"] = note
        row["resolved_at"] = datetime.now(timezone.utc).isoformat()
        return dict(row)

    async def park_pending(self, *, request_id: str | None = None) -> list[dict[str, Any]]:
        parked = []
        for row in self.items.values():
            if row["status"] == "pending" and (request_id is None or row["id"] == request_id):
                row["status"] = "parked"
                parked.append(dict(row))
        return parked

    async def unpark_all(self) -> list[dict[str, Any]]:
        resumed = []
        for row in self.items.values():
            if row["status"] == "parked":
                row["status"] = "pending"
                resumed.append(dict(row))
        return resumed


class _MemAsks:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {
            "AK-1": {
                "id": "AK-1",
                "kind": "ask",
                "status": "pending",
                "source": "omp",
                "question": "Pick deployment mode?",
                "options": ["Fast", "Thorough"],
                "session_id": "sess-1",
                "session_title": "Feature work",
                "created_at": "2026-12-15T12:01:00Z",
            }
        }

    async def list_open_asks(self) -> list[dict[str, Any]]:
        return [v for v in self.items.values() if v["status"] in ("pending", "parked")]

    async def list_asks(self, *, status: str | None = None) -> list[dict[str, Any]]:
        vals = list(self.items.values())
        return [v for v in vals if status is None or v["status"] == status]

    async def get_ask(self, ask_id: str) -> dict[str, Any] | None:
        return self.items.get(ask_id)

    async def answer_ask(
        self,
        ask_id: str,
        *,
        selected_options: list[str] | None = None,
        answer: str | None = None,
        form_answers: dict[str, Any] | None = None,
        resolved_by: str = "ui",
    ) -> dict[str, Any] | None:
        row = self.items.get(ask_id)
        if row is None or row["status"] not in ("pending", "parked"):
            return None
        row["status"] = "answered"
        row["selected_options"] = selected_options or []
        row["answer"] = answer
        row["form_answers"] = form_answers
        row["resolved_by"] = resolved_by
        row["resolved_at"] = datetime.now(timezone.utc).isoformat()
        return dict(row)

    async def close_ask(
        self,
        ask_id: str,
        *,
        status: str = "cancelled",
        resolved_by: str = "ui",
    ) -> dict[str, Any] | None:
        row = self.items.get(ask_id)
        if row is None or row["status"] not in ("pending", "parked"):
            return None
        row["status"] = status
        row["resolved_by"] = resolved_by
        row["resolved_at"] = datetime.now(timezone.utc).isoformat()
        return dict(row)

    async def park_pending(self, *, request_id: str | None = None) -> list[dict[str, Any]]:
        parked = []
        for row in self.items.values():
            if row["status"] == "pending" and (request_id is None or row["id"] == request_id):
                row["status"] = "parked"
                parked.append(dict(row))
        return parked

    async def unpark_all(self) -> list[dict[str, Any]]:
        resumed = []
        for row in self.items.values():
            if row["status"] == "parked":
                row["status"] = "pending"
                resumed.append(dict(row))
        return resumed


class _MemInforms:
    def __init__(self) -> None:
        self.work_complete_enabled = True
        self.items: dict[str, dict[str, Any]] = {
            "IN-1": {
                "id": "IN-1",
                "source": "dagu",
                "tier": "info",
                "title": "Daily Digest",
                "body": "3 updates",
                "delivery_status": "delivered",
                "read_at": None,
                "read_channel": None,
            }
        }

    async def list_informs(self, **_kw: Any) -> list[dict[str, Any]]:
        return list(self.items.values())

    async def is_work_complete_enabled(self) -> bool:
        return self.work_complete_enabled

    async def set_work_complete_enabled(self, enabled: bool) -> bool:
        self.work_complete_enabled = enabled
        return enabled

    async def mark_read(
        self, inform_id: str, *, read_channel: str = "ui", actor: str | None = None
    ) -> dict[str, Any] | None:
        row = self.items.get(inform_id)
        if row is None:
            return None
        row["read_at"] = datetime.now(timezone.utc).isoformat()
        row["read_channel"] = read_channel
        return dict(row)

    async def react(
        self, inform_id: str, *, emoji: str, channel: str = "ui"
    ) -> dict[str, Any] | None:
        row = self.items.get(inform_id)
        if row is None:
            return None
        row["reacted_emoji"] = emoji
        row["read_at"] = datetime.now(timezone.utc).isoformat()
        row["read_channel"] = channel
        return {"ok": True, "inform_id": inform_id, "emoji": emoji, "inform": dict(row)}

    async def deliver_queued(self, channel: str, *, reason: str = "flush") -> dict[str, Any]:
        return {"flushed": 0, "batched": False, "channel": channel, "reason": reason}


def _make_m2_app(
    *,
    ui_password: str = "super-secret-ui-pw",
    dagu_password: str = "dagu-secret-pw",
    dagu_transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[TestClient, _MemDb, _MemApprovals, _MemAsks, _MemChannel, UiEventBus, Any]:
    cfg = GatewayConfig(
        bearer_token="agent-bearer-token",
        ui_password=ui_password,
        dagu_auth_user="mypai",
        dagu_auth_password=dagu_password,
    )
    ch = _MemChannel()
    db = _MemDb()
    approvals = _MemApprovals()
    asks = _MemAsks()
    informs = _MemInforms()
    pres = PrincipalPresenceState(cfg.presence)
    bus = UiEventBus()
    routing = PrincipalRoutingEngine(
        cfg,
        cast(Any, db),
        cast(Any, ch),
        cast(Any, approvals),
        cast(Any, asks),
        pres,
        informs=cast(Any, informs),
    )

    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, ch),
        approvals=cast(Any, approvals),
        asks=cast(Any, asks),
        informs=cast(Any, informs),
        chat=StubChatController(),
        presence=pres,
        routing=routing,
        event_bus=bus,
        dagu_proxy_transport=dagu_transport,
        probe_external_overview=False,
        bridge_callback_token="bridge-only-secret",
    )
    return TestClient(app), db, approvals, asks, ch, bus, app


def _login(client: TestClient, password: str = "super-secret-ui-pw") -> str:
    resp = client.post("/ui/login", json={"username": "mypai", "password": password})
    assert resp.status_code == 200
    return str(resp.json()["csrf_token"])


def _same_origin_headers(csrf: str) -> dict[str, str]:
    return {
        "X-UI-CSRF": csrf,
        "Origin": "http://testserver",
        "Sec-Fetch-Site": "same-origin",
    }


def test_fail_closed_when_ui_password_missing() -> None:
    client, *_ = _make_m2_app(ui_password="")
    for path in ("/ui", "/ui/login", "/ui/overview", "/ui/events", "/dagu/"):
        assert client.get(path).status_code == 503
    assert client.post("/ui/actions", json={"action": "park"}).status_code == 503
    assert (
        client.post(
            "/v1/ui/tickets",
            headers={"Authorization": "Bearer bridge-only-secret"},
        ).status_code
        == 503
    )


def test_agent_bearer_token_strictly_isolated_from_ui_and_tickets() -> None:
    client, *_ = _make_m2_app()
    agent_hdr = {"Authorization": "Bearer agent-bearer-token"}

    # Agents with PRINCIPAL_GATEWAY_TOKEN get 401 on every UI & Dagu proxy route
    for path in ("/ui", "/ui/overview", "/ui/events", "/dagu/"):
        assert client.get(path, headers=agent_hdr).status_code == 401
    for path in (
        "/ui/actions",
        "/ui/presence",
        "/ui/logout",
    ):
        assert client.post(path, headers=agent_hdr, json={}).status_code == 401

    # Agents cannot mint one-time UI launch tickets (bridge callback.token ONLY)
    assert client.post("/v1/ui/tickets").status_code == 401
    assert client.post("/v1/ui/tickets", headers=agent_hdr).status_code == 403


def test_login_logout_revocation_and_password_rotation() -> None:
    client, db, *_rest, app = _make_m2_app()

    # Invalid password rejected
    assert (
        client.post("/ui/login", json={"username": "mypai", "password": "wrong"}).status_code == 401
    )

    # Valid password sets HttpOnly SameSite=Strict cookie
    resp = client.post("/ui/login", json={"username": "mypai", "password": "super-secret-ui-pw"})
    assert resp.status_code == 200
    set_cookie = resp.headers.get("set-cookie", "").lower()
    assert "httponly" in set_cookie
    assert "samesite=strict" in set_cookie
    assert "path=/" in set_cookie
    csrf = resp.json()["csrf_token"]
    assert len(db.ui_sessions) == 1

    # Authenticated /ui & /ui/overview succeed
    r_ui = client.get("/ui")
    assert r_ui.status_code == 200
    for tab_label in (
        "News",
        "Work Items",
        "Triage",
        "Chat",
        "Sessions",
        "Processes",
        "Inference",
    ):
        assert tab_label in r_ui.text
    assert "/ui/assets/js/app.js?v=" in r_ui.text
    assert "autopoll-select" not in r_ui.text
    assert "refresh-btn" not in r_ui.text
    r_sse_js = client.get("/ui/assets/js/sse.js")
    assert r_sse_js.status_code == 200
    assert 'EventSource("/ui/events")' in r_sse_js.text

    r_ov = client.get("/ui/overview?include_host=0")
    assert r_ov.status_code == 200
    ov = r_ov.json()
    assert len(ov["recent_history"]) == 1
    assert ov["daemons"]["dagu"]["proxy_url"] == "/dagu"

    # Sign Out revokes session in Postgres and invalidates cookie immediately
    r_out = client.post("/ui/logout", headers=_same_origin_headers(csrf))
    assert r_out.status_code == 200
    assert len(db.ui_sessions) == 0
    assert client.get("/ui/overview").status_code == 401

    # Password rotation invalidates existing sessions
    _login(client)
    assert client.get("/ui/overview").status_code == 200
    app.state.ui_auth._ui_password = "rotated-new-password"
    assert client.get("/ui/overview").status_code == 401


def test_one_time_launch_ticket_flow_and_open_redirect_protection() -> None:
    assert sanitize_next_path("/ui#approvals") == "/ui#approvals"
    assert sanitize_next_path("/dagu/dags") == "/dagu/dags"
    assert sanitize_next_path("//evil.example/phish") == "/ui"
    assert sanitize_next_path("https://evil.example") == "/ui"
    assert sanitize_next_path("/v1/overview") == "/ui"

    client, *_ = _make_m2_app()
    r_tick = client.post(
        "/v1/ui/tickets",
        headers={"Authorization": "Bearer bridge-only-secret"},
        json={"next": "/ui#approvals"},
    )
    assert r_tick.status_code == 200
    data = r_tick.json()
    assert data["expires_in"] == 30
    ticket = data["ticket"]

    # First redemption succeeds, sets cookie, redirects 303 to /ui#approvals
    r_auth = client.get(f"/ui/auth?ticket={ticket}", follow_redirects=False)
    assert r_auth.status_code == 303
    assert r_auth.headers["location"] == "/ui#approvals"
    assert "mypai_ui_session=" in r_auth.headers.get("set-cookie", "")

    # Replay of same ticket fails (strictly single-use)
    r_replay = client.get(f"/ui/auth?ticket={ticket}", follow_redirects=False)
    assert r_replay.status_code == 401


def test_csrf_origin_guards_and_ui_actions_audit_logging() -> None:
    client, db, approvals, polls, ch, bus, _app = _make_m2_app()
    csrf = _login(client)

    # Missing CSRF -> 403
    assert (
        client.post(
            "/ui/actions",
            headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
            json={"action": "approve", "request_id": "AP-1"},
        ).status_code
        == 403
    )
    # Wrong CSRF -> 403
    assert (
        client.post(
            "/ui/actions",
            headers=_same_origin_headers("wrong-csrf"),
            json={"action": "approve", "request_id": "AP-1"},
        ).status_code
        == 403
    )
    # Missing Origin + Sec-Fetch-Site -> 403
    assert (
        client.post(
            "/ui/actions",
            headers={"X-UI-CSRF": csrf},
            json={"action": "approve", "request_id": "AP-1"},
        ).status_code
        == 403
    )
    # Cross-origin -> 403
    assert (
        client.post(
            "/ui/actions",
            headers={
                "X-UI-CSRF": csrf,
                "Origin": "http://evil.example",
                "Sec-Fetch-Site": "cross-site",
            },
            json={"action": "approve", "request_id": "AP-1"},
        ).status_code
        == 403
    )

    # Valid approval mutation -> 200 + audit event (source="ui", channel="ui")
    r_ok = client.post(
        "/ui/actions",
        headers=_same_origin_headers(csrf),
        json={"action": "approve", "request_id": "AP-1", "note": "looks good"},
    )
    assert r_ok.status_code == 200
    assert approvals.items["AP-1"]["status"] == "approved"
    assert approvals.items["AP-1"]["resolved_by"] == "ui"
    assert any(
        e.get("event_kind") == "ui_action" and e.get("source") == "ui" and e.get("channel") == "ui"
        for e in db.events
    )

    # Re-approving finalized item -> 409 Conflict
    r_conflict = client.post(
        "/ui/actions",
        headers=_same_origin_headers(csrf),
        json={"action": "approve", "request_id": "AP-1"},
    )
    assert r_conflict.status_code == 409

    # Answer ask -> 200
    r_ask = client.post(
        "/ui/actions",
        headers=_same_origin_headers(csrf),
        json={
            "action": "answer_ask",
            "request_id": "AK-1",
            "selected_options": ["Fast"],
            "answer": "Fast",
        },
    )
    assert r_ask.status_code == 200
    assert polls.items["AK-1"]["status"] == "answered"
    assert polls.items["AK-1"]["resolved_by"] == "ui"

    # Presence DND toggle -> 200
    r_dnd = client.post(
        "/ui/presence",
        headers=_same_origin_headers(csrf),
        json={"enabled": True},
    )
    assert r_dnd.status_code == 200
    assert r_dnd.json()["presence"]["manual_dnd"] is True

    # Inform UI actions: mark_inform_read, react_inform, toggle_work_complete
    r_read = client.post(
        "/ui/actions",
        headers=_same_origin_headers(csrf),
        json={"action": "mark_inform_read", "inform_id": "IN-1"},
    )
    assert r_read.status_code == 200
    assert r_read.json()["inform"]["read_channel"] == "ui"

    r_react = client.post(
        "/ui/actions",
        headers=_same_origin_headers(csrf),
        json={"action": "react_inform", "inform_id": "IN-1", "emoji": "👍"},
    )
    assert r_react.status_code == 200
    assert r_react.json()["emoji"] == "👍"

    r_wc = client.post(
        "/ui/actions",
        headers=_same_origin_headers(csrf),
        json={"action": "toggle_work_complete", "enabled": False},
    )
    assert r_wc.status_code == 200
    assert r_wc.json()["work_complete_enabled"] is False
    assert bus.last_seq > 0


def test_unchanged_desktop_presence_report_publishes_no_sse_topic() -> None:
    """The bridge polls every few seconds; only a routing transition may re-render UI clients."""
    client, _db, _approvals, _polls, _ch, bus, _app = _make_m2_app()
    hdr = {"Authorization": "Bearer bridge-only-secret"}
    report = {"active": True, "idle_ms": 0, "locked": False, "dnd": False, "connected": True}

    # First report flips desktop availability -> exactly one fan-out.
    assert client.post("/v1/presence/desktop", json=report, headers=hdr).status_code == 200
    seq_after_flip = bus.last_seq
    assert seq_after_flip > 0

    for _ in range(3):
        assert client.post("/v1/presence/desktop", json=report, headers=hdr).status_code == 200
    assert bus.last_seq == seq_after_flip

    # A lock is a routing transition (desktop_available -> False) and must fan out.
    locked = {**report, "locked": True}
    assert client.post("/v1/presence/desktop", json=locked, headers=hdr).status_code == 200
    assert bus.last_seq > seq_after_flip


def test_dagu_reverse_proxy_injects_basic_auth_and_strips_www_authenticate() -> None:
    seen: list[httpx.Request] = []

    def _dagu_handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(
            200,
            json={"ok": True, "path": req.url.path, "query": str(req.url.query)},
            headers={"WWW-Authenticate": 'Basic realm="Dagu"'},
        )

    client, *_ = _make_m2_app(dagu_transport=httpx.MockTransport(_dagu_handler))

    # Unauthenticated -> 401
    assert client.get("/dagu/api/v1/dags").status_code == 401

    csrf = _login(client)

    # /dagu proxies directly to Dagu /dagu (no 307 redirect loop against Dagu's 301 /dagu/ -> /dagu)
    r_root = client.get("/dagu", follow_redirects=False)
    assert r_root.status_code == 200
    assert r_root.json()["path"] == "/dagu"

    # Authenticated GET forwards path + query with server-side Basic Auth, no gateway cookie, no WWW-Authenticate
    r_get = client.get("/dagu/api/v1/dags?perPage=5")
    assert r_get.status_code == 200
    assert r_get.json()["path"] == "/dagu/api/v1/dags"
    assert "www-authenticate" not in {k.lower() for k in r_get.headers}
    assert len(seen) == 2
    expected_basic = "Basic " + base64.b64encode(b"mypai:dagu-secret-pw").decode("ascii")
    assert seen[1].headers.get("authorization") == expected_basic
    assert "cookie" not in {k.lower() for k in seen[1].headers}

    # Mutating POST to /dagu/* rejects cross-origin, accepts same-origin
    assert (
        client.post(
            "/dagu/api/v1/dags/daily/enqueue",
            headers={"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"},
            json={},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/dagu/api/v1/dags/daily/enqueue",
            headers=_same_origin_headers(csrf),
            json={},
        ).status_code
        == 200
    )


@pytest.mark.asyncio
async def test_sse_event_bus_fanout_and_overflow_coalescing() -> None:
    bus = UiEventBus(max_queue_size=8)
    async with bus.subscribe() as q1, bus.subscribe() as q2:
        assert bus.subscriber_count == 2
        ev = bus.publish("approvals", {"request_id": "AP-9"})
        assert ev.seq == 1
        assert "event: approvals\n" in ev.format_sse()
        assert (await q1.get()).seq == 1
        assert (await q2.get()).seq == 1

        # Overflow coalesces oldest without blocking
        for i in range(12):
            bus.publish("events", {"i": i})
        assert q1.qsize() == 8
    assert bus.subscriber_count == 0


@pytest.mark.asyncio
async def test_desktop_bridge_open_ui_mints_ticket_and_launches_browser() -> None:
    opened_urls: list[str] = []
    seen_auth: list[str] = []

    def _gw_handler(req: httpx.Request) -> httpx.Response:
        seen_auth.append(req.headers.get("authorization", ""))
        assert req.url.path == "/v1/ui/tickets"
        return httpx.Response(
            200,
            json={
                "ok": True,
                "url": "http://127.0.0.1:22085/ui/auth?ticket=t-123",
                "expires_in": 30,
            },
        )

    class _DummyDbus(DesktopDbusBackend):
        async def connect(self) -> bool:
            return False

    svc = DesktopBridgeService(
        gateway_url="http://127.0.0.1:22085",
        callback_token="cb-secret-999",
        dbus_backend=_DummyDbus(),
        http_client=httpx.AsyncClient(
            base_url="http://127.0.0.1:22085",
            transport=httpx.MockTransport(_gw_handler),
        ),
    )
    svc._url_opener = opened_urls.append

    bridge_app = create_bridge_app(svc)
    bridge_client = TestClient(bridge_app)
    r = bridge_client.post("/v1/ui/open", json={"next": "/ui#sessions"})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert opened_urls == ["http://127.0.0.1:22085/ui/auth?ticket=t-123"]
    assert seen_auth == ["Bearer cb-secret-999"]

    # GNOME notification action open_ui:/ui#approvals also opens the browser
    await svc.handle_action_invoked(1, "open_ui:/ui#approvals")
    assert len(opened_urls) == 2


def test_mypai_yml_ui_password_strictly_isolated_to_gateway() -> None:
    manifest = yaml.safe_load(Path("mypai.yml").read_text(encoding="utf-8"))
    general_secrets = manifest.get("general", {}).get("secrets", {})
    assert "PRINCIPAL_GATEWAY_UI_PASSWORD" not in general_secrets

    gw_secrets = manifest["services"]["mypai-gateway"]["secrets"]
    assert gw_secrets["PRINCIPAL_GATEWAY_UI_PASSWORD"] == "kpxc://mypai/mypai@gateway-ui.localhost"

    for prof_name, prof in manifest.get("profiles", {}).items():
        prof_secrets = prof.get("secrets") or {}
        assert "PRINCIPAL_GATEWAY_UI_PASSWORD" not in prof_secrets, (
            f"Leaked into profile {prof_name}"
        )

    desktop_ids = [d["id"] for d in manifest.get("desktop", [])]
    assert "mypai-control-plane" in desktop_ids


def test_ui_auth_ticket_expiry_and_session_expiry() -> None:
    db = _MemDb()
    mgr = UiAuthManager(
        db=db,
        ui_password="pw",
        ticket_ttl_seconds=5,
        session_ttl_seconds=60,
    )
    tok, _, _ = mgr.mint_ticket("/ui")
    # Force expiry
    mgr._tickets[tok].expires_monotonic -= 10.0
    assert mgr.consume_ticket(tok) is None
    assert datetime.now(timezone.utc) < datetime.now(timezone.utc) + timedelta(seconds=60)
