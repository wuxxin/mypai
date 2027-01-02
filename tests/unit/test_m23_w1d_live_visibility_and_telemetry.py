"""Unit tests for Milestone 23 Wave 1 Track D (Unified Live Visibility, Telemetry/ROI & Router fixes)."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from starlette.testclient import TestClient

from mypai.cli.agy_hook import run_hook as run_agy_hook
from mypai.cli.telemetry import TelemetryReporter
from mypai.gateway.api import create_http_app
from mypai.gateway.approvals import ApprovalService
from mypai.gateway.biofeedback import WELLTRACK_BODY_PARTS, BioFeedbackSnapshotReader
from mypai.gateway.chat_memory import (
    distill_session_friction_and_issues,
    embed_text,
    summarize_transcript_via_router,
)
from mypai.gateway.config import (
    BioFeedbackConfig,
    DecisionJudgeConfig,
    DecisionPolicyRule,
    GatewayConfig,
    NamedSessionConfig,
)
from mypai.gateway.decisions import DecisionEngine, DecisionRequest
from mypai.gateway.events import UiEventBus
from mypai.gateway.gateway_llm import GatewayLlmRunner
from mypai.gateway.live_calls import LiveCallRegistry
from mypai.gateway.rpc_session_base import BaseRpcSession, parent_call_scope
from mypai.gateway.telemetry import compute_hook_guard_roi
from mypai.gateway.ui_auth import UiAuthManager
from mypai.http_clients import (
    CALL_ID_HEADER,
    PARENT_CALL_ID_HEADER,
    RESOLVED_MODEL_HEADER,
    GatewayClient,
    RouterClient,
)
from mypai.inference import router as router_mod

REPO_ROOT = Path(__file__).resolve().parents[2]


class _NoopChannel:
    sse_connected = True

    async def start(self) -> None:
        return

    async def stop(self) -> None:
        return

    async def send_message(self, text: str, **kwargs: Any) -> int | None:
        return None

    async def send_text(self, text: str, **kwargs: Any) -> int | None:
        return None

    async def send_reaction(self, target_ts: int, emoji: str) -> bool:
        return True

    async def remove_reaction(self, target_ts: int, emoji: str) -> bool:
        return True

    async def send_typing(self, *, stop: bool = False) -> bool:
        return True


class _MemoryTelemetryDb:
    """In-memory stub DB validating strictly numeric/metadata writes."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.upsert_calls: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []

    async def ping(self) -> bool:
        return True

    async def upsert_turn_telemetry(self, **kwargs: Any) -> dict[str, Any]:
        self.upsert_calls.append(dict(kwargs))
        cid = str(kwargs["call_id"])
        existing = self.rows.get(cid, {})
        merged = {**existing, **kwargs}
        merged["metadata"] = {
            **(existing.get("metadata") or {}),
            **(kwargs.get("metadata") or {}),
        }
        self.rows[cid] = merged
        return dict(merged)

    async def list_turn_telemetry(self, **kwargs: Any) -> list[dict[str, Any]]:
        return list(self.rows.values())

    async def insert_gateway_event(self, **kwargs: Any) -> None:
        self.events.append(dict(kwargs))

    async def insert_decision_audit(self, **kwargs: Any) -> str:
        return str(kwargs.get("audit_id") or "DA-test")


class _StubWorkflows:
    def __init__(self, run_info: dict[str, Any], logs: dict[tuple[str, str], str]) -> None:
        self._run_info = run_info
        self._logs = logs

    async def get_dag_run(self, dag_name: str, run_id: str) -> dict[str, Any] | None:
        return dict(self._run_info)

    async def get_step_log(
        self,
        dag_name: str,
        run_id: str,
        step_name: str,
        *,
        tail: int = 80,
        stream: str = "stdout",
    ) -> dict[str, Any] | None:
        return {"content": self._logs.get((step_name, stream), "")}


