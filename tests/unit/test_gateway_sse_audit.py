"""Unit tests for InferenceEventBridge, overview host/board contract, and full Gateway SSE push audit."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any, cast

import httpx
import pytest

from mypai.gateway.api import create_http_app
from mypai.gateway.config import BoardConfig, GatewayConfig
from mypai.gateway.events import UiEvent, UiEventBus
from mypai.gateway.inference_bridge import InferenceEventBridge, router_events_url
from mypai.gateway.overview import build_overview, compute_board_summary
from mypai.gateway.presence import PrincipalPresenceState


@pytest.mark.asyncio
async def test_ui_event_bus_preserves_chat_lifecycle_events_over_delta_burst() -> None:
    bus = UiEventBus(max_queue_size=8)
    async with bus.subscribe() as q:
        bus.publish("chat", {"type": "chat_turn_start", "turn_id": 100, "text": "hallo was geht"})
        for idx in range(20):
            bus.publish("chat", {"type": "chat_thinking_delta", "turn_id": 100, "delta": f"t{idx}"})
        bus.publish(
            "chat",
            {
                "type": "chat_turn_done",
                "turn_id": 101,
                "principal_turn_id": 100,
                "reply": "done",
            },
        )
        drained: list[UiEvent] = []
        while not q.empty():
            drained.append(q.get_nowait())
        types = [ev.data.get("type") for ev in drained]
        assert "chat_turn_start" in types
        assert "chat_turn_done" in types


@pytest.mark.asyncio
async def test_inference_event_bridge_forwards_inference_topic_and_reconnects() -> None:
    bus = UiEventBus()
    received: list[UiEvent] = []
    bus.add_listener(received.append)

    attempts = {"count": 0}

    class _StreamTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            attempts["count"] += 1
            assert request.url.path == "/v1/events"
            if attempts["count"] == 1:
                raise httpx.ConnectError("router restarting")

            class _SseStream(httpx.AsyncByteStream):
                async def __aiter__(self) -> AsyncIterator[bytes]:
                    yield b": connected\n\n"
                    yield b": keepalive\n\n"
                    yield (
                        b"id: 1\nevent: request_done\n"
                        b'data: {"seq":1,"event":"request_done","service":"chat","model":"qwen3.8-flash-next",'
                        b'"input_tokens":100,"output_tokens":20,"prompt":"MUST_BE_STRIPPED"}\n\n'
                    )
                    yield (
                        b"id: 2\nevent: health_change\n"
                        b'data: {"seq":2,"event":"health_change","service":"tts","online":false,"degraded":true}\n\n'
                    )
                    await asyncio.sleep(5.0)

            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_SseStream(),
            )

    bridge = InferenceEventBridge(
        router_base_url="http://127.0.0.1:21080/v1",
        event_bus=bus,
        initial_backoff_s=0.02,
        max_backoff_s=0.05,
        transport=_StreamTransport(),
    )
    assert bridge.events_url == "http://127.0.0.1:21080/v1/events"
    assert router_events_url("http://127.0.0.1:21080") == "http://127.0.0.1:21080/v1/events"

    await bridge.start()
    try:
        for _ in range(50):
            if len(received) >= 2:
                break
            await asyncio.sleep(0.02)
        assert attempts["count"] >= 2
        assert bridge.connected is True
        assert bridge.events_forwarded == 2
        assert [ev.topic for ev in received[:2]] == ["inference", "inference"]
        assert received[0].data["router_event"] == "request_done"
        assert received[0].data["service"] == "chat"
        assert "prompt" not in received[0].data
        assert received[1].data["router_event"] == "health_change"
        assert received[1].data["service"] == "tts"
        assert received[1].data["degraded"] is True
    finally:
        await bridge.stop()
    assert bridge.connected is False


def _card(
    card_id: str,
    status: str,
    lane: str = "LOCAL",
    *,
    plan_approved: bool = False,
) -> dict[str, Any]:
    return {
        "id": card_id,
        "title": f"Card {card_id}",
        "description": "desc",
        "source": "test",
        "lane": lane,
        "runner": "omp",
        "status": status,
        "plan_approved": plan_approved,
    }


def test_board_summary_active_and_badge_counts_include_inflight_work() -> None:
    cards = [
        _card("c1", "planning", "LOCAL", plan_approved=False),
        _card("c2", "building", "CLOUD", plan_approved=True),
        _card("c3", "verifying", "CLOUD", plan_approved=True),
        _card("c4", "shipping", "LOCAL", plan_approved=True),
        _card("c5", "planned", "LOCAL", plan_approved=False),
        _card("c6", "planned", "LOCAL", plan_approved=True),
        _card("c7", "review", "CLOUD", plan_approved=True),
        _card("c8", "done", "LOCAL", plan_approved=True),
    ]
    summary = compute_board_summary(cards, BoardConfig())
    assert summary["in_flight_count"] == 4
    assert summary["attention_count"] == 2  # c5 (needs_plan_ok) + c7 (review)
    assert summary["active_count"] == 6  # 4 in-flight + 2 awaiting decision


@pytest.mark.asyncio
async def test_overview_host_contract_and_include_host_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeDb:
        async def ping(self) -> bool:
            return True

        async def fetch_recent_gateway_events(self, limit: int = 30) -> list[dict[str, Any]]:
            del limit
            return []

        async def list_board_cards(self, limit: int = 200) -> list[dict[str, Any]]:
            del limit
            return [
                _card("c-build", "building", "LOCAL", plan_approved=True),
                _card("c-rev", "review", "CLOUD", plan_approved=True),
            ]

    class _FakeChannel:
        name = "signal"
        sse_connected = True

    class _FakeApprovals:
        async def list_open_approvals(self) -> list[dict[str, Any]]:
            return []

        async def list_approvals(self) -> list[dict[str, Any]]:
            return []

    class _FakeBridge:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def get_mypai_units(self) -> dict[str, Any]:
            self.calls.append("mypai_units")
            return {"ok": True, "target": "mypai.target", "services": []}

        async def get_mypai_procs(self) -> dict[str, Any]:
            self.calls.append("mypai_procs")
            return {"ok": True, "slice": "mypai.slice", "processes": [], "tree": []}

        async def _get(self, path: str) -> dict[str, Any]:
            self.calls.append(path)
            if path == "/v1/mypai?target=local-inference":
                return {"ok": True, "target": "local-inference.target", "services": []}
            if path == "/v1/proc?slice=local-inference":
                return {"ok": True, "slice": "local-inference.slice", "processes": [], "tree": []}
            if path == "/v1/inference-host":
                return {
                    "ok": True,
                    "gpus": [{"card": "card1", "role": "dgpu", "vram_used_mib": 1024.0}],
                    "s3_hook": {"installed": True, "freeze_dropin_ok": True},
                }
            return {}

    class _FakeRouting:
        def __init__(self) -> None:
            self.desktop_bridge = _FakeBridge()

    async def fake_probe_http(_client: Any, url: str, **_kwargs: Any) -> dict[str, Any]:
        if url.endswith("/v1/models") or url.endswith("/models"):
            return {
                "ok": True,
                "status_code": 200,
                "latency_ms": 3,
                "body": {"data": [{"id": "qwen3.8-flash-next", "owned_by": "local-inference"}]},
            }
        if url.endswith("/health"):
            return {
                "ok": True,
                "status_code": 200,
                "latency_ms": 2,
                "body": {
                    "status": "ok",
                    "backends": {"chat": "online", "rerank": "disabled"},
                    "backend_details": {
                        "chat": {
                            "role": "chat",
                            "port": 20080,
                            "enabled": True,
                            "online": True,
                            "status": "online",
                            "alias": "qwen3.8-flash-next",
                        },
                        "rerank": {
                            "role": "rerank",
                            "port": 20086,
                            "enabled": False,
                            "online": False,
                            "status": "disabled",
                            "alias": "qwen3-reranker",
                        },
                    },
                    "services": {
                        "expected": ["chat"],
                        "online": ["chat"],
                        "missing": [],
                        "degraded": False,
                    },
                },
            }
        if "/v1/usage" in url:
            return {
                "ok": True,
                "status_code": 200,
                "latency_ms": 4,
                "body": {
                    "services": {"chat": {"calls": 15, "calls_active": 1, "total_tokens": 9000}},
                    "totals": {
                        "calls": 15,
                        "calls_active": 1,
                        "input": 6000,
                        "cached_input": 2000,
                        "output": 1000,
                        "total_tokens": 9000,
                        "cache_pct": 25.0,
                        "total_duration": 12.5,
                        "costs": {"total_cost": 0.0042},
                        "errors_post": {"500": 1},
                        "errors_streaming": {"499": 0},
                    },
                },
            }
        if url.endswith("/v1/status"):
            return {
                "ok": True,
                "status_code": 200,
                "latency_ms": 2,
                "body": {"active_slots": 1, "total_slots": 2},
            }
        return {"ok": True, "status_code": 200, "latency_ms": 1, "body": {}}

    import mypai.gateway.overview as ov_mod

    monkeypatch.setattr(ov_mod, "_probe_http", fake_probe_http)
    cfg = GatewayConfig()
    cfg.router_base_url = "http://127.0.0.1:21080/v1"
    routing = _FakeRouting()

    async def fake_agy_probe() -> dict[str, Any]:
        return {"ok": True, "skipped": False, "latency_ms": 1, "detail": "stub"}

    # 1. include_host=True populates full host contract & active board counts
    snap = await build_overview(
        config=cfg,
        db=cast(Any, _FakeDb()),
        channel=cast(Any, _FakeChannel()),
        approvals=cast(Any, _FakeApprovals()),
        routing=cast(Any, routing),
        started_at=datetime.now(timezone.utc),
        probe_external=True,
        include_host=True,
        agy_probe_fn=fake_agy_probe,
    )
    assert snap["counts"]["board_in_flight"] == 1
    assert snap["counts"]["board_attention"] == 1
    assert snap["counts"]["board_active"] == 2
    assert snap["counts"]["board_badge_count"] == 2
    assert snap["board"]["active_count"] == 2

    host = snap["host"]
    assert host["mypai"]["target"] == "mypai.target"
    assert host["local_inference"]["target"] == "local-inference.target"
    assert host["procs"]["slice"] == "mypai.slice"
    assert host["local_inference_procs"]["slice"] == "local-inference.slice"
    assert host["inference_host"]["gpus"][0]["card"] == "card1"
    assert host["inference_host"]["s3_hook"]["freeze_dropin_ok"] is True

    ir = host["inference_router"]
    assert ir["ok"] is True
    assert ir["status"] == "ok"
    assert ir["ui_url"] == "http://127.0.0.1:21080/ui"
    assert ir["slots"]["active"] == 1
    assert ir["slots"]["total"] == 2
    assert ir["usage_24h"]["calls"] == 15
    assert ir["usage_24h"]["errors"] == 1
    assert any(b["role"] == "chat" and b["calls_24h"] == 15 for b in ir["backends"])

    # 2. include_host=False makes ZERO bridge calls and sets host.inference_router=None
    routing.desktop_bridge.calls.clear()
    snap_no_host = await build_overview(
        config=cfg,
        db=cast(Any, _FakeDb()),
        channel=cast(Any, _FakeChannel()),
        approvals=cast(Any, _FakeApprovals()),
        routing=cast(Any, routing),
        started_at=datetime.now(timezone.utc),
        probe_external=True,
        include_host=False,
        agy_probe_fn=fake_agy_probe,
    )
    assert routing.desktop_bridge.calls == []
    assert snap_no_host["host"]["mypai"] is None
    assert snap_no_host["host"]["local_inference"] is None
    assert snap_no_host["host"]["inference_host"] is None
    assert snap_no_host["host"]["inference_router"] is None


@pytest.mark.asyncio
async def test_all_state_mutating_gateway_routes_publish_sse_events() -> None:
    """Audit EVERY state-mutating route across all Gateway route modules for UiEventBus.publish()."""
    bus = UiEventBus()
    published: list[UiEvent] = []
    bus.add_listener(published.append)

    def _clear() -> list[str]:
        topics = [e.topic for e in published]
        published.clear()
        return topics

    class _StubDb:
        async def ping(self) -> bool:
            return True

        async def upsert_turn_telemetry(self, **kwargs: Any) -> dict[str, Any]:
            return {
                "call_id": kwargs.get("call_id", "call-1"),
                "source": kwargs.get("source", "omp-call"),
                "status": kwargs.get("status", "done"),
            }

        async def list_turn_telemetry(self, **_kwargs: Any) -> list[dict[str, Any]]:
            return []

    class _StubChannel:
        name = "signal"
        sse_connected = True

    class _StubApprovals:
        async def create_approval(self, **_kwargs: Any) -> dict[str, Any]:
            return {"id": "AP-1", "status": "pending", "risk": "normal"}

        async def resolve_approval(self, aid: str, **kwargs: Any) -> dict[str, Any]:
            return {"id": aid, "status": kwargs.get("decision", "approved")}

        async def get_approval(self, aid: str) -> dict[str, Any]:
            return {"id": aid, "status": "pending"}

        async def list_approvals(self, **_kwargs: Any) -> list[dict[str, Any]]:
            return []

    class _StubAsks:
        async def create_ask(self, **_kwargs: Any) -> dict[str, Any]:
            return {"id": "AK-1", "status": "pending"}

        async def answer_ask(self, ask_id: str, **_kwargs: Any) -> dict[str, Any]:
            return {"id": ask_id, "status": "answered"}

        async def close_ask(self, ask_id: str, **kwargs: Any) -> dict[str, Any]:
            return {"id": ask_id, "status": kwargs.get("status", "cancelled")}

        async def get_ask(self, ask_id: str) -> dict[str, Any]:
            return {"id": ask_id, "status": "pending"}

        async def list_asks(self, **_kwargs: Any) -> list[dict[str, Any]]:
            return []

    class _StubInforms:
        async def create_inform(self, **_kwargs: Any) -> dict[str, Any]:
            return {
                "inform_id": "IN-1",
                "routing_target": "desktop",
                "routing_reason": "active",
                "delivery_status": "delivered",
                "attachment_ids": [],
                "deduplicated": False,
            }

        async def delete_inform(self, _iid: str) -> bool:
            return True

        async def mark_read(self, iid: str, **_kwargs: Any) -> dict[str, Any]:
            return {"id": iid, "read_at": "2026-12-18T00:00:00Z"}

        async def react(self, iid: str, emoji: str, **_kwargs: Any) -> dict[str, Any]:
            return {"ok": True, "inform_id": iid, "emoji": emoji}

    class _StubRouting:
        def __init__(self) -> None:
            self.desktop_bridge = None

        async def route_approval(self, **_kwargs: Any) -> dict[str, Any]:
            return {"id": "AP-1", "status": "pending", "risk": "normal"}

        async def route_ask(self, **_kwargs: Any) -> dict[str, Any]:
            return {"id": "AK-1", "status": "pending"}

        async def park_pending(self, **_kwargs: Any) -> dict[str, Any]:
            return {"ok": True, "parked_approvals": 1, "parked_asks": 1}

        async def unpark_all(self, **_kwargs: Any) -> dict[str, Any]:
            return {"ok": True, "resumed_approvals": 1, "resumed_asks": 1}

        async def handle_desktop_dismissed(self, **_kwargs: Any) -> dict[str, Any]:
            return {"ok": True}

        async def request_system_op(self, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
            return 202, {"ok": True, "approval_id": "AP-SYS"}

    class _StubSessions:
        def status(self) -> list[dict[str, Any]]:
            return [{"name": "worker", "state": "idle"}]

        async def start_session(self, name: str) -> dict[str, Any]:
            return {"ok": True, "name": name, "state": "running"}

        async def stop_session(self, name: str, **_kwargs: Any) -> dict[str, Any]:
            return {"ok": True, "name": name, "state": "stopped"}

        async def send_session(self, name: str, **_kwargs: Any) -> dict[str, Any]:
            return {"ok": True, "name": name}

        async def abort_session(self, name: str) -> dict[str, Any]:
            return {"ok": True, "name": name}

    class _StubChat:
        is_busy = False

        def status(self) -> dict[str, Any]:
            return {"name": "principal-chat", "state": "idle", "session_id": "s-1"}

        async def handle_turn(self, _turn: Any) -> str:
            return "hello"

    class _StubBoard:
        async def create_card(self, _req: Any, **_kwargs: Any) -> dict[str, Any]:
            return {"id": "WB-1", "status": "ideas"}

        async def reorder_backlog(self, ids: list[str], **_kwargs: Any) -> list[dict[str, Any]]:
            return [{"id": i} for i in ids]

        async def patch_card(self, cid: str, _req: Any, **_kwargs: Any) -> dict[str, Any]:
            return {"id": cid, "status": "backlog"}

        async def delete_card(self, _cid: str, **_kwargs: Any) -> bool:
            return True

        async def promote_card(self, cid: str, _req: Any, **_kwargs: Any) -> dict[str, Any]:
            return {"id": cid, "status": "backlog"}

        async def approve_plan(self, cid: str, **_kwargs: Any) -> dict[str, Any]:
            return {"id": cid, "plan_approved": True}

        async def ship_card(self, cid: str, **_kwargs: Any) -> dict[str, Any]:
            return {"id": cid, "status": "approved_to_ship"}

        async def request_changes(self, cid: str, _req: Any, **_kwargs: Any) -> dict[str, Any]:
            return {"id": cid, "status": "building"}

        async def replan_card(self, cid: str, _req: Any = None, **_kwargs: Any) -> dict[str, Any]:
            return {"id": cid, "status": "planning"}

        async def park_card(self, cid: str, _req: Any, **_kwargs: Any) -> dict[str, Any]:
            return {"id": cid, "status": "parked"}

        async def resume_card(self, cid: str, **_kwargs: Any) -> dict[str, Any]:
            return {"id": cid, "status": "backlog"}

        async def update_privacy_scope(self, cid: str, _req: Any, **_kwargs: Any) -> dict[str, Any]:
            return {"id": cid, "privacy_scope": "non_private"}

        async def authorize_stage(self, cid: str, _req: Any) -> dict[str, Any]:
            return {"ok": True, "card_id": cid}

        async def complete_stage(self, cid: str, _req: Any) -> dict[str, Any]:
            return {"ok": True, "card_id": cid}

    cfg = GatewayConfig()
    cfg.token_admin = "gw-tok"
    cfg.token_desktop_bridge = "cb-tok"
    cfg.system_ops.allow_agent_requests = True
    presence = PrincipalPresenceState(cfg.presence)

    app = create_http_app(
        config=cfg,
        db=cast(Any, _StubDb()),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        asks=cast(Any, _StubAsks()),
        informs=cast(Any, _StubInforms()),
        routing=cast(Any, _StubRouting()),
        presence=presence,
        sessions=cast(Any, _StubSessions()),
        chat=cast(Any, _StubChat()),
        board=cast(Any, _StubBoard()),
        event_bus=bus,
        probe_external_overview=False,
    )

    gw_hdr = {"Authorization": "Bearer gw-tok"}
    cb_hdr = {"Authorization": "Bearer cb-tok"}
    admin_hdr = {"Authorization": "Bearer gw-tok"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway"
    ) as client:
        # 1. Informs
        assert (
            await client.post("/v1/informs", json={"body": "hi"}, headers=gw_hdr)
        ).status_code == 201
        assert "informs" in _clear()
        assert (
            await client.post("/v1/informs/IN-1/read", json={}, headers=gw_hdr)
        ).status_code == 200
        assert "informs" in _clear()
        assert (
            await client.post("/v1/informs/IN-1/react", json={"emoji": "👍"}, headers=gw_hdr)
        ).status_code == 200
        assert "informs" in _clear()
        assert (await client.delete("/v1/informs/IN-1", headers=gw_hdr)).status_code == 200
        assert "informs" in _clear()

        # 2. Approvals, Park/Unpark, Desktop Dismissed, System Ops
        assert (
            await client.post(
                "/v1/approvals",
                json={"source": "test", "title": "Approve", "summary": "ok", "mode": "async"},
                headers=gw_hdr,
            )
        ).status_code == 202
        assert "approvals" in _clear()
        assert (
            await client.post(
                "/v1/approvals/AP-1/resolve",
                json={"decision": "approved", "resolved_by": "desktop"},
                headers=cb_hdr,
            )
        ).status_code == 200
        assert "approvals" in _clear()
        assert (await client.delete("/v1/approvals/AP-1", headers=gw_hdr)).status_code == 200
        assert "approvals" in _clear()

        assert (
            await client.post(
                "/v1/presence/mobile",
                json={"lan_reachable": True, "phone_call_active": True, "call_state": "talking"},
                headers=cb_hdr,
            )
        ).status_code == 200
        assert "presence" in _clear()

        assert (
            await client.post(
                "/v1/desktop/dismissed",
                json={"request_id": "AP-1", "kind": "approval", "notification_id": 1, "reason": 2},
                headers=cb_hdr,
            )
        ).status_code == 200
        assert "approvals" in _clear()

        assert (
            await client.post(
                "/v1/system/restart",
                json={"unit": "mypai-gateway.service"},
                headers=admin_hdr,
            )
        ).status_code == 202
        assert "approvals" in _clear()

        assert (
            await client.post(
                "/v1/system/upgrade",
                json={"target": "mypai"},
                headers=admin_hdr,
            )
        ).status_code == 202
        assert "approvals" in _clear()

        # 3. Asks
        assert (
            await client.post(
                "/v1/asks",
                json={
                    "source": "test",
                    "question": "Proceed?",
                    "options": ["Yes", "No"],
                    "mode": "async",
                },
                headers=gw_hdr,
            )
        ).status_code == 202
        assert "asks" in _clear()
        assert (
            await client.post(
                "/v1/asks/AK-1/answer",
                json={"answer": "Yes", "resolved_by": "desktop"},
                headers=cb_hdr,
            )
        ).status_code == 200
        assert "asks" in _clear()
        assert (await client.delete("/v1/asks/AK-1", headers=gw_hdr)).status_code == 200
        assert "asks" in _clear()

        # 4. Presence
        assert (
            await client.post(
                "/v1/presence/desktop",
                json={
                    "active": True,
                    "idle_ms": 0,
                    "locked": False,
                    "dnd": False,
                    "connected": True,
                },
                headers=cb_hdr,
            )
        ).status_code == 200
        assert "presence" in _clear()
        assert (
            await client.post("/v1/presence/dnd", json={"enabled": True}, headers=gw_hdr)
        ).status_code == 200
        assert "presence" in _clear()

        # 5. Sessions
        assert (await client.post("/v1/sessions/worker/start", headers=gw_hdr)).status_code == 200
        assert "sessions" in _clear()
        assert (
            await client.post("/v1/sessions/worker/send", json={"message": "hi"}, headers=gw_hdr)
        ).status_code == 200
        assert "sessions" in _clear()
        assert (await client.post("/v1/sessions/worker/abort", headers=gw_hdr)).status_code == 200
        assert "sessions" in _clear()
        assert (await client.post("/v1/sessions/worker/stop", headers=gw_hdr)).status_code == 200
        assert "sessions" in _clear()

        # 6. Chat
        assert (
            await client.post(
                "/v1/chat/turns",
                json={"text": "hello", "source_channel": "terminal"},
                headers=gw_hdr,
            )
        ).status_code == 200
        assert "chat" in _clear()

        # 7. Telemetry
        assert (
            await client.post(
                "/v1/telemetry/turns",
                json={
                    "call_id": "call-1",
                    "source": "omp-call",
                    "lane": "local",
                    "status": "done",
                },
                headers=gw_hdr,
            )
        ).status_code == 200
        assert "telemetry" in _clear()

        # 8. Work Board (/v1/board/* and /internal/board/*)
        board_calls = [
            ("POST", "/v1/board/cards", {"title": "Test card", "description": "Details"}),
            ("POST", "/v1/board/reorder", {"ordered_ids": ["WB-1"]}),
            ("PATCH", "/v1/board/cards/WB-1", {"title": "Updated"}),
            ("POST", "/v1/board/cards/WB-1/promote", {}),
            ("POST", "/v1/board/cards/WB-1/approve-plan", {}),
            ("POST", "/v1/board/cards/WB-1/ship", {}),
            ("POST", "/v1/board/cards/WB-1/request-changes", {"feedback": "fix tests"}),
            ("POST", "/v1/board/cards/WB-1/replan", {}),
            ("POST", "/v1/board/cards/WB-1/park", {"reason": "someday"}),
            ("POST", "/v1/board/cards/WB-1/resume", {}),
            (
                "POST",
                "/v1/board/cards/WB-1/privacy-scope",
                {"privacy_scope": "non_private", "confirm_downgrade": True},
            ),
            ("DELETE", "/v1/board/cards/WB-1", None),
            (
                "POST",
                "/internal/board/cards/WB-1/authorize-stage",
                {"stage": "plan", "lane": "LOCAL", "dagu_run_id": "run-1"},
            ),
            (
                "POST",
                "/internal/board/cards/WB-1/stage-complete",
                {"stage": "plan", "lane": "LOCAL", "dagu_run_id": "run-1", "outcome": "ok"},
            ),
        ]
        for method, path, body in board_calls:
            hdrs = cb_hdr if path.startswith("/internal/") else gw_hdr
            resp = await client.request(method, path, json=body, headers=hdrs)
            assert resp.status_code in (200, 201), (
                f"{method} {path} -> {resp.status_code}: {resp.text}"
            )
            assert "board" in _clear(), f"{method} {path} failed to publish 'board' SSE event"
