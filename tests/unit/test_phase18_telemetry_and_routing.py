"""Unit tests for Phase 18 Track T1: unified telemetry, 4-mode routing, and cookie-only live views."""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.asks import AskService
from mypai.gateway.backends import ChatTurnInput
from mypai.gateway.channels.base import InboundAttachment, OutboundResult
from mypai.gateway.chat import PrincipalChatController
from mypai.gateway.config import (
    GatewayConfig,
    NamedSessionConfig,
    PresenceConfig,
    SilentHoursConfig,
)
from mypai.gateway.events import UiEvent, UiEventBus
from mypai.gateway.overview import build_overview
from mypai.gateway.presence import (
    ROUTING_SIGNATURE_KEYS,
    STATE_KEY_ROUTING_MODE,
    PrincipalPresenceState,
)
from mypai.gateway.routes import ui as ui_routes_mod
from mypai.gateway.routing import PrincipalRoutingEngine
from mypai.gateway.rpc_session_base import SessionLiveTraceBuffer, redact_trace_preview
from mypai.gateway.sessions import NamedSessionManager
from mypai.gateway.telemetry import compute_finished_agents, sanitize_call_id
from mypai.gateway.ui_auth import UiAuthManager
from mypai.ids import is_valid_entity_id


class _FakeChannel:
    name = "signal"
    sse_connected = True

    def __init__(self) -> None:
        self.sent_messages: list[str] = []
        self.sent_polls: list[tuple[str, list[str]]] = []

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send_message(self, text: str, **_kwargs: Any) -> OutboundResult:
        self.sent_messages.append(text)
        return OutboundResult(channel=self.name, sent_ts=100 + len(self.sent_messages))

    async def send_reaction(self, _emoji: str, _target_ts: int) -> None:
        return None

    async def remove_reaction(self, _emoji: str, _target_ts: int) -> None:
        return None

    async def send_typing(self, *, active: bool = True) -> None:
        del active

    async def send_read_receipt(self, _target_ts: int) -> None:
        return None

    async def send_poll(
        self,
        question: str,
        options: list[str],
        *,
        allow_multiple: bool = False,
    ) -> OutboundResult:
        del allow_multiple
        self.sent_polls.append((question, list(options)))
        return OutboundResult(channel=self.name, sent_ts=200 + len(self.sent_polls))

    async def terminate_poll(self, _poll_ts: int) -> None:
        return None

    async def remote_delete(self, _target_ts: int) -> bool:
        return True

    async def download_attachment(self, attachment: InboundAttachment) -> bytes:
        del attachment
        return b""


class _FakeApprovals:
    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return []

    async def list_approvals(self, *, status: str | None = None) -> list[dict[str, Any]]:
        del status
        return []