def _make_gateway_app(
    db: _MemoryTelemetryDb,
    *,
    bus: UiEventBus | None = None,
    live_calls: LiveCallRegistry | None = None,
    workflows: Any = None,
    router_base_url: str = "http://127.0.0.1:21080/v1",
) -> tuple[Any, UiAuthManager]:
    cfg = GatewayConfig(
        token_admin="gw-secret",
        ui_password="ui-secret-password",
        router_base_url=router_base_url,
    )
    eff_bus = bus or UiEventBus()
    auth = UiAuthManager(db=None, ui_password="ui-secret-password")
    channel: Any = _NoopChannel()
    db_any: Any = db
    approvals = ApprovalService(cfg, db_any, channel, event_bus=eff_bus)
    app = create_http_app(
        config=cfg,
        db=db_any,
        channel=channel,
        approvals=approvals,
        event_bus=eff_bus,
        ui_auth=auth,
        live_calls=live_calls,
        workflows=workflows,
        probe_external_overview=False,
    )
    return app, auth


@pytest.mark.asyncio
async def test_live_call_registry_scrubbing_ttl_eviction_abort_and_roster() -> None:
    now_t = 100.0
    bus = UiEventBus()
    published: list[tuple[str, dict[str, Any]]] = []
    bus.add_listener(lambda ev: published.append((ev.topic, ev.data)))

    reg = LiveCallRegistry(
        event_bus=bus,
        max_entries=10,
        ttl_seconds=30.0,
        clock=lambda: now_t,
    )

    aborted_flag = False

    async def _on_abort() -> None:
        nonlocal aborted_flag
        aborted_flag = True

    snap = reg.upsert(
        call_id="CL-gw-01",
        root_session_class="gateway",
        actor="decision:review-judge",
        model="chat",
        thinking="Checking secret Bearer supersecret123456 and sk-proj-abcdef1234567890",
        text_preview="kpxc://vault/secret-entry ok",
        tools=[{"id": "t1", "name": "read", "status": "running", "preview": "password=mysecret"}],
        input_tokens=120,
        output_tokens=30,
        status="running",
    )
    reg.register_abort("CL-gw-01", _on_abort)

    assert "supersecret123456" not in snap["thinking"]
    assert "sk-proj-abcdef1234567890" not in snap["thinking"]
    assert "[REDACTED]" in snap["thinking"]
    assert "[REDACTED]" in snap["text_preview"]
    assert "mysecret" not in snap["tools"][0]["preview"]

    roster_active = reg.gateway_roster_snapshot()
    assert roster_active["name"] == "mypai-gateway"
    assert roster_active["state"] == "running"
    assert roster_active["busy"] is True
    assert roster_active["in_flight_count"] == 1
    assert roster_active["active_tokens"]["total"] == 150
    assert roster_active["active_calls"][0]["abortable"] is True

    # Abort running call -> callback executes and state becomes idle
    res = await reg.abort("CL-gw-01")
    assert res["ok"] is True
    assert res["aborted"] is True
    assert aborted_flag is True
    assert res["status"] == "cancelled"

    roster_idle = reg.gateway_roster_snapshot()
    assert roster_idle["state"] == "idle"
    assert roster_idle["in_flight_count"] == 0
    assert len(roster_idle["recent_calls"]) == 1

    # Advance clock past TTL -> terminal record evicted
    now_t = 140.0
    assert reg.get("CL-gw-01") is None
    assert any(topic == "live_calls" for topic, _ in published)
    assert any(
        topic == "sessions" and data.get("name") == "mypai-gateway" for topic, data in published
    )


