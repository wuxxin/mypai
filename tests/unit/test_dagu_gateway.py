"""Unit tests for Phase 3 DaguWorkflowTrigger, /workflow UX, and bidirectional approval callbacks."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from mypai.gateway.config import GatewayConfig
from mypai.gateway.media import StagedAttachment
from mypai.gateway.workflow import DaguWorkflowTrigger, parse_dagu_callback_url
from mypai.mcp.workflow import DaguMcpProxy


def test_parse_dagu_callback_url() -> None:
    assert parse_dagu_callback_url("dagu://hybrid-coding/run-123/request_approval") == (
        "hybrid-coding",
        "run-123",
        "request_approval",
    )
    assert parse_dagu_callback_url("dagu://my%20dag/run%2F1/step%202") == (
        "my dag",
        "run/1",
        "step 2",
    )
    assert parse_dagu_callback_url("http://127.0.0.1:9999/cb") is None
    assert parse_dagu_callback_url("dagu://missing-step/run-123") is None
    assert parse_dagu_callback_url("dagu:///run-123/step") is None


@pytest.mark.asyncio
async def test_dagu_list_trigger_status_and_resolve_step() -> None:
    seen: list[tuple[str, str, str | None, dict[str, Any] | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        seen.append((request.method, request.url.path, request.headers.get("authorization"), body))

        if request.method == "GET" and request.url.path == "/api/v1/dags":
            return httpx.Response(
                200,
                json={
                    "dags": [
                        {
                            "fileName": "hybrid-coding",
                            "dag": {
                                "name": "hybrid-coding",
                                "description": "Hybrid omp+agy coding",
                            },
                            "latestDAGRun": {"statusLabel": "succeeded"},
                            "suspended": False,
                        },
                        {
                            "fileName": "daily-digest",
                            "dag": {"name": "daily-digest", "description": "Daily LifeOS digest"},
                            "suspended": True,
                        },
                    ]
                },
            )

        if (
            request.method == "POST"
            and request.url.path == "/api/v1/dags/multimodal-ingest/enqueue"
        ):
            return httpx.Response(200, json={"dagRunId": "019dagu-run-42"})

        if request.method == "POST" and request.url.path == "/api/v1/dags/missing/enqueue":
            return httpx.Response(404, json={"message": "not found"})

        if request.method == "GET" and request.url.path == "/api/v1/dag-runs":
            return httpx.Response(
                200,
                json={
                    "dagRuns": [
                        {
                            "name": "hybrid-coding",
                            "dagRunId": "run-wait-1",
                            "statusLabel": "waiting",
                        },
                        {
                            "name": "multimodal-ingest",
                            "dagRunId": "run-go-2",
                            "statusLabel": "running",
                        },
                        {
                            "name": "daily-digest",
                            "dagRunId": "run-done-3",
                            "statusLabel": "succeeded",
                        },
                    ]
                },
            )

        if request.method == "POST" and request.url.path.endswith("/steps/gate/approve"):
            return httpx.Response(200, json={"resumed": True})

        if request.method == "POST" and request.url.path.endswith("/steps/gate/reject"):
            return httpx.Response(200, json={"rejected": True})

        if request.method == "POST" and request.url.path.endswith("/steps/already_done/approve"):
            return httpx.Response(400, json={"message": "step is not in Waiting status"})

        return httpx.Response(
            500, json={"message": f"unhandled {request.method} {request.url.path}"}
        )

    cfg = GatewayConfig(
        dagu_base_url="http://127.0.0.1:22080",
        dagu_auth_user="mypai",
        dagu_auth_password="secret-dagu-password",
    )
    expected_auth = "Basic " + base64.b64encode(b"mypai:secret-dagu-password").decode("ascii")
    client = httpx.AsyncClient(
        base_url=cfg.dagu_base_url,
        auth=httpx.BasicAuth(cfg.dagu_auth_user, cfg.dagu_auth_password),
        transport=httpx.MockTransport(handler),
    )
    dagu = DaguWorkflowTrigger(cfg, client=client)

    try:
        listed = await dagu.list_workflows()
        assert "Available workflows (2)" in listed
        assert "hybrid-coding [succeeded]" in listed
        assert "daily-digest (suspended)" in listed

        att = StagedAttachment(
            id=1,
            channel="signal",
            envelope_ts=123456,
            file_path=Path("/home/wuxxin/agent-shared/inbox/signal/123_voice.ogg"),
            mime_type="audio/ogg",
            size_bytes=2048,
        )
        triggered = await dagu.trigger("multimodal-ingest", "MODE=summary", attachments=[att])
        assert "019dagu-run-42" in triggered
        assert "INPUT_FILE=/home/wuxxin/agent-shared/inbox/signal/123_voice.ogg" in triggered
        assert "MODE=summary" in triggered

        not_found = await dagu.trigger("missing")
        assert "not found" in not_found

        active = await dagu.active_runs()
        assert len(active) == 2
        assert active[0] == {"name": "hybrid-coding", "dagRunId": "run-wait-1", "status": "waiting"}
        assert active[1] == {
            "name": "multimodal-ingest",
            "dagRunId": "run-go-2",
            "status": "running",
        }

        assert await dagu.resolve_step(
            "hybrid-coding", "run-wait-1", "gate", decision="approved", note="ship it"
        )
        assert await dagu.resolve_step(
            "hybrid-coding", "run-wait-1", "gate", decision="denied", note="needs tests"
        )
        assert await dagu.resolve_step(
            "hybrid-coding", "run-wait-1", "already_done", decision="approved"
        )

        # Verify HTTP Basic Auth header was sent on every call and request bodies match Dagu v2 OpenAPI
        assert all(auth == expected_auth for _, _, auth, _ in seen)
        approve_call = next(b for _, p, _, b in seen if p.endswith("/steps/gate/approve"))
        assert approve_call == {"inputs": {"note": "ship it"}}
        reject_call = next(b for _, p, _, b in seen if p.endswith("/steps/gate/reject"))
        assert reject_call == {"reason": "needs tests"}
    finally:
        await client.aclose()


def test_dagu_mcp_proxy_json_sse_session_and_auth() -> None:
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        payload = json.loads(request.content.decode("utf-8"))
        method = payload.get("method")
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json", "Mcp-Session-Id": "sess-42"},
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"protocolVersion": "2026-07-28"},
                },
            )
        if method == "tools/list":
            sse = 'event: message\ndata: {"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"dagu_read"}]}}\n\n'
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                text=sse,
            )
        return httpx.Response(202)

    client = httpx.Client(
        auth=httpx.BasicAuth("mypai", "pw123"),
        transport=httpx.MockTransport(handler),
    )
    proxy = DaguMcpProxy(
        "http://127.0.0.1:22080/mcp", username="mypai", password="pw123", client=client
    )
    try:
        out1 = proxy.forward_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}))
        assert len(out1) == 1
        assert json.loads(out1[0])["result"]["protocolVersion"] == "2026-07-28"

        out2 = proxy.forward_line(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
        assert len(out2) == 1
        assert json.loads(out2[0])["result"]["tools"][0]["name"] == "dagu_read"
        assert seen_headers[1].get("mcp-session-id") == "sess-42"

        out3 = proxy.forward_line(
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
        )
        assert out3 == []
    finally:
        client.close()


def test_dagu_mcp_proxy_recovers_from_404_stale_session() -> None:
    calls: list[tuple[str, str | None]] = []
    session_counter = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        method = str(payload.get("method") or "")
        sid = request.headers.get("mcp-session-id")
        calls.append((method, sid))
        if method == "initialize":
            session_counter["n"] += 1
            return httpx.Response(
                200,
                headers={
                    "Content-Type": "application/json",
                    "Mcp-Session-Id": f"sess-{session_counter['n']}",
                },
                json={"jsonrpc": "2.0", "id": payload["id"], "result": {"ok": True}},
            )
        if method == "tools/list":
            if sid == "sess-1":
                return httpx.Response(404, text="session not found")
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                json={"jsonrpc": "2.0", "id": payload["id"], "result": {"tools": []}},
            )
        return httpx.Response(202)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    proxy = DaguMcpProxy("http://127.0.0.1:22080/mcp", client=client)
    try:
        proxy.forward_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}))
        out = proxy.forward_line(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
        assert len(out) == 1
        assert json.loads(out[0])["result"] == {"tools": []}
        assert ("tools/list", "sess-1") in calls
        assert ("tools/list", "sess-2") in calls
    finally:
        client.close()