class _InMemoryGatewayDb:
    """In-memory stub supporting principal_turn_telemetry, gateway_state, and UI sessions."""

    def __init__(self) -> None:
        self.turns: dict[str, dict[str, Any]] = {}
        self.state: dict[str, Any] = {}
        self.ui_sessions: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []

    async def ping(self) -> bool:
        return True

    async def get_state(self, key: str, default: Any = None) -> Any:
        return self.state.get(key, default)

    async def set_state(self, key: str, value: Any) -> None:
        self.state[key] = value

    async def insert_gateway_event(self, **kwargs: Any) -> int:
        self.events.append(dict(kwargs))
        return len(self.events)

    async def fetch_recent_gateway_events(self, *, limit: int = 30) -> list[dict[str, Any]]:
        return list(self.events[-limit:])

    async def latest_gateway_event_id(self) -> int:
        return len(self.events)

    async def prune_expired_gateway_events(self) -> int:
        return 0

    async def insert_chat_turn(
        self,
        *,
        session_id: str,
        source_channel: str,
        role: str,
        content: str,
        attachments: list[dict[str, Any]] | None = None,
    ) -> int:
        del session_id, source_channel, role, content, attachments
        return 1

    async def fetch_recent_chat_turns(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return []

    async def hybrid_rrf_recall(self, **_kwargs: Any) -> dict[str, list[Any]]:
        return {"summaries": [], "turns": []}

    async def fetch_recent_chat_summaries(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return []

    async def fetch_unseen_gateway_events(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return []

    async def fetch_recent_gateway_events_since(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return []

    async def update_chat_turn_embedding(self, **_kwargs: Any) -> None:
        return None

    async def upsert_turn_telemetry(
        self,
        *,
        call_id: str,
        source: str,
        status: str = "running",
        parent_call_id: str | None = None,
        root_session_class: str | None = None,
        caller_type: str | None = None,
        client_id: str | None = None,
        lane: str | None = None,
        runner: str | None = None,
        model: str | None = None,
        resolved_model: str | None = None,
        session_id: str | None = None,
        title: str | None = None,
        harness_call: str | None = None,
        session_size_bytes: int | None = None,
        input_tokens: int | None = None,
        cached_input_tokens: int | None = None,
        output_tokens: int | None = None,
        cost_usd: float | None = None,
        duration_ms: int | None = None,
        error_summary: str | None = None,
        metadata: dict[str, Any] | None = None,
        started_at: Any | None = None,
        finished_at: Any | None = None,
        ttl_days: int = 7,
    ) -> dict[str, Any]:
        del ttl_days
        now = datetime.now(timezone.utc)
        existing = self.turns.get(call_id)
        if existing is None:
            row = {
                "call_id": call_id,
                "parent_call_id": parent_call_id,
                "root_session_class": root_session_class,
                "source": source,
                "caller_type": caller_type,
                "client_id": client_id,
                "lane": lane,
                "runner": runner,
                "model": model,
                "resolved_model": resolved_model,
                "session_id": session_id,
                "title": title,
                "harness_call": harness_call,
                "session_size_bytes": session_size_bytes,
                "status": status,
                "input_tokens": input_tokens,
                "cached_input_tokens": cached_input_tokens,
                "output_tokens": output_tokens,
                "cost_usd": cost_usd,
                "duration_ms": duration_ms,
                "error_summary": error_summary,
                "metadata": dict(metadata or {}),
                "started_at": started_at or now,
                "finished_at": (
                    finished_at
                    if finished_at is not None
                    else (now if status in ("done", "error", "cancelled") else None)
                ),
            }
            self.turns[call_id] = row
            return dict(row)

        next_status = existing["status"]
        if not (existing["status"] in ("done", "error", "cancelled") and status == "running"):
            next_status = status
        merged = {
            "call_id": call_id,
            "parent_call_id": parent_call_id or existing["parent_call_id"],
            "source": source or existing["source"],
            "caller_type": caller_type or existing["caller_type"],
            "client_id": client_id or existing["client_id"],
            "lane": lane or existing["lane"],
            "runner": runner or existing["runner"],
            "model": model or existing["model"],
            "resolved_model": resolved_model or existing["resolved_model"],
            "session_id": session_id or existing["session_id"],
            "title": title or existing["title"],
            "harness_call": harness_call or existing["harness_call"],
            "session_size_bytes": (
                session_size_bytes
                if session_size_bytes is not None
                else existing["session_size_bytes"]
            ),
            "status": next_status,
            "input_tokens": input_tokens if input_tokens is not None else existing["input_tokens"],
            "cached_input_tokens": (
                cached_input_tokens
                if cached_input_tokens is not None
                else existing["cached_input_tokens"]
            ),
            "output_tokens": (
                output_tokens if output_tokens is not None else existing["output_tokens"]
            ),
            "cost_usd": cost_usd if cost_usd is not None else existing["cost_usd"],
            "duration_ms": duration_ms if duration_ms is not None else existing["duration_ms"],
            "error_summary": error_summary or existing["error_summary"],
            "metadata": {**existing["metadata"], **(metadata or {})},
            "started_at": existing["started_at"],
            "finished_at": existing["finished_at"] or finished_at or now,
        }
        self.turns[call_id] = merged
        return dict(merged)

    async def list_turn_telemetry(
        self,
        *,
        limit: int = 50,
        source: str | None = None,
        parent_call_id: str | None = None,
        since: datetime | None = None,
    ) -> list[dict[str, Any]]:
        rows = list(self.turns.values())
        if source:
            rows = [r for r in rows if r["source"] == source]
        if parent_call_id:
            rows = [r for r in rows if r.get("parent_call_id") == parent_call_id]
        if since is not None:
            rows = [r for r in rows if r["started_at"] >= since]
        rows.sort(key=lambda r: r["started_at"], reverse=True)
        return [dict(r) for r in rows[:limit]]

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
        return self.ui_sessions.get(session_hash)

    async def delete_ui_session(self, session_hash: str) -> None:
        self.ui_sessions.pop(session_hash, None)


def _write_mock_rpc_script(tmp_path: Path, session_file: Path) -> Path:
    script = tmp_path / "mock_rpc_telemetry.py"
    script.write_text(
        f"""#!/usr/bin/env python3
import json, sys, time

sfile = {str(session_file)!r}
print(json.dumps({{"type": "ready", "protocolVersion": 1, "sessionFile": sfile}}), flush=True)
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    cmd = json.loads(line)
    if cmd.get("type") == "prompt":
        print(json.dumps({{
            "type": "extension_ui_request",
            "id": "t1",
            "method": "setTitle",
            "title": "Morning LifeOS Sync",
        }}), flush=True)
        print(json.dumps({{"type": "agent_start"}}), flush=True)
        print(json.dumps({{
            "type": "message_update",
            "assistantMessageEvent": {{
                "type": "thinking_delta",
                "delta": "Checking secrets Authorization: Bearer top_secret_tok_999 and kpxc://lifeos/pass",
            }},
        }}), flush=True)
        print(json.dumps({{
            "type": "tool_execution_start",
            "toolCallId": "tc-1",
            "toolName": "read_pim",
            "args": {{"api_key": "sk-proj-secret1234567890", "scope": "agenda"}},
        }}), flush=True)
        print(json.dumps({{
            "type": "tool_execution_update",
            "toolCallId": "tc-1",
            "toolName": "read_pim",
            "partialResult": "Loaded with token=inline_secret_abc",
        }}), flush=True)
        time.sleep(0.02)
        print(json.dumps({{
            "type": "tool_execution_end",
            "toolCallId": "tc-1",
            "toolName": "read_pim",
            "isError": False,
            "result": {{"stdout": "Agenda ready (password=hunter2)"}},
        }}), flush=True)
        print(json.dumps({{
            "type": "message_end",
            "message": {{
                "role": "assistant",
                "model": "chat",
                "resolvedModel": "qwen3.8-flash-next",
                "content": [{{"type": "text", "text": "Synced 3 tasks."}}],
                "usage": {{
                    "input": 800,
                    "cacheRead": 200,
                    "cacheWrite": 0,
                    "output": 120,
                    "cost": {{"total": 0.00125}},
                }},
            }},
        }}), flush=True)
        print(json.dumps({{
            "type": "prompt_result",
            "id": cmd.get("id"),
            "status": "completed",
        }}), flush=True)
""",
        encoding="utf-8",
    )
    return script


@pytest.mark.asyncio
async def test_managed_rpc_sessions_persist_durable_telemetry_and_stream_redacted_live_trace(
    tmp_path: Path,
) -> None:
    db = _InMemoryGatewayDb()
    bus = UiEventBus()
    events: list[UiEvent] = []
    bus.add_listener(events.append)

    session_file = tmp_path / "lifeos-session.jsonl"
    session_file.write_text('{"role":"system"}\n' * 10, encoding="utf-8")
    mock_script = _write_mock_rpc_script(tmp_path, session_file)

    cfg = GatewayConfig(session_supervisor_interval_seconds=60.0)
    specs = [
        NamedSessionConfig(
            name="lifeos-ops",
            kind="agent",
            enabled=True,
            start="on_demand",
            cwd=tmp_path,
        ),
        NamedSessionConfig(
            name="principal-chat",
            kind="chat",
            enabled=True,
            start="on_demand",
            cwd=tmp_path,
        ),
    ]
    mgr = NamedSessionManager(
        cfg,
        cast(Any, db),
        cast(Any, _FakeChannel()),
        specs,
        cmd_overrides={
            "lifeos-ops": [sys.executable, "-u", str(mock_script)],
            "principal-chat": [sys.executable, "-u", str(mock_script)],
        },
        event_bus=bus,
    )
    try:
        # 1. Execute lifeos-ops turn -> persisted into principal_turn_telemetry with rich fields
        res = await mgr.send_session(
            "lifeos-ops", message="sync agenda", wait_reply=True, timeout_s=5.0
        )
        assert res["status"] == "completed"
        assert res["text"] == "Synced 3 tasks."

        lifeos_rows = [r for r in db.turns.values() if r["source"] == "session:lifeos-ops"]
        assert len(lifeos_rows) == 1
        row = lifeos_rows[0]
        assert is_valid_entity_id(row["call_id"], prefix="CL")
        assert row["caller_type"] == "session"
        assert row["session_id"] is not None
        assert row["title"] == "Morning LifeOS Sync"
        assert "lifeos-ops" in (row["harness_call"] or "")
        assert row["session_size_bytes"] == session_file.stat().st_size
        assert row["input_tokens"] == 1000
        assert row["cached_input_tokens"] == 200
        assert row["output_tokens"] == 120
        assert row["resolved_model"] == "qwen3.8-flash-next"
        assert row["cost_usd"] == pytest.approx(0.00125)
        assert row["status"] == "done"
        assert isinstance(row["duration_ms"], int) and row["duration_ms"] >= 0

        # 2. Verify strictly in-memory redacted live trace snapshot & SSE "session_live" events
        snap = mgr.get_live_trace("lifeos-ops")
        assert snap["session_name"] == "lifeos-ops"
        assert snap["read_only"] is True
        assert "top_secret_tok_999" not in snap["thinking_preview"]
        assert "lifeos/pass" not in snap["thinking_preview"]
        assert "Bearer [REDACTED]" in snap["thinking_preview"]
        assert "kpxc://[REDACTED]" in snap["thinking_preview"]
        assert len(snap["tools"]) == 1
        tool_entry = snap["tools"][0]
        assert tool_entry["name"] == "read_pim"
        assert tool_entry["status"] == "done"
        assert "sk-proj-secret1234567890" not in tool_entry["preview"]
        assert "hunter2" not in tool_entry["preview"]
        assert "password=[REDACTED]" in tool_entry["preview"]

        live_sse = [
            e.data
            for e in events
            if e.topic == "session_live" and e.data["session_name"] == "lifeos-ops"
        ]
        assert any(e["kind"] == "thinking" for e in live_sse)
        assert any(e["kind"] == "tool_start" and e["tool_name"] == "read_pim" for e in live_sse)
        assert any(e["kind"] == "tool_end" and e["tool_name"] == "read_pim" for e in live_sse)
        for ev in live_sse:
            text_val = str(ev.get("text") or "")
            for leaked in (
                "top_secret_tok_999",
                "sk-proj-secret1234567890",
                "inline_secret_abc",
                "hunter2",
            ):
                assert leaked not in text_val

        # 3. Execute principal-chat turn -> also persisted into principal_turn_telemetry
        chat_ctrl = cast(PrincipalChatController, mgr.primary_chat)
        reply = await chat_ctrl.handle_turn(ChatTurnInput(text="hello", source_channel="ui"))
        assert reply == "Synced 3 tasks."
        chat_rows = [r for r in db.turns.values() if r["source"] == "session:principal-chat"]
        assert len(chat_rows) == 1
        assert chat_rows[0]["caller_type"] == "session"
        assert chat_rows[0]["status"] == "done"
        assert chat_rows[0]["output_tokens"] == 120
    finally:
        await mgr.stop()


def test_live_trace_ring_buffer_is_bounded_and_redacts_before_storage() -> None:
    buf = SessionLiveTraceBuffer(max_events=10, max_tools=3, max_thinking_chars=120)
    buf.begin_turn("TN-1")
    for idx in range(25):
        buf.record_thinking(f"step {idx} Bearer secret_token_{idx:03d} ")
        buf.record_tool_start(
            tool_id=f"tc-{idx}",
            tool_name="bash",
            raw_args={"token": f"tok-{idx}", "cmd": "ls"},
        )
    snap = buf.snapshot("lifeos-ops")
    assert snap["read_only"] is True
    assert len(snap["events"]) <= 10
    assert len(snap["tools"]) <= 3
    assert len(snap["thinking_preview"]) <= 120
    assert "secret_token_" not in snap["thinking_preview"]
    for t in snap["tools"]:
        assert "tok-" not in t["preview"]


def test_telemetry_upsert_extended_fields_and_call_id_sanitization() -> None:
    db = _InMemoryGatewayDb()
    cfg = GatewayConfig(token_admin="tok-18")
    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _FakeChannel()),
        approvals=cast(Any, _FakeApprovals()),
        probe_external_overview=False,
    )
    client = TestClient(app)
    hdrs = {"Authorization": "Bearer tok-18"}

    assert sanitize_call_id("CL-01945a2b:sub.1") == "CL-01945a2b:sub.1"
    assert sanitize_call_id("bad/../../id") is None
    assert sanitize_call_id("a" * 129) is None

    resp = client.post(
        "/v1/telemetry/turns",
        headers=hdrs,
        json={
            "source": "omp-call",
            "caller_type": "session",
            "title": "Build unified telemetry",
            "harness_call": "omp-call --model chat",
            "session_size_bytes": 4096,
            "model": "chat",
            "resolved_model": "qwen3.8-flash-next",
            "cost_usd": 0.0025,
            "status": "done",
            "input_tokens": 500,
            "cached_input_tokens": 100,
            "output_tokens": 80,
            "duration_ms": 620,
        },
    )
    assert resp.status_code == 200
    turn = resp.json()["turn"]
    assert turn["title"] == "Build unified telemetry"
    assert turn["harness_call"] == "omp-call --model chat"
    assert turn["session_size_bytes"] == 4096
    assert turn["resolved_model"] == "qwen3.8-flash-next"
    assert turn["cost_usd"] == pytest.approx(0.0025)
    assert turn["caller_type"] == "session"

    # Reject invalid call_id characters
    bad = client.post(
        "/v1/telemetry/turns",
        headers=hdrs,
        json={"call_id": "../evil/path", "source": "omp-call", "status": "done"},
    )
    assert bad.status_code == 422


def test_compute_finished_agents_returns_last_5_distinct_excluding_running() -> None:
    base = datetime(2026, 12, 24, 18, 0, tzinfo=timezone.utc)
    turns: list[dict[str, Any]] = [
        # Currently running session -> must be excluded even though it also has a done turn
        {
            "call_id": "CL-run",
            "source": "session:lifeos-ops",
            "caller_type": "session",
            "session_id": "sess-running",
            "status": "running",
            "started_at": (base + timedelta(minutes=20)).isoformat(),
            "finished_at": None,
        },
        {
            "call_id": "CL-run-prev",
            "source": "session:lifeos-ops",
            "caller_type": "session",
            "session_id": "sess-running",
            "status": "done",
            "started_at": (base + timedelta(minutes=19)).isoformat(),
            "finished_at": (base + timedelta(minutes=19, seconds=30)).isoformat(),
            "input_tokens": 100,
            "output_tokens": 20,
        },
        # Duplicate session_id -> should collapse to newest turn only
        {
            "call_id": "CL-s1-old",
            "source": "session:principal-chat",
            "caller_type": "session",
            "session_id": "sess-1",
            "title": "Old Chat",
            "status": "done",
            "started_at": (base + timedelta(minutes=1)).isoformat(),
            "finished_at": (base + timedelta(minutes=2)).isoformat(),
            "input_tokens": 50,
            "output_tokens": 10,
        },
        {
            "call_id": "CL-s1-new",
            "source": "session:principal-chat",
            "caller_type": "session",
            "session_id": "sess-1",
            "title": "Latest Chat",
            "harness_call": "omp --rpc --name principal-chat",
            "session_size_bytes": 2048,
            "model": "chat",
            "resolved_model": "qwen3.8-flash-next",
            "status": "done",
            "duration_ms": 450,
            "started_at": (base + timedelta(minutes=15)).isoformat(),
            "finished_at": (base + timedelta(minutes=16)).isoformat(),
            "input_tokens": 400,
            "output_tokens": 80,
            "cost_usd": 0.001,
        },
    ]
    # Add 5 more finished distinct one-offs (total 6 distinct finished -> cap at 5)
    for idx in range(5):
        turns.append(
            {
                "call_id": f"CL-oneoff-{idx}",
                "source": "omp-call",
                "caller_type": "headless-harness",
                "title": f"Task {idx}",
                "harness_call": f"omp-call task-{idx}",
                "session_size_bytes": 1024 * (idx + 1),
                "model": "chat",
                "resolved_model": "qwen3.8-flash-next",
                "status": "error" if idx == 4 else "done",
                "duration_ms": 100 * (idx + 1),
                "started_at": (base + timedelta(minutes=idx + 3)).isoformat(),
                "finished_at": (base + timedelta(minutes=idx + 4)).isoformat(),
                "input_tokens": 200,
                "output_tokens": 50,
                "cost_usd": 0.0005,
            }
        )

    result = compute_finished_agents(turns, active_agents=[], limit=5)
    assert len(result) == 5
    # Newest is CL-s1-new, followed by CL-oneoff-4..1; sess-running excluded; CL-oneoff-0 truncated
    assert [r["call_id"] for r in result] == [
        "CL-s1-new",
        "CL-oneoff-4",
        "CL-oneoff-3",
        "CL-oneoff-2",
        "CL-oneoff-1",
    ]
    first = result[0]
    assert first == {
        "agent_id": "sess-1",
        "source": "session:principal-chat",
        "harness_call": "omp --rpc --name principal-chat",
        "title": "Latest Chat",
        "session_size_bytes": 2048,
        "model": "chat",
        "resolved_model": "qwen3.8-flash-next",
        "status": "done",
        "duration_ms": 450,
        "finished_at": (base + timedelta(minutes=16)).isoformat(),
        "total_tokens": 480,
        "cost_usd": 0.001,
        "call_id": "CL-s1-new",
    }
    assert result[1]["status"] == "error"


@pytest.mark.asyncio
async def test_overview_unified_turns_finished_agents_and_models_hierarchy_passthrough(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _InMemoryGatewayDb()
    await db.upsert_turn_telemetry(
        call_id="CL-sess-1",
        source="session:lifeos-ops",
        caller_type="session",
        session_id="sid-lifeos-1",
        title="Agenda Check",
        harness_call="lifeos --rpc --name lifeos-ops",
        session_size_bytes=5120,
        model="chat",
        resolved_model="qwen3.8-flash-next",
        status="done",
        input_tokens=300,
        output_tokens=60,
        duration_ms=420,
        cost_usd=0.0,
    )
    await db.upsert_turn_telemetry(
        call_id="CL-oneoff-1",
        source="llm-call",
        caller_type="workflow",
        title="Digest",
        status="done",
        input_tokens=200,
        output_tokens=40,
        duration_ms=210,
    )

    hierarchy = [
        {
            "model": "qwen3.8-flash-next",
            "calls": 10,
            "stream_calls": 4,
            "input_tokens": 4000,
            "cached_tokens": 1000,
            "output_tokens": 600,
            "avg_tok_per_sec": 42.5,
            "avg_duration_ms": 800,
            "error_calls": 0,
            "agents": [
                {
                    "agent": "mypai",
                    "calls": 10,
                    "stream_calls": 4,
                    "input_tokens": 4000,
                    "cached_tokens": 1000,
                    "output_tokens": 600,
                    "avg_tok_per_sec": 42.5,
                    "avg_duration_ms": 800,
                    "error_calls": 0,
                }
            ],
        }
    ]

    async def fake_probe_http(_client: Any, url: str, **_kwargs: Any) -> dict[str, Any]:
        if "/v1/usage" in url:
            return {
                "ok": True,
                "status_code": 200,
                "latency_ms": 3,
                "body": {
                    "services": {},
                    "totals": {"calls": 10, "total_tokens": 4600},
                    "models_hierarchy": hierarchy,
                },
            }
        return {"ok": True, "status_code": 200, "latency_ms": 1, "body": {}}

    import mypai.gateway.overview as ov_mod

    monkeypatch.setattr(ov_mod, "_probe_http", fake_probe_http)
    cfg = GatewayConfig()
    presence = PrincipalPresenceState(cfg.presence)
    presence.set_routing_mode("mobile")

    snap = await build_overview(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _FakeChannel()),
        approvals=cast(Any, _FakeApprovals()),
        presence=presence,
        started_at=datetime.now(timezone.utc),
        probe_external=True,
        include_host=True,
    )
    assert "rpc_turns" not in snap
    assert len(snap["turns"]) == 2
    assert len(snap["finished_agents"]) == 2
    assert snap["presence"]["routing_mode"] == "mobile"
    assert snap["host"]["inference_router"]["models_hierarchy"] == hierarchy
    assert snap["router_usage"]["models_hierarchy"] == hierarchy


@pytest.mark.asyncio
async def test_4mode_routing_presence_persistence_and_routing_semantics() -> None:
    db = _InMemoryGatewayDb()
    cfg = PresenceConfig(
        messenger_silent_hours=SilentHoursConfig(
            enabled=True, timezone="UTC", start="23:00", end="07:00"
        ),
        high_risk_bypass_silent_hours=True,
    )
    day = datetime(2026, 12, 24, 14, 0, tzinfo=timezone.utc)
    pres = PrincipalPresenceState(cfg, db=db, now=day)
    assert "routing_mode" in ROUTING_SIGNATURE_KEYS
    assert pres.routing_mode == "auto"

    # Desktop connected and active; sticky messenger active
    pres.update_desktop_state(
        active=True, idle_ms=0, locked=False, dnd=False, connected=True, now=day
    )
    pres.record_interaction("messenger", now=day)
    assert pres.preferred_channel(day) == "messenger"

    # 1. Force desktop: overrides sticky messenger
    snap_desk = pres.set_routing_mode("desktop", now=day)
    assert snap_desk["routing_mode"] == "desktop"
    assert snap_desk["preferred_channel"] == "desktop"
    assert pres.resolve_interactive_target_with_reason(urgency="normal", now=day) == (
        "desktop",
        "channel_requested",
    )
    # When desktop bridge is offline in forced desktop mode:
    # normal stays in attention_queue (no Signal leak), urgent falls back to messenger
    pres.update_desktop_state(
        active=False, idle_ms=0, locked=False, dnd=False, connected=False, now=day
    )
    assert pres.resolve_interactive_target_with_reason(urgency="normal", now=day) == (
        "attention_queue",
        "dnd_deferred",
    )
    assert pres.resolve_interactive_target_with_reason(
        high_risk=True, urgency="urgent", now=day
    ) == (
        "messenger",
        "alert_bypass",
    )

    # 2. Force mobile: routes normal alerts to messenger even while seated at active desktop
    pres.update_desktop_state(
        active=True, idle_ms=0, locked=False, dnd=False, connected=True, now=day
    )
    pres.record_interaction("desktop", now=day)
    snap_mob = pres.set_routing_mode("mobile", now=day)
    assert snap_mob["routing_mode"] == "mobile"
    assert snap_mob["preferred_channel"] == "messenger"
    assert pres.resolve_interactive_target_with_reason(urgency="normal", now=day) == (
        "messenger",
        "channel_requested",
    )

    # 3. DND with duration: sets manual_dnd=True, suppresses normal, preserves urgent, expires back to auto
    snap_dnd = pres.set_routing_mode("dnd", duration_seconds=60.0, now=day)
    assert snap_dnd["routing_mode"] == "dnd"
    assert snap_dnd["manual_dnd"] is True
    assert pres.resolve_interactive_target_with_reason(urgency="normal", now=day) == (
        "attention_queue",
        "dnd_deferred",
    )
    assert pres.resolve_interactive_target_with_reason(
        high_risk=True, urgency="urgent", now=day
    ) == (
        "cc_both",
        "alert_bypass",
    )

    # Allow persistence background task to write to stub DB and verify reload
    await asyncio.sleep(0.02)
    assert db.state[STATE_KEY_ROUTING_MODE]["mode"] == "dnd"

    # Reload into a fresh instance -> restores routing_mode & manual_dnd
    pres_reloaded = PrincipalPresenceState(cfg, db=db, now=day)
    # Use an un-expired future timestamp for reload
    db.state[STATE_KEY_ROUTING_MODE] = {"mode": "mobile", "until": None}
    await pres_reloaded.load_persisted_state()
    assert pres_reloaded.routing_mode == "mobile"
    assert pres_reloaded.manual_dnd is False

    # Timed DND expiry reverts routing_mode back to auto
    after_expiry = day + timedelta(seconds=120)
    cleared = pres.check_timers(now=after_expiry)
    assert "manual_dnd_expired" in cleared
    assert pres.routing_mode == "auto"
    assert pres.manual_dnd is False
    await asyncio.sleep(0.02)
    await pres.stop()


@pytest.mark.asyncio
async def test_routing_engine_desktop_mode_suppresses_normal_signal_fallback_but_keeps_urgent() -> (
    None
):
    gw_cfg = GatewayConfig()
    channel = _FakeChannel()
    presence = PrincipalPresenceState(gw_cfg.presence)
    presence.update_desktop_state(active=True, idle_ms=0, locked=False, dnd=False, connected=True)
    presence.set_routing_mode("desktop")

    class _OfflineBridge:
        async def send_notification(self, **_kwargs: Any) -> int | None:
            return None

        async def close_request(self, _req_id: str) -> None:
            return None

        async def close_notification(self, _nid: int) -> None:
            return None

    class _StubApprovalService:
        def __init__(self, ch: _FakeChannel) -> None:
            self._ch = ch
            self._items: dict[str, dict[str, Any]] = {}

        def set_on_resolved(self, _cb: Any) -> None:
            return None

        async def create_approval(self, **kwargs: Any) -> dict[str, Any]:
            aid = f"AP-{len(self._items) + 1}"
            item = {
                "id": aid,
                "status": "pending",
                "sent_ts": None,
                "source": kwargs.get("source", "test"),
                "title": kwargs.get("title", ""),
                "summary": kwargs.get("summary", ""),
                "risk": kwargs.get("risk", "normal"),
                "urgency": kwargs.get("urgency", "normal"),
                "routing_target": kwargs.get("routing_target", "attention_queue"),
                "routing_reason": kwargs.get("routing_reason", "channel_requested"),
            }
            self._items[aid] = item
            if kwargs.get("deliver"):
                await self.deliver_to_channel(item)
            return dict(item)

        async def get_approval(self, aid: str) -> dict[str, Any] | None:
            item = self._items.get(aid)
            return dict(item) if item is not None else None

        async def deliver_to_channel(self, approval: dict[str, Any]) -> None:
            res = await self._ch.send_message(str(approval.get("title") or "approval"))
            approval["sent_ts"] = res.sent_ts
            if approval["id"] in self._items:
                self._items[approval["id"]]["sent_ts"] = res.sent_ts

        async def set_desktop_notification_id(self, _aid: str, _nid: int) -> None:
            return None

    approvals = _StubApprovalService(channel)
    asks = AskService(gw_cfg, cast(Any, None), cast(Any, channel))
    engine = PrincipalRoutingEngine(
        gw_cfg,
        None,
        cast(Any, channel),
        cast(Any, approvals),
        asks,
        presence,
        desktop_bridge=cast(Any, _OfflineBridge()),
    )

    # Normal approval when desktop bridge send fails in forced desktop mode -> attention_queue (no Signal)
    normal_ap = await engine.route_approval(
        source="test",
        title="Normal check",
        summary="Please review",
        risk="normal",
        mode="async",
    )
    assert normal_ap["routing_target"] == "attention_queue"
    assert channel.sent_messages == []

    # Urgent high-risk approval when desktop bridge fails -> falls back to messenger!
    urgent_ap = await engine.route_approval(
        source="test",
        title="High risk deploy",
        summary="Upgrade host",
        risk="high",
        mode="async",
    )
    assert urgent_ap["routing_target"] == "messenger"
    assert len(channel.sent_messages) == 1

    # Desktop dismissed on normal approval in forced desktop mode -> attention_queue (no Signal)
    dismissed = await engine.handle_desktop_dismissed(
        request_id=str(normal_ap["id"]), kind="approval"
    )
    assert dismissed["fallback"] == "attention_queue"
    assert len(channel.sent_messages) == 1


@pytest.mark.asyncio
async def test_presence_routing_routes_cookie_csrf_and_dual_token_auth() -> None:
    db = _InMemoryGatewayDb()
    bus = UiEventBus()
    published: list[UiEvent] = []
    bus.add_listener(published.append)

    cfg = GatewayConfig(
        token_admin="gw-tok",
        token_desktop_bridge="bridge-cb-tok",
        ui_password="ui-secret-password",
    )
    presence = PrincipalPresenceState(cfg.presence, db=db)
    ui_auth = UiAuthManager(
        db=db,
        ui_password=cfg.ui_password,
        username=cfg.ui.username,
        cookie_name=cfg.ui.cookie_name,
    )
    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _FakeChannel()),
        approvals=cast(Any, _FakeApprovals()),
        presence=presence,
        event_bus=bus,
        ui_auth=ui_auth,
        probe_external_overview=False,
    )

    transport = httpx.ASGITransport(app=app)
    raw_cookie, ui_sess = await ui_auth.create_session(auth_method="password")

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:22085") as client:
        # /v1/presence/routing accepts both Bearer and callback.token
        assert (
            await client.post("/v1/presence/routing", json={"mode": "mobile"})
        ).status_code == 401
        r_cb = await client.post(
            "/v1/presence/routing",
            json={"mode": "mobile"},
            headers={"Authorization": "Bearer bridge-cb-tok"},
        )
        assert r_cb.status_code == 200
        assert r_cb.json()["routing_mode"] == "mobile"

        r_gw = await client.post(
            "/v1/presence/routing",
            json={"mode": "desktop"},
            headers={"Authorization": "Bearer gw-tok"},
        )
        assert r_gw.status_code == 200
        assert r_gw.json()["routing_mode"] == "desktop"

        # /v1/presence/dnd delegates to routing_mode = dnd | auto
        r_dnd = await client.post(
            "/v1/presence/dnd",
            json={"enabled": True, "duration_seconds": 300},
            headers={"Authorization": "Bearer bridge-cb-tok"},
        )
        assert r_dnd.status_code == 200
        assert r_dnd.json()["routing_mode"] == "dnd"
        assert r_dnd.json()["manual_dnd"] is True

        r_dnd_off = await client.post(
            "/v1/presence/dnd",
            json={"enabled": False},
            headers={"Authorization": "Bearer gw-tok"},
        )
        assert r_dnd_off.status_code == 200
        assert r_dnd_off.json()["routing_mode"] == "auto"
        assert r_dnd_off.json()["manual_dnd"] is False

        # /ui/presence/routing requires cookie + CSRF + same-origin
        assert (
            await client.post(
                "/ui/presence/routing",
                json={"mode": "mobile"},
                headers={"Authorization": "Bearer gw-tok"},
            )
        ).status_code == 401

        # Cookie without CSRF -> 403
        assert (
            await client.post(
                "/ui/presence/routing",
                json={"mode": "mobile"},
                cookies={cfg.ui.cookie_name: raw_cookie},
                headers={"Sec-Fetch-Site": "same-origin"},
            )
        ).status_code == 403

        # Valid cookie + CSRF + same-origin -> 200
        ui_hdrs = {
            "X-CSRF-Token": ui_sess.csrf_token,
            "Sec-Fetch-Site": "same-origin",
        }
        r_ui = await client.post(
            "/ui/presence/routing",
            json={"mode": "mobile"},
            cookies={cfg.ui.cookie_name: raw_cookie},
            headers=ui_hdrs,
        )
        assert r_ui.status_code == 200
        assert r_ui.json()["ok"] is True
        assert r_ui.json()["routing_mode"] == "mobile"
        assert r_ui.json()["presence"]["routing_mode"] == "mobile"

        # /ui/presence/dnd delegates cleanly to routing_mode = dnd | auto
        r_ui_dnd = await client.post(
            "/ui/presence/dnd",
            json={"enabled": True},
            cookies={cfg.ui.cookie_name: raw_cookie},
            headers=ui_hdrs,
        )
        assert r_ui_dnd.status_code == 200
        assert r_ui_dnd.json()["routing_mode"] == "dnd"

        r_ui_dnd_off = await client.post(
            "/ui/presence/dnd",
            json={"enabled": False},
            cookies={cfg.ui.cookie_name: raw_cookie},
            headers=ui_hdrs,
        )
        assert r_ui_dnd_off.status_code == 200
        assert r_ui_dnd_off.json()["routing_mode"] == "auto"

        # Invalid routing mode -> 422
        assert (
            await client.post(
                "/ui/presence/routing",
                json={"mode": "invalid-mode"},
                cookies={cfg.ui.cookie_name: raw_cookie},
                headers=ui_hdrs,
            )
        ).status_code == 422

    assert any(e.topic == "presence" for e in published)
    await presence.stop()