@pytest.mark.asyncio
async def test_gateway_llm_runner_numeric_db_invariant_headers_and_abort() -> None:
    db = _MemoryTelemetryDb()
    reg = LiveCallRegistry()
    cfg = GatewayConfig(router_base_url="http://127.0.0.1:21080/v1")
    runner = GatewayLlmRunner(cfg, db=cast(Any, db), live_calls=reg)

    seen_headers: dict[str, str] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update({k.lower(): v for k, v in request.headers.items()})
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(
                200,
                json={
                    "model": "qwen3-embedding",
                    "data": [{"embedding": [0.1, 0.2, 0.3]}],
                    "usage": {"prompt_tokens": 12},
                },
                headers={RESOLVED_MODEL_HEADER: "qwen3-embedding"},
            )
        return httpx.Response(
            200,
            json={
                "model": "qwen3.8-flash-next",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "PRIVATE_ASSISTANT_OUTPUT Bearer tok999999",
                            "reasoning_content": "PRIVATE_THINKING_TRACE",
                        }
                    }
                ],
                "usage": {"prompt_tokens": 80, "completion_tokens": 25},
            },
            headers={RESOLVED_MODEL_HEADER: "qwen3.8-flash-next"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
        with parent_call_scope("CL-parent-gw-01"):
            res = await runner.chat_completions(
                {"model": "chat", "messages": [{"role": "user", "content": "SECRET_PROMPT"}]},
                actor="decision:review-judge",
                http_client=http_client,
            )
            emb = await runner.embeddings(
                text="clean text to embed",
                actor="chat_memory:embed",
                http_client=http_client,
            )

    assert res.call_id.startswith("CL-")
    assert res.resolved_model == "qwen3.8-flash-next"
    assert res.usage["input_tokens"] == 80
    assert res.usage["output_tokens"] == 25
    assert seen_headers[CALL_ID_HEADER.lower()] == emb.call_id
    assert seen_headers[PARENT_CALL_ID_HEADER.lower()] == "CL-parent-gw-01"
    assert emb.embedding == [0.1, 0.2, 0.3]

    # HARD INVARIANT: Postgres rows must contain ZERO prompt/text/thinking/tool payloads
    db_row = db.rows[res.call_id]
    assert db_row["root_session_class"] == "gateway"
    assert db_row["status"] == "done"
    assert db_row["input_tokens"] == 80
    assert db_row["output_tokens"] == 25
    serialized_db = json.dumps(db_row, default=str)
    assert "SECRET_PROMPT" not in serialized_db
    assert "PRIVATE_ASSISTANT_OUTPUT" not in serialized_db
    assert "PRIVATE_THINKING_TRACE" not in serialized_db

    # RAM LiveCallRegistry holds scrubbed preview
    live = reg.get(res.call_id)
    assert live is not None
    assert "PRIVATE_ASSISTANT_OUTPUT" in live["text_preview"]
    assert "tok999999" not in live["text_preview"]
    assert "[REDACTED]" in live["text_preview"]
    assert "PRIVATE_THINKING_TRACE" in live["thinking"]


@pytest.mark.asyncio
async def test_decisions_and_chat_memory_route_through_gateway_llm_runner(tmp_path: Path) -> None:
    db = _MemoryTelemetryDb()
    reg = LiveCallRegistry()
    prompt_file = tmp_path / "judge.md"
    prompt_file.write_text("Return JSON verdict.", encoding="utf-8")

    cfg = GatewayConfig(router_base_url="http://127.0.0.1:21080/v1")
    cfg.chat.friction_capture_enabled = True
    cfg.decisions.enabled = True
    cfg.decisions.judges = {
        "review-judge": DecisionJudgeConfig(
            runner="direct_llm",
            model="chat",
            prompt_file=prompt_file,
        )
    }
    cfg.decisions.policies = [
        DecisionPolicyRule(kind="approval", mode="delegate", judge="review-judge")
    ]
    runner = GatewayLlmRunner(cfg, db=cast(Any, db), live_calls=reg)

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get(CALL_ID_HEADER, "").startswith("CL-")
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"embedding": [0.5, 0.5]}]})
        body = json.loads(request.content.decode("utf-8"))
        sys_msg = body["messages"][0]["content"]
        if "Return JSON verdict" in sys_msg:
            content = json.dumps(
                {"decision": "approve", "confidence": "high", "reason": "Safe change"}
            )
        elif "FRICTION" in sys_msg:
            content = json.dumps({"items": []})
        else:
            content = json.dumps({"summary": "Done summary", "topics": ["telemetry"]})
        return httpx.Response(
            200,
            json={"model": "qwen3.8-flash-next", "choices": [{"message": {"content": content}}]},
        )

    class _StubBoard:
        async def list_cards(self, limit: int = 200) -> list[dict[str, Any]]:
            return []

        async def create_card(self, req: Any, actor: str = "") -> dict[str, Any]:
            return {"id": "WK-1"}

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
        engine = DecisionEngine(cfg, db=cast(Any, db), http_client=http_client, gateway_llm=runner)
        ev = await engine.evaluate(
            DecisionRequest(
                kind="approval",
                source="test",
                origin_type="workflow",
                risk_level="low",
                title="Run tests",
            )
        )
        assert ev.verdict is not None
        assert ev.verdict.decision == "approve"

        vec = await embed_text(cfg, http_client, "hello world", gateway_llm=runner)
        assert vec == [0.5, 0.5]
        summary = await summarize_transcript_via_router(
            cfg, http_client, "principal: hi\nassistant: hello", gateway_llm=runner
        )
        assert summary is not None and "Done summary" in summary
        filed = await distill_session_friction_and_issues(
            cfg,
            http_client,
            "principal: hi",
            board=_StubBoard(),
            session_id="s1",
            gateway_llm=runner,
        )
        assert filed == []

    gw_calls = reg.list_calls(root_session_class="gateway")
    actors = {c["actor"] for c in gw_calls}
    assert "decision:review-judge" in actors
    assert "chat_memory:embed" in actors
    assert "chat_memory:summary" in actors
    assert "chat_memory:friction" in actors


