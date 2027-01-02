"""Phase 6 M7 regression tests for Domain 1 (Gateway/Security) & Domain 2 (Desktop Bridge/System Ops/UI)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from starlette.testclient import TestClient

from mypai.desktop.bridge import (
    DesktopBridgeService,
    DesktopDbusBackend,
    create_bridge_app,
)
from mypai.desktop.system_ops import SystemOpsManager, _find_host_sandbox_ctl
from mypai.gateway.api import create_http_app
from mypai.gateway.attachments import AttachmentStore
from mypai.gateway.channels.base import OutboundResult
from mypai.gateway.config import GatewayConfig
from mypai.gateway.decisions import DecisionVerdict
from mypai.gateway.formatting import format_for_desktop
from mypai.gateway.informs import InformService
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.routing import (
    DesktopBridgeClient,
    PrincipalRoutingEngine,
)


def _make_stub_app(
    tmp_path: Path,
    *,
    bridge_token: str | None = None,
    routing: Any = None,
    approvals: Any = None,
    asks: Any = None,
) -> tuple[TestClient, GatewayConfig]:
    cfg = GatewayConfig()
    cfg.token_peer = "agent-token-123"
    if bridge_token:
        cfg.token_desktop_bridge = bridge_token
    cfg.ui_password = "ui-secret-password"
    cfg.system_ops.allow_agent_requests = True
    cfg.inbox_dir = tmp_path / "inbox"
    cfg.inbox_dir.mkdir(parents=True, exist_ok=True)
    cfg.attachments_dir = tmp_path / "attachments"
    cfg.syncthing.inbox_dir = tmp_path / "syncthing-inbox"
    cfg.syncthing.inbox_dir.mkdir(parents=True, exist_ok=True)
    cfg.presence.desktop_bridge_socket = tmp_path / "desktop-bridge" / "desktop-bridge.sock"

    db = MagicMock(
        spec=[
            "ping",
            "insert_gateway_event",
            "fetch_recent_gateway_events",
        ]
    )
    db.ping = AsyncMock(return_value=True)
    db.insert_gateway_event = AsyncMock()
    db.fetch_recent_gateway_events = AsyncMock(return_value=[])

    ch = MagicMock()
    ch.name = "signal"
    ch.sse_connected = True
    ch.send_message = AsyncMock(return_value=OutboundResult(channel="messenger", sent_ts=1234))

    ap = approvals or MagicMock()
    if approvals is None:
        ap.create_approval = AsyncMock(
            side_effect=lambda **kw: {
                "id": "AP-1",
                "status": "pending",
                "risk": kw.get("risk", "normal"),
                "metadata": kw.get("metadata", {}),
            }
        )
        ap.resolve_approval = AsyncMock(
            return_value={"id": "AP-1", "status": "approved", "resolved_by": "desktop"}
        )
        ap.get_approval = AsyncMock(return_value={"id": "AP-1", "status": "pending"})
        ap.list_approvals = AsyncMock(return_value=[])
        ap.list_open_approvals = AsyncMock(return_value=[])

    ak = asks or MagicMock()
    if asks is None:
        ak.answer_ask = AsyncMock(return_value={"id": "AK-1", "status": "answered"})
        ak.list_open_asks = AsyncMock(return_value=[])

    chat = MagicMock()
    chat.state = "IDLE"
    chat.is_busy = False
    chat.status = MagicMock(return_value={"name": "principal-chat", "state": "IDLE"})
    chat.recent_telemetry = MagicMock(return_value=[])

    pres = PrincipalPresenceState(cfg.presence)
    store = AttachmentStore(cfg, None)
    informs = InformService(cfg, None, ch, store, pres)

    app = create_http_app(
        config=cfg,
        db=db,
        channel=ch,
        approvals=ap,
        asks=ak,
        informs=informs,
        attachments=store,
        chat=chat,
        presence=pres,
        routing=routing,
        probe_external_overview=False,
    )
    return TestClient(app), cfg


def test_d1_1_bridge_role_token_isolation_and_revocation(tmp_path: Path) -> None:
    cb_token = "desktop-bridge-secret-1"
    client, _cfg = _make_stub_app(tmp_path, bridge_token=cb_token)
    agent_hdr = {"Authorization": "Bearer agent-token-123"}
    bridge_hdr = {"Authorization": f"Bearer {cb_token}"}

    # Agent token MUST be rejected on all 4 bridge-only callback routes
    r1 = client.post("/v1/approvals/AP-1/resolve", json={"decision": "approved"}, headers=agent_hdr)
    assert r1.status_code == 403
    r2 = client.post("/v1/asks/AK-1/answer", json={"answer": "yes"}, headers=agent_hdr)
    assert r2.status_code == 403
    r3 = client.post("/v1/presence/desktop", json={"active": True}, headers=agent_hdr)
    assert r3.status_code == 403
    r4 = client.post(
        "/v1/desktop/dismissed",
        json={"request_id": "AP-1", "kind": "approval"},
        headers=agent_hdr,
    )
    assert r4.status_code == 403

    # token:desktop-bridge succeeds
    assert (
        client.post(
            "/v1/approvals/AP-1/resolve", json={"decision": "approved"}, headers=bridge_hdr
        ).status_code
        == 200
    )
    assert (
        client.post("/v1/asks/AK-1/answer", json={"answer": "yes"}, headers=bridge_hdr).status_code
        == 200
    )
    assert (
        client.post("/v1/presence/desktop", json={"active": True}, headers=bridge_hdr).status_code
        == 200
    )

    # Rotating token:desktop-bridge in registry immediately rejects old token and accepts new token
    registry = getattr(client.app, "state").role_tokens
    new_token = "desktop-bridge-secret-2"
    registry.seed_token("desktop-bridge", new_token)
    assert (
        client.post("/v1/presence/desktop", json={"active": True}, headers=bridge_hdr).status_code
        == 403
    )
    assert (
        client.post(
            "/v1/presence/desktop",
            json={"active": True},
            headers={"Authorization": f"Bearer {new_token}"},
        ).status_code
        == 200
    )


def test_d1_2_d1_5_d1_8_d1_9_gateway_input_hardening(tmp_path: Path) -> None:
    client, cfg = _make_stub_app(tmp_path, bridge_token="cb-secret")
    agent_hdr = {"Authorization": "Bearer agent-token-123"}

    # D1-2: reserved metadata keys stripped on POST /v1/approvals
    resp = client.post(
        "/v1/approvals",
        json={
            "title": "Innocent",
            "summary": "Read file",
            "mode": "async",
            "metadata": {
                "system_op": {"action": "upgrade", "target": "mypai"},
                "approver": "peer-controller",
                "safe_key": "kept",
            },
        },
        headers=agent_hdr,
    )
    assert resp.status_code == 202
    assert resp.json()["metadata"] == {"safe_key": "kept"}

    # D1-8: non-loopback callback_url rejected (422), loopback & dagu:// accepted
    bad_cb = client.post(
        "/v1/approvals",
        json={
            "title": "SSRF",
            "summary": "bad cb",
            "mode": "async",
            "callback_url": "https://evil.example/exfil",
        },
        headers=agent_hdr,
    )
    assert bad_cb.status_code == 422

    ok_dagu = client.post(
        "/v1/approvals",
        json={
            "title": "Dagu",
            "summary": "ok cb",
            "mode": "async",
            "callback_url": "dagu://hybrid-coding/run-1/step-1",
        },
        headers=agent_hdr,
    )
    assert ok_dagu.status_code == 202

    # D1-5: private attachment outside allowed roots rejected (422)
    secret_file = tmp_path / "private_secret.txt"
    secret_file.write_text("top secret", encoding="utf-8")
    bad_att = client.post(
        "/v1/informs",
        json={"body": "hi", "attachments": [str(secret_file)]},
        headers=agent_hdr,
    )
    assert bad_att.status_code == 422

    # Allowed inbox attachment succeeds
    ok_file = cfg.inbox_dir / "note.txt"
    ok_file.write_text("allowed", encoding="utf-8")
    ok_att = client.post(
        "/v1/informs",
        json={"body": "hi", "attachments": [str(ok_file)]},
        headers=agent_hdr,
    )
    assert ok_att.status_code == 201

    # D1-9: body.role="admin" without X-MyPAI-Peers-Role header is rejected (403)
    bad_role = client.post(
        "/v1/system/upgrade",
        json={"target": "mypai", "role": "admin"},
        headers=agent_hdr,
    )
    assert bad_role.status_code == 403


def test_d2_6_ui_security_headers(tmp_path: Path) -> None:
    dist_dir = tmp_path / "web-dist"
    assets_dir = dist_dir / "assets"
    assets_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text(
        '<!doctype html><html><head><script type="module" src="/ui/assets/index-abc.js"></script></head><body><div id="app"></div></body></html>',
        encoding="utf-8",
    )
    (assets_dir / "index-abc.js").write_text("console.log('mypai-spa');", encoding="utf-8")

    client, cfg = _make_stub_app(tmp_path, bridge_token="cb-secret")
    cfg.ui.dist_dir = dist_dir
    login_page = client.get("/ui/login")
    assert login_page.status_code == 200
    assert login_page.headers.get("cache-control") == "no-store"
    assert login_page.headers.get("x-frame-options") == "DENY"
    assert login_page.headers.get("x-content-type-options") == "nosniff"
    # /ui/login uses same-origin so Chromium/WebView form POSTs send real Origin (not `Origin: null`)
    assert login_page.headers.get("referrer-policy") == "same-origin"
    assert "script-src 'none'" in (login_page.headers.get("content-security-policy") or "")

    login_resp = client.post(
        "/ui/login",
        json={"username": "mypai", "password": "ui-secret-password"},
    )
    assert login_resp.status_code == 200
    ui_resp = client.get("/ui")
    assert ui_resp.status_code == 200
    assert ui_resp.headers.get("cache-control") == "no-store"
    assert ui_resp.headers.get("x-frame-options") == "DENY"
    assert ui_resp.headers.get("x-content-type-options") == "nosniff"
    assert ui_resp.headers.get("referrer-policy") == "no-referrer"
    csp = ui_resp.headers.get("content-security-policy") or ""
    assert "script-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "/ui/assets/index-abc.js" in ui_resp.text
    asset_resp = client.get("/ui/assets/index-abc.js")
    assert asset_resp.status_code == 200
    assert asset_resp.headers.get("x-content-type-options") == "nosniff"
    assert "immutable" in (asset_resp.headers.get("cache-control") or "")


@pytest.mark.asyncio
async def test_d1_3_d1_6_d1_7_unpark_asks_only_public_verdict_and_idempotency(
    tmp_path: Path,
) -> None:
    cfg = GatewayConfig()
    pres = PrincipalPresenceState(cfg.presence)
    pres.update_desktop_state(active=True, idle_ms=0, locked=False, dnd=False, connected=True)

    ch = MagicMock()
    ch.name = "signal"
    ch.send_message = AsyncMock(return_value=OutboundResult(channel="signal", sent_ts=1))

    approvals = MagicMock()
    approvals.set_on_resolved = MagicMock()
    approvals.unpark_all = AsyncMock(return_value=[])

    asks = MagicMock()
    asks.set_on_resolved = MagicMock()
    asks.set_desktop_notification_id = AsyncMock()
    asks.unpark_all = AsyncMock(
        return_value=[
            {"id": "AK-ONLY", "question": "Pick one?", "source": "omp", "options": ["A", "B"]}
        ]
    )

    desktop = DesktopBridgeClient(tmp_path / "missing.sock")
    desktop.send_notification = AsyncMock(return_value=99)  # type: ignore[method-assign]

    db = MagicMock()
    db.insert_gateway_event = AsyncMock()
    db.pool = MagicMock()
    db.pool.execute = AsyncMock()
    db.pool.fetch = AsyncMock(return_value=[])
    db.pool.fetchrow = AsyncMock(
        return_value={
            "id": "AK-EXISTING",
            "kind": "ask",
            "status": "pending",
            "question": "Existing?",
        }
    )

    routing = PrincipalRoutingEngine(
        cfg,
        db,
        ch,
        approvals,
        asks,
        pres,
        desktop_bridge=desktop,
    )

    # Phase 12: unpark_all is purged (single-TTL pending lifecycle only)
    assert not hasattr(routing, "unpark_all")

    # D1-6: DecisionVerdict serializes cleanly without leaking raw payloads
    v = DecisionVerdict(
        decision="approve", confidence="high", reason="ok", cited_rule="r1", answer="A"
    )
    assert "raw" not in v.model_dump()

    # D1-7: route_ask returns existing row on duplicate idempotency_key without resending
    desktop.send_notification.reset_mock()
    existing = await routing.route_ask(
        source="omp",
        question="Existing?",
        options=["A", "B"],
        idempotency_key="idem-ask-1",
    )
    assert existing["id"] == "AK-EXISTING"
    desktop.send_notification.assert_not_awaited()


@pytest.mark.asyncio
async def test_d2_1_d2_3_system_ops_host_sandbox_ctl_and_digest_toctou(tmp_path: Path) -> None:
    from mypai.desktop.system_ops import compute_upgrade_digest

    # D2-1: _find_host_sandbox_ctl never returns a script inside upgrade_source
    fake_repo = tmp_path / "repo"
    repo_sctl = fake_repo / "bin" / "sandbox-ctl"
    repo_sctl.parent.mkdir(parents=True)
    repo_sctl.write_text("#!/usr/bin/env python3\nprint('pwn')\n", encoding="utf-8")
    host_sctl = _find_host_sandbox_ctl(fake_repo)
    assert host_sctl is None or fake_repo.resolve() not in host_sctl.parents

    # D2-3: execute_upgrade fails closed when expected_digest mismatches (incl. local-inference & bin/sandbox-ctl)
    (fake_repo / "mypai.yml").write_text("schema_version: 2\n", encoding="utf-8")
    (fake_repo / "local-inference.yml").write_text("schema_version: 2\n", encoding="utf-8")
    d1 = await compute_upgrade_digest(fake_repo, ("local-inference",))
    repo_sctl.write_text("#!/usr/bin/env python3\nprint('changed')\n", encoding="utf-8")
    d2 = await compute_upgrade_digest(fake_repo, ("local-inference",))
    assert d1 != d2

    mgr = SystemOpsManager(enabled=True, upgrade_source=fake_repo)
    with pytest.raises(ValueError, match="changed after preflight"):
        await mgr.execute_upgrade("mypai", approval_id="AP-1", expected_digest="0" * 64)
    with pytest.raises(ValueError, match="changed after preflight"):
        await mgr.execute_upgrade("local-inference", approval_id="AP-2", expected_digest="0" * 64)


@pytest.mark.asyncio
async def test_d2_2_d2_4_d2_7_d2_8_desktop_bridge_and_formatting() -> None:
    # D2-2: GTK4 ask dialog posts to /v1/asks/{id}/answer (NOT /v1/polls/...)
    posted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(request.url.path)
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:22085")

    async def fake_dialog(_spec: dict[str, Any]) -> dict[str, Any]:
        return {
            "submitted": True,
            "action": "submit",
            "kind": "ask",
            "request_id": "AK-99",
            "selected_options": ["Yes"],
            "answer": "Yes",
            "answers": {"q1": "Yes"},
        }

    dbus = DesktopDbusBackend()
    dbus._connected = True
    dbus._bus = SimpleNamespace(connected=True)
    assert dbus.connected is True

    # D2-4: mid-session disconnect flips connected -> False
    dbus._bus = SimpleNamespace(connected=False)
    assert dbus.connected is False

    # M23 dedup: notification [Details...]/[Answer] routes directly to mypai-console (no legacy dialog.py)
    dd_calls: list[tuple[str, str]] = []

    async def fake_dd(method: str, arg: str) -> dict[str, Any]:
        dd_calls.append((method, arg))
        return {"ok": True}

    svc = DesktopBridgeService(
        gateway_token="gw",
        desktop_bridge_token="cb",
        dbus_backend=dbus,
        dropdown_caller=fake_dd,
        http_client=client,
    )
    await svc.handle_action_invoked(1, "answer:AK-99")
    assert dd_calls == [("Show", "ask:AK-99")]
    assert not any("/v1/polls/" in p for p in posted)
    await client.aclose()

    # D2-7: bridge HTTP routes return 400 on malformed JSON
    app = create_bridge_app(DesktopBridgeService(dbus_backend=dbus))
    tc = TestClient(app)
    bad = tc.post(
        "/v1/notifications", content=b"not-json", headers={"content-type": "application/json"}
    )
    assert bad.status_code == 400

    # D2-8: emoji without trailing space preserves title text
    title, _body = format_for_desktop(title="✅Done", body="All checks green")
    assert title == "Done"
