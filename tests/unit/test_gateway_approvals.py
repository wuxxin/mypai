"""Hermetic integration tests for ApprovalService, Postgres LISTEN/NOTIFY, and Starlette HTTP API."""

from __future__ import annotations

import asyncio
import json
from typing import Any, cast

import httpx
import pytest
import pytest_asyncio
from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.approvals import ApprovalService
from mypai.gateway.channels.base import InboundAttachment, OutboundResult
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from tests.unit.gateway_stubs import StubChatController

TEST_DSN = "postgresql://mypai@127.0.0.1:5432/mypai_gateway"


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
        idempotency_key: str | None = None,
        text_mode: str = "normal",
    ) -> OutboundResult:
        self._ts += 1
        self.sent.append(
            {
                "text": text,
                "attachments": attachments or [],
                "quote_ts": quote_ts,
                "idempotency_key": idempotency_key,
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
    db = GatewayDatabase(TEST_DSN, min_size=1, max_size=4)
    try:
        await db.connect()
    except Exception as exc:
        pytest.skip(f"PostgreSQL mypai_gateway unavailable: {exc}")

    # Clean test rows before & after
    async def _cleanup() -> None:
        await db.pool.execute("DELETE FROM principal_approvals WHERE source LIKE 'test:%'")
        await db.pool.execute("DELETE FROM principal_conversation_seeds WHERE source LIKE 'test:%'")
        await db.pool.execute(
            "DELETE FROM principal_outbound_dedup WHERE idempotency_key LIKE 'test:%'"
        )

    await _cleanup()
    yield db
    await _cleanup()
    await db.close()


@pytest.mark.asyncio
async def test_concurrent_double_tap_approval_race_fires_callback_once(
    live_db: GatewayDatabase,
) -> None:
    callbacks: list[dict[str, Any]] = []

    def cb_handler(req: httpx.Request) -> httpx.Response:
        callbacks.append(json.loads(req.content.decode()))
        return httpx.Response(200, json={"ok": True})

    cfg = GatewayConfig(bearer_token="secret-tok")
    ch = _MockChannel()
    client = httpx.AsyncClient(transport=httpx.MockTransport(cb_handler))
    svc = ApprovalService(cfg, live_db, ch, http_client=client)

    try:
        ap = await svc.create_approval(
            source="test:race",
            title="Deploy prod",
            summary="Push v2.0",
            mode="async",
            callback_url="http://callback.local/hook",
            ttl_seconds=60,
        )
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


@pytest.mark.asyncio
async def test_wait_mode_unblocks_via_listen_and_reaper_expires(live_db: GatewayDatabase) -> None:
    cfg = GatewayConfig(bearer_token="secret-tok")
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

        # Test TTL reaper on an already-overdue approval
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
        assert any(f"⏱️ **{ap2['id']}** expired" in m["text"] for m in ch.sent)
    finally:
        await svc.stop()


@pytest.mark.asyncio
async def test_http_api_auth_notify_approvals_and_seeds(live_db: GatewayDatabase) -> None:
    cfg = GatewayConfig(bearer_token="super-secret-token")
    ch = _MockChannel()
    svc = ApprovalService(cfg, live_db, ch)
    chat = StubChatController()
    app = create_http_app(
        config=cfg,
        db=live_db,
        channel=ch,
        approvals=svc,
        chat=chat,
        bridge_callback_token="desktop-bridge-cb-secret",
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
        assert (await client.post("/v1/notifications", json={"text": "x"})).status_code == 401
        assert (
            await client.post(
                "/v1/notifications",
                json={"text": "x"},
                headers={"Authorization": "Bearer wrong"},
            )
        ).status_code == 403

        # Notify works
        n = await client.post(
            "/v1/notifications", json={"text": "hello principal"}, headers=headers
        )
        assert n.status_code == 200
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

        res2 = await client.post(
            f"/v1/approvals/{ap_id}/resolve",
            json={"decision": "denied", "resolved_by": "desktop"},
            headers=bridge_headers,
        )
        assert res2.status_code == 409

        # Conversation seed
        seed = await client.post(
            "/v1/conversations/start",
            json={
                "source": "test:seed",
                "topic": "Morning brief",
                "message": "Good morning — 3 items ready.",
                "context_ref": {"digest_id": 42},
            },
            headers=headers,
        )
        assert seed.status_code == 201
        assert seed.json()["seed_id"] is not None

    await svc.stop()


def test_bearer_fail_closed_when_unconfigured() -> None:
    cfg = GatewayConfig(bearer_token="")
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
        resp = tc.post("/v1/notifications", json={"text": "hi"})
        assert resp.status_code == 503