def test_telemetry_live_endpoint_ram_only_and_ui_gateway_dagu_routes() -> None:
    db = _MemoryTelemetryDb()
    reg = LiveCallRegistry()
    workflows = _StubWorkflows(
        run_info={
            "statusLabel": "running",
            "startedAt": "2027-01-02T10:00:00Z",
            "nodes": [{"name": "build_step", "statusLabel": "running"}],
        },
        logs={("build_step", "stdout"): "Running build with Bearer secret999"},
    )
    app, auth = _make_gateway_app(db, live_calls=reg, workflows=workflows)
    client = TestClient(app)

    # 1. POST /v1/telemetry/turns/{call_id}/live updates RAM ONLY (0 DB writes!)
    r_live = client.post(
        "/v1/telemetry/turns/CL-dagu-step-1/live",
        headers={"Authorization": "Bearer gw-secret"},
        json={
            "source": "workflow:plan-cloud",
            "caller_type": "workflow",
            "dag_name": "plan-cloud",
            "run_id": "run-42",
            "model": "chat",
            "thinking": "Planning Bearer secret123",
            "text_preview": "Drafting spec...",
            "tools": [{"id": "t1", "name": "grep", "status": "done", "duration_ms": 12}],
            "tokens": {"input": 500, "output": 120},
            "status": "running",
        },
    )
    assert r_live.status_code == 200
    assert len(db.upsert_calls) == 0  # HARD INVARIANT: zero Postgres writes on /live!
    assert "[REDACTED]" in r_live.json()["live"]["thinking"]

    # 2. POST /v1/telemetry/turns with live_only=True also skips Postgres
    r_live_only = client.post(
        "/v1/telemetry/turns",
        headers={"Authorization": "Bearer gw-secret"},
        json={
            "call_id": "CL-dagu-step-1",
            "live_only": True,
            "source": "workflow:plan-cloud",
            "text_preview": "Updated preview",
            "status": "running",
        },
    )
    assert r_live_only.status_code == 200
    assert len(db.upsert_calls) == 0

    # 3. Seed one active gateway call with abort callback
    aborted: list[bool] = []
    reg.upsert(
        call_id="CL-gw-active-1",
        root_session_class="gateway",
        actor="decision:review-judge",
        model="qwen3.8-flash-next",
        status="running",
    )
    reg.register_abort("CL-gw-active-1", lambda: aborted.append(True))

    # 4. Cookie-only enforcement on /ui/sessions/live/gateway and /ui/sessions/live/call/{id}
    assert (
        client.get(
            "/ui/sessions/live/gateway", headers={"Authorization": "Bearer gw-secret"}
        ).status_code
        == 401
    )
    assert (
        client.get(
            "/ui/sessions/live/call/CL-gw-active-1",
            headers={"Authorization": "Bearer gw-secret"},
        ).status_code
        == 401
    )

    # Authenticate UI session cookie
    login = client.post(
        "/ui/login",
        json={"username": "mypai", "password": "ui-secret-password"},
    )
    assert login.status_code == 200
    csrf = login.json()["csrf_token"]
    ui_hdrs = {
        "X-CSRF-Token": csrf,
        "Origin": "http://testserver",
        "Sec-Fetch-Site": "same-origin",
    }

    # 5. GET /ui/sessions/live/gateway returns mypai-gateway Roster entity
    r_gw = client.get("/ui/sessions/live/gateway", headers=ui_hdrs)
    assert r_gw.status_code == 200
    gw_body = r_gw.json()
    assert gw_body["name"] == "mypai-gateway"
    assert gw_body["state"] == "running"
    assert gw_body["in_flight_count"] == 1

    # 6. GET /ui/sessions/live/call/{call_id}
    r_call = client.get("/ui/sessions/live/call/CL-dagu-step-1", headers=ui_hdrs)
    assert r_call.status_code == 200
    assert r_call.json()["live"]["call_id"] == "CL-dagu-step-1"
    assert r_call.json()["live"]["text_preview"] == "Updated preview"

    # 7. GET /ui/sessions/live/dagu/{dag}/{run} includes active_calls[] + scrubbed step logs
    r_dagu = client.get("/ui/sessions/live/dagu/plan-cloud/run-42", headers=ui_hdrs)
    assert r_dagu.status_code == 200
    dagu_body = r_dagu.json()
    assert len(dagu_body["active_calls"]) == 1
    assert dagu_body["active_calls"][0]["call_id"] == "CL-dagu-step-1"
    assert len(dagu_body["steps"]) == 1
    assert "[REDACTED]" in dagu_body["steps"][0]["log_tail"]

    # 8. POST /ui/sessions/gateway/abort/{call_id} aborts running call
    r_abort = client.post(
        "/ui/sessions/gateway/abort/CL-gw-active-1",
        headers=ui_hdrs,
    )
    assert r_abort.status_code == 200
    assert r_abort.json()["aborted"] is True
    assert aborted == [True]

    # Aborting again -> 409 already cancelled
    r_abort2 = client.post(
        "/ui/sessions/gateway/abort/CL-gw-active-1",
        headers=ui_hdrs,
    )
    assert r_abort2.status_code == 409


