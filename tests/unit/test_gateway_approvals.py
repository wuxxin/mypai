"""Hermetic integration tests for ApprovalService, Postgres LISTEN/NOTIFY, and Starlette HTTP API."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, cast

import httpx
import pytest
import pytest_asyncio
from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.approvals import ApprovalService
from mypai.gateway.attachments import AttachmentStore
from mypai.gateway.channels.base import InboundAttachment, OutboundResult
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.ids import PREFIX_APPROVAL, is_valid_entity_id, short_handle
from mypai.gateway.informs import InformService
from mypai.gateway.presence import PrincipalPresenceState
from tests.unit.gateway_stubs import StubChatController

# Opt-in dedicated test DB only — NEVER connect unit tests to the live production
# mypai_gateway DB (where run_migrations() could alter tables under a running gateway).
TEST_DSN = os.environ.get("MYPAI_TEST_POSTGRES_DSN", "").strip()


class _MockChannel:
    name = "signal"
    sse_connected = True

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.reactions: list[tuple[str, int]] = []
        self._ts = 100_000

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send_message(
        self,
        text: str,
        *,
        attachments: list[str] | None = None,
        quote_ts: int | None = None,
        quote_author: str | None = None,
        quote_message: str | None = None,
        idempotency_key: str | None = None,
        text_mode: str = "normal",
        edit_timestamp: int | None = None,
        link_preview: dict[str, Any] | None = None,
        voice_note: bool = False,
        view_once: bool = False,
        no_urgent: bool = False,
        attachment_dimensions: list[str] | None = None,
    ) -> OutboundResult:
        self._ts += 1
        self.sent.append(
            {
                "text": text,
                "attachments": attachments or [],
                "quote_ts": quote_ts,
                "idempotency_key": idempotency_key,
                "edit_timestamp": edit_timestamp,
                "ts": self._ts,
            }
        )
        return OutboundResult(channel=self.name, sent_ts=self._ts, chunks=1)

    async def send_reaction(self, emoji: str, target_ts: int) -> None:
        self.reactions.append((emoji, target_ts))

    async def remove_reaction(self, emoji: str, target_ts: int) -> None:
        return None

    async def send_typing(self, *, active: bool = True) -> None:
        return None

    async def send_read_receipt(self, target_ts: int) -> None:
        return None

    async def send_poll(
        self,
        question: str,
        options: list[str],
        *,
        allow_multiple: bool = False,
    ) -> OutboundResult:
        self._ts += 1
        return OutboundResult(channel=self.name, sent_ts=self._ts, chunks=1)

    async def terminate_poll(self, poll_ts: int) -> None:
        return None

    async def remote_delete(self, target_ts: int) -> bool:
        return True

    async def download_attachment(self, attachment: InboundAttachment) -> bytes:
        return b""


@pytest_asyncio.fixture
async def live_db() -> Any:
    if not TEST_DSN:
        pytest.skip(
            "Set MYPAI_TEST_POSTGRES_DSN to an isolated test Postgres DB to run live_db tests"
        )
    db = GatewayDatabase(TEST_DSN, min_size=1, max_size=4)
    try:
        await db.connect()
    except Exception as exc:
        pytest.skip(f"PostgreSQL mypai_gateway unavailable: {exc}")

    # Clean test rows before & after
    async def _cleanup() -> None:
        await db.pool.execute("DELETE FROM principal_approvals WHERE source LIKE 'test:%'")
        await db.pool.execute("DELETE FROM principal_informs WHERE source LIKE 'test:%'")
        await db.pool.execute(
            "DELETE FROM principal_outbound_dedup WHERE idempotency_key LIKE 'test:%'"
        )

    await _cleanup()
    yield db
    await _cleanup()
    await db.close()


@pytest.mark.live_db
@pytest.mark.asyncio
async def test_concurrent_double_tap_approval_race_fires_callback_once(
    live_db: GatewayDatabase,
) -> None:
    callbacks: list[dict[str, Any]] = []

    def cb_handler(req: httpx.Request) -> httpx.Response:
        callbacks.append(json.loads(req.content.decode()))
        return httpx.Response(200, json={"ok": True})

    cfg = GatewayConfig(token_admin="secret-tok")
    ch = _MockChannel()
    client = httpx.AsyncClient(transport=httpx.MockTransport(cb_handler))
    svc = ApprovalService(cfg, live_db, ch, http_client=client)

    try:
        ap = await svc.create_approval(
            source="test:race",
            title="Deploy prod",
            summary="Push v2.0",
            mode="async",
            callback_url="http://127.0.0.1:9999/hook",
            ttl_seconds=60,
        )
        assert is_valid_entity_id(ap["id"], prefix=PREFIX_APPROVAL)
        r1, r2 = await asyncio.gather(
            svc.resolve_approval(ap["id"], decision="approved", resolved_by="signal:reaction"),
            svc.resolve_approval(ap["id"], decision="denied", resolved_by="terminal"),
        )
        winners = [r for r in (r1, r2) if r is not None]
        assert len(winners) == 1
        # Let background callback finish
        await asyncio.sleep(0.1)
        assert len(callbacks) == 1
        assert callbacks[0]["id"] == ap["id"]
        assert callbacks[0]["status"] == winners[0]["status"]
    finally:
        await svc.stop()
        await client.aclose()


@pytest.mark.live_db
@pytest.mark.asyncio
async def test_wait_mode_unblocks_via_listen_and_reaper_expires(live_db: GatewayDatabase) -> None:
    cfg = GatewayConfig(token_admin="secret-tok")
    ch = _MockChannel()
    svc = ApprovalService(cfg, live_db, ch)
    try:
        ap = await svc.create_approval(
            source="test:wait",
            title="Run migration",
            summary="ALTER TABLE",
            mode="wait",
            ttl_seconds=30,
        )

        async def _resolve_soon() -> None:
            await asyncio.sleep(0.05)
            await svc.resolve_approval(ap["id"], decision="approved", resolved_by="signal:reaction")

        asyncio.create_task(_resolve_soon())
        final = await svc.wait_for_resolution(ap["id"], timeout_seconds=5.0)
        assert final["status"] == "approved"
        assert final["resolved_by"] == "signal:reaction"

        # Test TTL reaper on an overdue pending approval
        ap2 = await svc.create_approval(
            source="test:reaper",
            title="Stale request",
            summary="Should expire",
            mode="async",
            ttl_seconds=1,
        )
        await live_db.pool.execute(
            "UPDATE principal_approvals SET expires_at = now() - interval '5 seconds' WHERE id = $1",
            ap2["id"],
        )
        expired = await svc.reap_expired()
        assert any(item["id"] == ap2["id"] for item in expired)
        assert any(
            m["edit_timestamp"] == ap2["sent_ts"]
            and "⏱ Expired" in m["text"]
            and short_handle(ap2["id"]) in m["text"]
            for m in ch.sent
        )
    finally:
        await svc.stop()


@pytest.mark.live_db
@pytest.mark.asyncio
async def test_http_api_auth_informs_and_approvals(live_db: GatewayDatabase) -> None:
    cfg = GatewayConfig(
        token_admin="super-secret-token",
        token_desktop_bridge="desktop-bridge-cb-secret",
    )
    ch = _MockChannel()
    svc = ApprovalService(cfg, live_db, ch)
    pres = PrincipalPresenceState(cfg.presence, db=live_db)
    store = AttachmentStore(cfg, live_db)
    informs = InformService(cfg, live_db, ch, store, pres)
    chat = StubChatController()
    app = create_http_app(
        config=cfg,
        db=live_db,
        channel=ch,
        approvals=svc,
        informs=informs,
        attachments=store,
        presence=pres,
        chat=chat,
    )

    headers = {"Authorization": "Bearer super-secret-token"}
    bridge_headers = {"Authorization": "Bearer desktop-bridge-cb-secret"}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Health is unauthenticated
        h = await client.get("/health")
        assert h.status_code == 200
        assert h.json()["ok"] is True

        # Missing / wrong bearer rejected
        assert (await client.post("/v1/informs", json={"body": "x"})).status_code == 401
        assert (
            await client.post(
                "/v1/informs",
                json={"body": "x"},
                headers={"Authorization": "Bearer wrong"},
            )
        ).status_code == 403

        # Inform works
        n = await client.post(
            "/v1/informs",
            json={"source": "test:inform", "body": "hello principal"},
            headers=headers,
        )
        assert n.status_code == 201
        assert n.json()["ok"] is True

        # Async approval + resolve + conflict on second resolve
        ap_resp = await client.post(
            "/v1/approvals",
            json={
                "source": "test:http",
                "title": "Restart unit",
                "summary": "Restart service X",
                "mode": "async",
            },
            headers=headers,
        )
        assert ap_resp.status_code == 202
        ap_id = ap_resp.json()["id"]
        assert is_valid_entity_id(ap_id, prefix=PREFIX_APPROVAL)

        # Agent token cannot self-approve; desktop-bridge callback token resolves
        assert (
            await client.post(
                f"/v1/approvals/{ap_id}/resolve",
                json={"decision": "approved", "resolved_by": "agent"},
                headers=headers,
            )
        ).status_code == 403

        res1 = await client.post(
            f"/v1/approvals/{ap_id}/resolve",
            json={"decision": "approved", "resolved_by": "desktop"},
            headers=bridge_headers,
        )
        assert res1.status_code == 200
        assert res1.json()["status"] == "approved"
        assert any(
            m["edit_timestamp"] == ap_resp.json()["sent_ts"]
            and "✅ Approved via Desktop" in m["text"]
            for m in ch.sent
        )

        res2 = await client.post(
            f"/v1/approvals/{ap_id}/resolve",
            json={"decision": "denied", "resolved_by": "desktop"},
            headers=bridge_headers,
        )
        assert res2.status_code == 409

        # Inform with conversation_seed (replaces retired /v1/conversations/start)
        seed = await client.post(
            "/v1/informs",
            json={
                "source": "test:seed",
                "title": "Morning brief",
                "body": "Good morning — 3 items ready.",
                "conversation_seed": {
                    "topic": "Morning brief",
                    "context_ref": {"digest_id": 42},
                },
            },
            headers=headers,
        )
        assert seed.status_code == 201
        assert seed.json()["inform_id"].startswith("IN-")

    await informs.stop()
    await svc.stop()


def test_bearer_fail_closed_when_unconfigured() -> None:
    cfg = GatewayConfig(token_admin="")
    ch = _MockChannel()
    chat = StubChatController()
    app = create_http_app(
        config=cfg,
        db=cast(Any, None),
        channel=ch,
        approvals=cast(Any, None),
        chat=chat,
    )
    with TestClient(app) as tc:
        resp = tc.post("/v1/informs", json={"body": "hi"})
        assert resp.status_code == 503


@pytest.mark.asyncio
async def test_approval_in_place_signal_edit_on_ui_desktop_controller_and_expiry() -> None:
    cfg = GatewayConfig(token_admin="tok")
    ch = _MockChannel()
    svc = ApprovalService(cfg, cast(Any, None), ch)

    base = {
        "id": "AP-0194420a-1111-7000-8000-000000003b7e",
        "source": "omp",
        "title": "Restart gateway",
        "sent_ts": 1700000099999,
        "callback_url": None,
        "note": None,
    }

    assert await svc._sync_signal_resolution({**base, "status": "approved", "resolved_by": "ui"})
    assert ch.sent[-1]["edit_timestamp"] == 1700000099999
    assert "✅ Approved via UI" in ch.sent[-1]["text"]

    assert await svc._sync_signal_resolution(
        {**base, "status": "denied", "resolved_by": "controller:peer-controller", "note": "Policy"}
    )
    assert ch.sent[-1]["edit_timestamp"] == 1700000099999
    assert "❌ Denied via peer-controller" in ch.sent[-1]["text"]
    assert "Policy" in ch.sent[-1]["text"]

    assert await svc._sync_signal_resolution({**base, "status": "expired", "resolved_by": "reaper"})
    assert ch.sent[-1]["edit_timestamp"] == 1700000099999
    assert "⏱ Expired" in ch.sent[-1]["text"]

    # Messenger-originated resolutions do not duplicate-edit via _sync_signal_resolution
    count_before = len(ch.sent)
    assert (
        await svc._sync_signal_resolution(
            {**base, "status": "approved", "resolved_by": "messenger:reaction"}
        )
        is False
    )
    assert len(ch.sent) == count_before