@pytest.mark.asyncio
async def test_cookie_only_telemetry_requests_proxy_and_fail_soft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _InMemoryGatewayDb()
    cfg = GatewayConfig(
        token_admin="gw-tok",
        token_desktop_bridge="bridge-cb-tok",
        ui_password="ui-secret-password",
    )
    ui_auth = UiAuthManager(
        db=db,
        ui_password=cfg.ui_password,
        username=cfg.ui.username,
        cookie_name=cfg.ui.cookie_name,
    )
    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _FakeChannel()),
        approvals=cast(Any, _FakeApprovals()),
        ui_auth=ui_auth,
        probe_external_overview=False,
    )

    transport = httpx.ASGITransport(app=app)
    raw_cookie, _ui_sess = await ui_auth.create_session(auth_method="password")

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:22085") as client:
        # Cookie-only: Bearer/unauth returns 401
        assert (
            await client.get(
                "/ui/telemetry/turns/CL-abc/requests",
                headers={"Authorization": "Bearer gw-tok"},
            )
        ).status_code == 401

        # Same-origin enforced: missing origin, cross-site, or foreign Origin -> 403
        assert (
            await client.get(
                "/ui/telemetry/turns/CL-abc/requests",
                cookies={cfg.ui.cookie_name: raw_cookie},
            )
        ).status_code == 403
        assert (
            await client.get(
                "/ui/telemetry/turns/CL-abc/requests",
                cookies={cfg.ui.cookie_name: raw_cookie},
                headers={"Sec-Fetch-Site": "cross-site"},
            )
        ).status_code == 403
        assert (
            await client.get(
                "/ui/telemetry/turns/CL-abc/requests",
                cookies={cfg.ui.cookie_name: raw_cookie},
                headers={"Origin": "https://evil.example"},
            )
        ).status_code == 403

        same_origin = {"Sec-Fetch-Site": "same-origin"}

        # Invalid call_id -> 422
        assert (
            await client.get(
                "/ui/telemetry/turns/bad$id!/requests",
                cookies={cfg.ui.cookie_name: raw_cookie},
                headers=same_origin,
            )
        ).status_code == 422

        # Proxy success
        async def _ok_proxy(_base: str, *, call_id: str, limit: int = 50) -> dict[str, Any]:
            return {
                "call_id": call_id,
                "requests": [
                    {
                        "id": 1,
                        "model": "chat",
                        "resolved_model": "qwen3.8-flash-next",
                        "limit_echo": limit,
                    }
                ],
            }

        monkeypatch.setattr(ui_routes_mod, "_fetch_router_turn_requests", _ok_proxy)
        r_ok = await client.get(
            "/ui/telemetry/turns/CL-abc-123/requests?limit=25",
            cookies={cfg.ui.cookie_name: raw_cookie},
            headers=same_origin,
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["call_id"] == "CL-abc-123"
        assert r_ok.json()["requests"][0]["limit_echo"] == 25

        # Fail-soft when router unreachable
        async def _down_proxy(_base: str, *, call_id: str, limit: int = 50) -> dict[str, Any]:
            del limit
            return {
                "call_id": call_id,
                "requests": [],
                "error": "local-router unreachable: refused",
            }

        monkeypatch.setattr(ui_routes_mod, "_fetch_router_turn_requests", _down_proxy)
        r_down = await client.get(
            "/ui/telemetry/turns/CL-abc-123/requests",
            cookies={cfg.ui.cookie_name: raw_cookie},
            headers=same_origin,
        )
        assert r_down.status_code == 200
        assert r_down.json()["call_id"] == "CL-abc-123"
        assert r_down.json()["requests"] == []
        assert "unreachable" in r_down.json()["error"]


@pytest.mark.asyncio
async def test_strictly_cookie_only_read_only_live_session_views_security_invariant() -> None:
    db = _InMemoryGatewayDb()
    cfg = GatewayConfig(
        token_admin="gw-tok",
        token_desktop_bridge="bridge-cb-tok",
        ui_password="ui-secret-password",
    )
    ui_auth = UiAuthManager(
        db=db,
        ui_password=cfg.ui_password,
        username=cfg.ui.username,
        cookie_name=cfg.ui.cookie_name,
    )

    class _FakeWorkflows:
        async def get_dag_run(self, dag_name: str, run_id: str) -> dict[str, Any] | None:
            if run_id == "missing":
                return None
            return {
                "name": dag_name,
                "dagRunId": run_id,
                "statusLabel": "running",
                "startedAt": "2026-12-24T18:00:00Z",
                "finishedAt": None,
                "nodes": [
                    {
                        "step": {"name": "build"},
                        "statusLabel": "running",
                        "startedAt": "2026-12-24T18:00:01Z",
                        "finishedAt": None,
                    }
                ],
            }

        async def get_step_log(
            self,
            _dag_name: str,
            _run_id: str,
            _step_name: str,
            *,
            tail: int = 80,
            stream: str = "stdout",
        ) -> dict[str, Any]:
            del tail
            if stream == "stdout":
                return {"content": "Running step with Authorization: Bearer leaked_dagu_secret\n"}
            return {"content": "warn: token=stderr_secret_42\n"}

    class _FakeSessions:
        def get_live_trace(self, name: str) -> dict[str, Any]:
            if name not in ("lifeos-ops", "principal-chat"):
                raise KeyError(name)
            return {
                "session_name": name,
                "status": "running",
                "active_turn_id": "TN-live-1",
                "started_at": "2026-12-24T18:01:00Z",
                "thinking_preview": redact_trace_preview("Thinking about Bearer super_secret_xyz"),
                "tools": [
                    {
                        "id": "tc-1",
                        "name": "read_calendar",
                        "status": "running",
                        "duration_ms": None,
                        "preview": "agenda",
                    }
                ],
                "events": [
                    {
                        "ts": "2026-12-24T18:01:01Z",
                        "kind": "thinking",
                        "text": "Thinking about Bearer [REDACTED]",
                        "tool_name": None,
                        "status": "running",
                        "duration_ms": None,
                    }
                ],
                "read_only": True,
            }

    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _FakeChannel()),
        approvals=cast(Any, _FakeApprovals()),
        workflows=cast(Any, _FakeWorkflows()),
        sessions=cast(Any, _FakeSessions()),
        ui_auth=ui_auth,
        probe_external_overview=False,
    )

    transport = httpx.ASGITransport(app=app)
    raw_cookie, _ui_sess = await ui_auth.create_session(auth_method="password")

    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:22085") as client:
        # 1. NEVER exposed under /v1/*
        assert (
            await client.get(
                "/v1/sessions/live/rpc/lifeos-ops",
                headers={"Authorization": "Bearer gw-tok"},
            )
        ).status_code == 404
        assert (
            await client.get(
                "/v1/sessions/live/dagu/board-build/run-1",
                headers={"Authorization": "Bearer gw-tok"},
            )
        ).status_code == 404

        # 2. Hard 401 on Bearer token or unauthenticated requests
        for path in (
            "/ui/sessions/live/rpc/lifeos-ops",
            "/ui/sessions/live/dagu/board-build/run-1",
        ):
            assert (await client.get(path)).status_code == 401
            assert (
                await client.get(path, headers={"Authorization": "Bearer gw-tok"})
            ).status_code == 401
            assert (
                await client.get(path, headers={"Authorization": "Bearer bridge-cb-tok"})
            ).status_code == 401

        # 3. Same-origin enforced: cross-site or missing origin headers -> 403
        for path in (
            "/ui/sessions/live/rpc/lifeos-ops",
            "/ui/sessions/live/dagu/board-build/run-1",
        ):
            assert (
                await client.get(path, cookies={cfg.ui.cookie_name: raw_cookie})
            ).status_code == 403
            assert (
                await client.get(
                    path,
                    cookies={cfg.ui.cookie_name: raw_cookie},
                    headers={"Sec-Fetch-Site": "cross-site"},
                )
            ).status_code == 403
            assert (
                await client.get(
                    path,
                    cookies={cfg.ui.cookie_name: raw_cookie},
                    headers={"Origin": "https://evil.example"},
                )
            ).status_code == 403

        # 4. Strictly read-only: POST/DELETE rejected with 405
        assert (
            await client.post(
                "/ui/sessions/live/rpc/lifeos-ops",
                cookies={cfg.ui.cookie_name: raw_cookie},
                headers={"Sec-Fetch-Site": "same-origin"},
            )
        ).status_code == 405

        # 5. Authenticated UI cookie + same-origin succeeds with read_only=True & redaction
        r_dagu = await client.get(
            "/ui/sessions/live/dagu/board-build/run-1?tail=50",
            cookies={cfg.ui.cookie_name: raw_cookie},
            headers={"Sec-Fetch-Site": "same-origin"},
        )
        assert r_dagu.status_code == 200
        dagu_body = r_dagu.json()
        assert dagu_body["dag_name"] == "board-build"
        assert dagu_body["run_id"] == "run-1"
        assert dagu_body["status"] == "running"
        assert dagu_body["read_only"] is True
        assert len(dagu_body["steps"]) == 1
        step_log = dagu_body["steps"][0]["log_tail"]
        assert "leaked_dagu_secret" not in step_log
        assert "stderr_secret_42" not in step_log
        assert "Bearer [REDACTED]" in step_log
        assert "token=[REDACTED]" in step_log

        r_dagu_404 = await client.get(
            "/ui/sessions/live/dagu/board-build/missing",
            cookies={cfg.ui.cookie_name: raw_cookie},
            headers={"Sec-Fetch-Site": "same-origin"},
        )
        assert r_dagu_404.status_code == 404

        r_rpc = await client.get(
            "/ui/sessions/live/rpc/lifeos-ops",
            cookies={cfg.ui.cookie_name: raw_cookie},
            headers={"Sec-Fetch-Site": "same-origin"},
        )
        assert r_rpc.status_code == 200
        rpc_body = r_rpc.json()
        assert rpc_body["session_name"] == "lifeos-ops"
        assert rpc_body["status"] == "running"
        assert rpc_body["active_turn_id"] == "TN-live-1"
        assert rpc_body["read_only"] is True
        assert "super_secret_xyz" not in rpc_body["thinking_preview"]
        assert rpc_body["tools"][0]["name"] == "read_calendar"
        assert rpc_body["events"][0]["kind"] == "thinking"

        r_rpc_404 = await client.get(
            "/ui/sessions/live/rpc/unknown-session",
            cookies={cfg.ui.cookie_name: raw_cookie},
            headers={"Sec-Fetch-Site": "same-origin"},
        )
        assert r_rpc_404.status_code == 404