@pytest.mark.asyncio
async def test_rpc_session_base_wires_fetch_context_breakdown_for_roi() -> None:
    db = _MemoryTelemetryDb()
    cfg = GatewayConfig()

    class _FakeRpc:
        name = "lifeos-ops"
        session_id = "sess-ctx-1"
        session_title = "LifeOS Ops"
        state = "active"
        is_active = True
        busy = False
        session_file = None

        def __init__(self, owner: BaseRpcSession) -> None:
            self.sent: list[dict[str, Any]] = []
            self._owner = owner

        async def send_rpc(self, payload: dict[str, Any]) -> None:
            self.sent.append(payload)
            if payload.get("type") == "get_context_breakdown":
                # Simulate async RPC response frame arriving from omp v19.9.1
                self._owner._observe_frame_durable_telemetry(
                    {
                        "type": "response",
                        "id": payload["id"],
                        "command": "get_context_breakdown",
                        "success": True,
                        "data": {
                            "contextWindow": 240384,
                            "usedTokens": 12400,
                            "freeTokens": 227984,
                            "autoCompactBufferTokens": 16000,
                            "categories": [
                                {"id": "system", "label": "System Prompt", "tokens": 4400},
                                {"id": "messages", "label": "Messages", "tokens": 8000},
                            ],
                        },
                    }
                )

    spec = NamedSessionConfig(name="lifeos-ops", kind="agent", cwd=Path("/tmp"))
    sess = BaseRpcSession(cfg, spec, db=cast(Any, db))
    fake_rpc = _FakeRpc(sess)
    sess._rpc = cast(Any, fake_rpc)

    cid = await sess._begin_durable_turn_telemetry(turn_id="TN-1")
    await sess._finish_durable_turn_telemetry(status="completed")

    assert any(cmd.get("type") == "get_context_breakdown" for cmd in fake_rpc.sent)
    row = db.rows[cid]
    assert "context_breakdown" in row["metadata"]
    assert row["metadata"]["context_breakdown"]["usedTokens"] == 12400

    roi = compute_hook_guard_roi(list(db.rows.values()), range_key="7d")
    assert roi.context_breakdown.samples == 1
    assert roi.context_breakdown.avg_used_tokens == 12400.0


