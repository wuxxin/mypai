"""Contract tests for principal-mcp and bin/principal-*."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from mypai.mcp.principal import PrincipalGatewayClient, build_server


@pytest.mark.asyncio
async def test_principal_mcp_tools_contract() -> None:
    seen: list[tuple[str, str, dict[str, Any] | None, str | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode()) if req.content else None
        seen.append((req.method, req.url.path, body, req.headers.get("authorization")))
        if req.url.path == "/health":
            return httpx.Response(200, json={"ok": True, "db": True})
        if req.url.path == "/v1/notify":
            return httpx.Response(200, json={"ok": True, "sent_ts": 1234, "chunks": 1})
        if req.url.path == "/v1/approvals" and req.method == "POST":
            return httpx.Response(200, json={"id": "AP-01", "status": "approved"})
        if req.url.path == "/v1/approvals" and req.method == "GET":
            return httpx.Response(200, json={"approvals": [{"id": "AP-01", "status": "pending"}]})
        if req.url.path == "/v1/conversations/start":
            return httpx.Response(201, json={"ok": True, "seed_id": 7, "sent_ts": 5678})
        return httpx.Response(404)

    client = PrincipalGatewayClient(
        base_url="http://127.0.0.1:22085",
        bearer_token="tok-123",
        transport=httpx.MockTransport(handler),
    )
    server = build_server(client)

    tools = await server.list_tools()
    tool_names = {t.name for t in tools}
    assert tool_names == {
        "principal_notify",
        "principal_ask_approval",
        "principal_list_approvals",
        "principal_ask_poll",
        "principal_start_conversation",
        "principal_gateway_health",
    }

    assert (await client.health())["ok"] is True
    assert (await client.notify("hello", idempotency_key="k1"))["sent_ts"] == 1234
    assert (await client.ask_approval(title="T", summary="S", mode="wait", ttl_seconds=60))[
        "status"
    ] == "approved"
    assert len((await client.list_approvals(status="pending"))["approvals"]) == 1
    assert (await client.start_conversation(topic="Digest", message="Ready", context_ref={"a": 1}))[
        "seed_id"
    ] == 7

    for _, _, _, auth in seen:
        assert auth == "Bearer tok-123"