def test_router_range_24h_499_separation_and_tiny_ctx_escalation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "usage.db"
    monkeypatch.setattr(router_mod, "get_usage_db_path", lambda: str(db_file))
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", False)
    with router_mod._db_lock:
        if router_mod._db_conn is not None:
            router_mod._db_conn.close()
            router_mod._db_conn = None
    router_mod.usage_data_memory.clear()
    router_mod.get_db_connection()

    # Insert one benign 499 cancel and one real 500 error today, plus one old day
    router_mod.add_usage_record(
        agent="zed",
        service="fim",
        model="qwen2.5-coder-fim",
        uncached_input=50,
        cached_input=0,
        cached_write=0,
        output=0,
        is_streaming=True,
        status_code=499,
        duration=0.1,
        call_id="CL-cancel-499",
        endpoint="/v1/completions",
        error="HTTP 499 (client_closed_request)",
    )
    router_mod.add_usage_record(
        agent="dagu",
        service="tiny",
        model="nanbeige4.3-3b",
        uncached_input=100,
        cached_input=0,
        cached_write=0,
        output=0,
        is_streaming=True,
        status_code=500,
        duration=0.5,
        call_id="CL-real-500",
        endpoint="/v1/chat/completions",
        error="HTTP 500 (backend_error)",
    )
    # Seed a historical day to ensure range=24h does NOT fall back to all-time
    router_mod.usage_data_memory["2020-01-01"] = {
        "old": {
            "chat": {
                "qwen3.8-flash-next": {
                    "calls": 99,
                    "streaming_calls": 0,
                    "calls_post": 99,
                    "input": 9999,
                    "cached_input": 0,
                    "cached_write": 0,
                    "output": 999,
                    "duration_post": 10.0,
                    "duration_streaming": 0.0,
                    "errors_streaming": dict(router_mod.STATIC_ERRORS_TEMPLATE),
                    "errors_post": dict(router_mod.STATIC_ERRORS_TEMPLATE),
                }
            }
        }
    }

    m_24h = router_mod.get_cumulative_metrics(range_filter="24h")
    m_1d = router_mod.get_cumulative_metrics(range_filter="1d")
    assert m_24h["totals"]["calls"] == m_1d["totals"]["calls"] == 2
    assert m_24h["totals"]["total_errors"] == 1
    assert m_24h["totals"]["client_cancels"] == 1
    fim_hier = next(x for x in m_24h["models_hierarchy"] if x["model"] == "qwen2.5-coder-fim")
    assert fim_hier["error_calls"] == 0
    assert fim_hier["client_cancels"] == 1

    audit = router_mod.get_usage_audit(range_filter="24h")
    assert audit["total_errors"] == 1
    assert audit["client_cancels"] == 1
    assert "499" not in audit["errors_by_status"]
    assert audit["errors_by_status"] == {"500": 1}

    # Weekly error bucket summary also separates 499 from total_errors
    wb = router_mod._summarize_http_error_buckets({"499": 10181, "400": 73, "500": 7})
    assert wb["total_errors"] == 80
    assert wb["status_499"] == 10181
    assert wb["client_cancels"] == 10181
    assert wb["status_4xx"] == 73
    assert "499" not in wb["errors_by_status"]

    # Pre-flight tiny context-overflow escalation -> chat
    monkeypatch.setattr(
        router_mod,
        "get_enabled_services",
        lambda: {"chat": True, "tiny": True, "embedding": True, "stt": True, "tts": True},
    )
    monkeypatch.setattr(router_mod, "available_services", {"chat", "tiny"})
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", True)
    huge_text = "x " * 25000  # > 12288 est tokens
    client = TestClient(router_mod.app)
    resp = client.post(
        "/v1/chat/completions",
        headers={"X-Client-Id": "dagu"},
        json={
            "model": "tiny",
            "stream": False,
            "messages": [{"role": "user", "content": huge_text}],
        },
    )
    assert resp.status_code == 200
    assert resp.headers.get("X-MyPAI-Fallback-From") == "tiny"
    assert resp.headers.get(RESOLVED_MODEL_HEADER) == router_mod.resolve_service_physical_model(
        "chat"
    )

    # Reactive HTTP 400 exceed_context_size_error fallback on streaming tiny -> chat
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", False)
    seen_ports: list[int | None] = []

    def _reactive_handler(request: httpx.Request) -> httpx.Response:
        seen_ports.append(request.url.port)
        if request.url.port == 20081:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "type": "exceed_context_size_error",
                        "message": "request (17000 tokens) exceeds the available context size (16384 tokens)",
                    }
                },
            )
        sse_body = (
            'data: {"id":"chatcmpl-fb","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"fallback ok"}}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=sse_body.encode("utf-8"),
        )

    fake_upstream = httpx.AsyncClient(transport=httpx.MockTransport(_reactive_handler))
    monkeypatch.setattr(router_mod, "client", fake_upstream)
    resp2 = client.post(
        "/v1/chat/completions",
        headers={"X-Client-Id": "dagu"},
        json={
            "model": "tiny",
            "stream": True,
            "messages": [{"role": "user", "content": "moderate prompt"}],
        },
    )
    assert resp2.status_code == 200
    assert resp2.headers.get("X-MyPAI-Fallback-From") == "tiny"
    assert resp2.headers.get(RESOLVED_MODEL_HEADER) == router_mod.resolve_service_physical_model(
        "chat"
    )
    assert "fallback ok" in resp2.text
    assert seen_ports == [20081, 20080]


def test_cli_telemetry_reporter_throttling_and_agy_hook_heartbeats(tmp_path: Path) -> None:
    posted: list[tuple[str, dict[str, Any]]] = []

    def _capture(url: str, payload: dict[str, Any], token: str, timeout: float) -> None:
        posted.append((url, payload))

    rep = TelemetryReporter(
        runner="omp-call",
        lane="local",
        source="workflow:build",
        gateway_url="http://127.0.0.1:22085",
        gateway_token="tok",
        environ={"DAG_NAME": "build-cloud", "DAG_RUN_ID": "run-77"},
        post_fn=_capture,
    )
    assert rep.dag_name == "build-cloud"
    assert rep.run_id == "run-77"
    assert rep.session_id == "dagu:build-cloud:run-77"

    p1 = rep.push_live(thinking="step 1", force=False)
    p2 = rep.push_live(thinking="step 2", force=False)  # throttled within 500ms
    p3 = rep.push_live(thinking="tool done", force=True)  # tool boundary bypasses throttle
    rep.flush(timeout=1.0)

    assert p1 is not None
    assert p2 is None
    assert p3 is not None
    live_posts = [url for url, _ in posted if url.endswith("/live")]
    assert len(live_posts) == 2

    # agy_hook PreInvocation heartbeat after >=60s & rollover closing orphaned child turn
    hook_posts: list[dict[str, Any]] = []

    def _hook_post(url: str, payload: Any, token: str, timeout: float) -> bool:
        hook_posts.append(dict(payload))
        return True

    env = {
        "MYPAI_GATEWAY_TOKEN": "tok",
        "XDG_RUNTIME_DIR": str(tmp_path),
    }
    cid = "11111111-2222-4333-8444-555555555555"
    run_agy_hook(
        environ=env,
        stdin=io.StringIO(
            json.dumps(
                {"conversationId": cid, "hookEventName": "PreInvocation", "invocationNum": 0}
            )
        ),
        post_fn=_hook_post,
        now_epoch=1000.0,
    )
    assert len(hook_posts) == 2  # root + t1
    # Immediate invNum=1 (<60s) skipped
    run_agy_hook(
        environ=env,
        stdin=io.StringIO(
            json.dumps(
                {"conversationId": cid, "hookEventName": "PreInvocation", "invocationNum": 1}
            )
        ),
        post_fn=_hook_post,
        now_epoch=1010.0,
    )
    assert len(hook_posts) == 2
    # Long multi-tool invNum=2 (>=60s) emits heartbeat for root + t1
    run_agy_hook(
        environ=env,
        stdin=io.StringIO(
            json.dumps(
                {"conversationId": cid, "hookEventName": "PreInvocation", "invocationNum": 2}
            )
        ),
        post_fn=_hook_post,
        now_epoch=1070.0,
    )
    assert len(hook_posts) == 4
    # New turn invNum=0 without Stop closes orphaned t1 cleanly before starting t2
    run_agy_hook(
        environ=env,
        stdin=io.StringIO(
            json.dumps(
                {"conversationId": cid, "hookEventName": "PreInvocation", "invocationNum": 0}
            )
        ),
        post_fn=_hook_post,
        now_epoch=1100.0,
    )
    t1_closed = [p for p in hook_posts if p["call_id"].endswith("-t1") and p["status"] == "done"]
    t2_opened = [p for p in hook_posts if p["call_id"].endswith("-t2") and p["status"] == "running"]
    assert len(t1_closed) == 1
    assert len(t2_opened) == 1


@pytest.mark.asyncio
async def test_extended_router_and_gateway_clients() -> None:
    seen_paths: list[str] = []

    def _router_handler(req: httpx.Request) -> httpx.Response:
        seen_paths.append(req.url.path)
        return httpx.Response(200, json={"ok": True, "requests": [], "weeks": []})

    async with RouterClient(
        base_url="http://127.0.0.1:21080/v1",
        transport=httpx.MockTransport(_router_handler),
    ) as rc:
        await rc.health()
        await rc.status()
        await rc.usage(range_filter="24h")
        await rc.usage_weekly(weeks=4)
        await rc.usage_requests(call_id="CL-1", limit=10)
        await rc.usage_audit(range_filter="7d")

    assert "/health" in seen_paths
    assert "/v1/usage" in seen_paths
    assert "/v1/usage/weekly" in seen_paths
    assert "/v1/usage/requests" in seen_paths
    assert "/v1/usage/audit" in seen_paths

    gw_paths: list[str] = []

    def _gw_handler(req: httpx.Request) -> httpx.Response:
        gw_paths.append(f"{req.method} {req.url.path}")
        return httpx.Response(200, json={"ok": True})

    async with GatewayClient(
        base_url="http://127.0.0.1:22085",
        bearer_token="tok",
        transport=httpx.MockTransport(_gw_handler),
    ) as gc:
        await gc.push_live_trace("CL-123", {"status": "running"})
        await gc.biofeedback_summary()
        await gc.biofeedback_log({"mind": 2})

    assert "POST /v1/telemetry/turns/CL-123/live" in gw_paths
    assert "GET /v1/biofeedback/summary" in gw_paths
    assert "POST /v1/biofeedback/log" in gw_paths


def test_biofeedback_schema_ssot_and_igpu_audio_benchmark_mock(tmp_path: Path) -> None:
    reader = BioFeedbackSnapshotReader(BioFeedbackConfig(state_dir=tmp_path))
    schema = reader.schema()
    assert len(schema["body_part_labels"]) == 43
    assert len(schema["body_parts_catalog"]) == 43
    assert schema["body_part_labels"] == WELLTRACK_BODY_PARTS

    snap = reader.ui_snapshot().model_dump(mode="json")
    assert len(snap["body_part_labels"]) == 43
    assert len(snap["body_parts_catalog"]) == 43

    # Verify benchmarks/bench_audio_igpu.py mock run produces JSON + Markdown
    bench_path = REPO_ROOT / "benchmarks" / "bench_audio_igpu.py"
    spec = importlib.util.spec_from_file_location("bench_audio_igpu", bench_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["bench_audio_igpu"] = mod
    spec.loader.exec_module(mod)

    json_out = tmp_path / "audio_bench.json"
    md_out = tmp_path / "audio_bench.md"
    rc = mod.main(
        [
            "--mock",
            "--providers",
            "cpu,rocm,vulkan",
            "--runs",
            "2",
            "--warmup",
            "0",
            "--json-out",
            str(json_out),
            "--md-out",
            str(md_out),
            "--format",
            "markdown",
        ]
    )
    assert rc == 0
    report = json.loads(json_out.read_text(encoding="utf-8"))
    assert len(report["results"]) == 6  # 3 providers x (stt + tts)
    assert all(r["status"] == "ok" and r["rtf"] is not None for r in report["results"])
    md_text = md_out.read_text(encoding="utf-8")
    assert "sherpa-onnx" in md_text
    assert "kokoro-onnx" in md_text
