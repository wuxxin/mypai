"""Unit tests for Phase 9 M1 turn telemetry API, /v1/overview oneoffs/counts, and hourly TTL prune."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, cast

import pytest
from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.config import GatewayConfig
from mypai.gateway.events import UiEventBus
from mypai.gateway.lifecycle import LifecycleEngine
from mypai.ids import is_valid_entity_id, short_handle


class _FakeChannel:
    name = "signal"
    sse_connected = True


class _FakeApprovals:
    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return []

    async def list_approvals(self, *, status: str | None = None) -> list[dict[str, Any]]:
        return []


class _FakeInforms:
    async def list_informs(self, *, limit: int = 50, **_: Any) -> list[dict[str, Any]]:
        return [
            {"id": "IN-1", "read_at": None, "delivery_status": "delivered"},
            {"id": "IN-2", "read_at": "2026-12-17T20:00:00Z", "delivery_status": "delivered"},
        ][:limit]

    async def is_work_complete_enabled(self) -> bool:
        return True


class _FakePool:
    def __init__(self, chat_turns: int = 17) -> None:
        self.chat_turns = chat_turns
        self.queries: list[str] = []

    async def fetchval(self, sql: str, *_: Any) -> int:
        self.queries.append(sql)
        return self.chat_turns


class _StubTelemetryDb:
    def __init__(self, *, chat_turns: int = 17) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.pruned_calls = 0
        self._pool = _FakePool(chat_turns=chat_turns)

    @property
    def pool(self) -> _FakePool:
        return self._pool

    async def ping(self) -> bool:
        return True

    async def fetch_recent_gateway_events(self, *, limit: int = 30) -> list[dict[str, Any]]:
        return []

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
        now = datetime(2026, 12, 17, 21, 30, tzinfo=timezone.utc)
        existing = self.rows.get(call_id)
        if existing is None:
            row: dict[str, Any] = {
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
            self.rows[call_id] = row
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
            "started_at": min(existing["started_at"], started_at or existing["started_at"]),
            "finished_at": existing["finished_at"] or finished_at or now,
        }
        self.rows[call_id] = merged
        return dict(merged)

    async def list_turn_telemetry(
        self,
        *,
        limit: int = 50,
        source: str | None = None,
        parent_call_id: str | None = None,
        since: datetime | None = None,
    ) -> list[dict[str, Any]]:
        items = list(self.rows.values())
        if source:
            items = [r for r in items if r["source"] == source]
        if parent_call_id:
            items = [r for r in items if r.get("parent_call_id") == parent_call_id]
        if since is not None:
            items = [r for r in items if r["started_at"] >= since]
        items.sort(key=lambda r: r["started_at"], reverse=True)
        return [dict(r) for r in items[:limit]]

    async def prune_expired_gateway_events(self) -> int:
        return 0

    async def prune_expired_ui_sessions(self) -> int:
        return 0

    async def prune_expired_turn_telemetry(self) -> int:
        self.pruned_calls += 1
        return 3


def _make_app(db: Any, *, bus: UiEventBus | None = None) -> Any:
    cfg = GatewayConfig(token_admin="telemetry-secret")
    return create_http_app(
        config=cfg,
        db=db,
        channel=cast(Any, _FakeChannel()),
        approvals=cast(Any, _FakeApprovals()),
        informs=cast(Any, _FakeInforms()),
        event_bus=bus,
        probe_external_overview=False,
    )


def test_telemetry_routes_auth_upsert_filter_and_sse() -> None:
    db = _StubTelemetryDb()
    bus = UiEventBus()
    published: list[tuple[str, dict[str, Any]]] = []
    bus.add_listener(lambda ev: published.append((ev.topic, ev.data)))

    client = TestClient(_make_app(db, bus=bus))
    hdrs = {"Authorization": "Bearer telemetry-secret"}

    # Bearer auth required
    assert client.post("/v1/telemetry/turns", json={"source": "llm-call"}).status_code == 401
    assert client.get("/v1/telemetry/turns").status_code == 401
    assert (
        client.get("/v1/telemetry/turns", headers={"Authorization": "Bearer wrong"}).status_code
        == 403
    )

    # Start call without explicit call_id -> mints CL- UUIDv7 and publishes telemetry SSE
    r_start = client.post(
        "/v1/telemetry/turns",
        headers=hdrs,
        json={
            "source": "workflow:daily-digest",
            "caller_type": "workflow",
            "client_id": "dagu",
            "lane": "local",
            "runner": "llm-call",
            "model": "qwen3.8-flash-next",
            "status": "running",
            "started_at": "2026-12-17T21:00:00Z",
        },
    )
    assert r_start.status_code == 200
    body_start = r_start.json()
    assert body_start["ok"] is True
    turn = body_start["turn"]
    call_id = turn["call_id"]
    assert is_valid_entity_id(call_id, prefix="CL")
    assert turn["short_id"] == short_handle(call_id)
    assert turn["status"] == "running"
    assert published[-1] == (
        "telemetry",
        {"call_id": call_id, "status": "running", "source": "workflow:daily-digest"},
    )

    # Finish update on same call_id merges tokens & duration
    r_finish = client.post(
        "/v1/telemetry/turns",
        headers=hdrs,
        json={
            "call_id": call_id,
            "source": "workflow:daily-digest",
            "status": "done",
            "input_tokens": 1200,
            "cached_input_tokens": 400,
            "output_tokens": 180,
            "duration_ms": 950,
            "finished_at": "2026-12-17T21:00:01Z",
            "metadata": {"step": "summarize"},
        },
    )
    assert r_finish.status_code == 200
    done_turn = r_finish.json()["turn"]
    assert done_turn["status"] == "done"
    assert done_turn["input_tokens"] == 1200
    assert done_turn["cached_input_tokens"] == 400
    assert done_turn["output_tokens"] == 180
    assert done_turn["duration_ms"] == 950
    assert done_turn["metadata"] == {"step": "summarize"}

    # Child span linked via parent_call_id
    r_child = client.post(
        "/v1/telemetry/turns",
        headers=hdrs,
        json={
            "parent_call_id": call_id,
            "source": "workflow:daily-digest",
            "client_id": "dagu",
            "lane": "local",
            "runner": "local-media",
            "status": "done",
            "duration_ms": 210,
            "started_at": "2026-12-17T21:05:00Z",
        },
    )
    assert r_child.status_code == 200
    child_id = r_child.json()["turn"]["call_id"]

    # Query filters
    r_all = client.get("/v1/telemetry/turns", headers=hdrs)
    assert r_all.status_code == 200
    assert r_all.json()["count"] == 2

    r_children = client.get(
        f"/v1/telemetry/turns?parent_call_id={call_id}",
        headers=hdrs,
    )
    assert r_children.status_code == 200
    assert r_children.json()["count"] == 1
    assert r_children.json()["turns"][0]["call_id"] == child_id

    r_since = client.get(
        "/v1/telemetry/turns?since=2026-12-17T21:04:00Z",
        headers=hdrs,
    )
    assert r_since.status_code == 200
    assert r_since.json()["count"] == 1
    assert r_since.json()["turns"][0]["call_id"] == child_id

    # Validation errors -> 422
    assert (
        client.post("/v1/telemetry/turns", headers=hdrs, json={"source": "  "}).status_code == 422
    )
    assert (
        client.post(
            "/v1/telemetry/turns",
            headers=hdrs,
            json={"source": "x", "lane": "invalid"},
        ).status_code
        == 422
    )
    # Strict CallerType validation: allow interactive-gui, reject invalid values with 422
    r_gui = client.post(
        "/v1/telemetry/turns",
        headers=hdrs,
        json={"source": "antigravity", "caller_type": "interactive-gui", "status": "done"},
    )
    assert r_gui.status_code == 200
    assert r_gui.json()["turn"]["caller_type"] == "interactive-gui"
    assert (
        client.post(
            "/v1/telemetry/turns",
            headers=hdrs,
            json={"source": "antigravity", "caller_type": "invalid-caller"},
        ).status_code
        == 422
    )
    assert client.get("/v1/telemetry/turns?limit=abc", headers=hdrs).status_code == 422
    assert client.get("/v1/telemetry/turns?since=not-a-date", headers=hdrs).status_code == 422


def test_overview_includes_oneoffs_counts_and_chat_turn_count() -> None:
    db = _StubTelemetryDb(chat_turns=42)
    client = TestClient(_make_app(db))
    hdrs = {"Authorization": "Bearer telemetry-secret"}

    client.post(
        "/v1/telemetry/turns",
        headers=hdrs,
        json={
            "source": "omp-call",
            "client_id": "lifeos",
            "lane": "local",
            "runner": "omp-call",
            "model": "qwen3.8-flash-next",
            "status": "done",
            "input_tokens": 500,
            "output_tokens": 90,
            "duration_ms": 400,
        },
    )

    ov_resp = client.get("/v1/overview", headers=hdrs)
    assert ov_resp.status_code == 200
    ov = ov_resp.json()

    assert len(ov["oneoffs"]) == 1
    item = ov["oneoffs"][0]
    for key in (
        "short_id",
        "call_id",
        "parent_call_id",
        "source",
        "caller_type",
        "client_id",
        "lane",
        "runner",
        "model",
        "session_id",
        "status",
        "input_tokens",
        "cached_input_tokens",
        "output_tokens",
        "duration_ms",
        "error_summary",
        "metadata",
        "started_at",
        "finished_at",
    ):
        assert key in item

    assert ov["counts"]["oneoffs"] == 1
    assert ov["counts"]["unread_informs"] == 1
    assert ov["counts"]["chat_turns"] == 42
    assert ov["chat"]["turn_count"] == 42
    assert "principal_chat_turns" in db.pool.queries[0]


@pytest.mark.asyncio
async def test_lifecycle_engine_prunes_turn_telemetry_hourly() -> None:
    db = _StubTelemetryDb()
    cfg = GatewayConfig(lifecycle_reaper_interval_seconds=600.0)
    engine = LifecycleEngine(cfg, cast(Any, db))

    # Non-housekeeping ticks never trigger hourly retention pruning
    for _ in range(3):
        await engine.tick()
    assert db.pruned_calls == 0

    # Min-heap deadline scheduler triggers housekeeping when prune_housekeeping=True
    await engine.tick(prune_housekeeping=True)
    assert db.pruned_calls == 1

    await engine.tick(prune_housekeeping=True)
    assert db.pruned_calls == 2


def test_ui_telemetry_weekly_route_registered_and_rejects_bearer() -> None:
    db = _StubTelemetryDb()
    client = TestClient(_make_app(db))
    # /ui/telemetry/weekly is cookie-only (never accepts Bearer tokens)
    r = client.get(
        "/ui/telemetry/weekly?weeks=12",
        headers={"Authorization": "Bearer telemetry-secret"},
    )
    assert r.status_code in (401, 503)


def test_compute_finished_agents_dedupes_named_session_resets_and_sanitize_call_id_ignores_placeholders() -> (
    None
):
    from mypai.gateway.telemetry import compute_finished_agents
    from mypai.gateway.telemetry import sanitize_call_id as gw_sanitize
    from mypai.http_clients import sanitize_call_id as http_sanitize

    # Literal unset env-var placeholders from omp models.yml must never be treated as call IDs
    for placeholder in ("MYPAI_CALL_ID", "MYPAI_PARENT_CALL_ID", "MYPAI_ROUTER_CLIENT_ID"):
        assert http_sanitize(placeholder) is None
        assert gw_sanitize(placeholder) is None
    assert http_sanitize("CL-01a2cf22-b896-74bc-a666-e7e6519069b1") is not None

    # Multiple /new UUID resets of session:principal-chat collapse to 1 Recent Finished row
    turns = [
        {
            "call_id": "CL-plan-1",
            "source": "workflow:plan-local",
            "session_id": "dagu:plan-local:wb-1",
            "title": "WK-7d4c · plan-local",
            "harness_call": "llm-call --local --role chat",
            "model": "qwen3.8-flash-next",
            "status": "done",
            "finished_at": "2027-01-01T02:44:10Z",
            "input_tokens": 1000,
            "output_tokens": 200,
        },
        {
            "call_id": "CL-chat-3",
            "source": "session:principal-chat",
            "session_id": "uuid-3",
            "caller_type": "session",
            "title": "principal-chat",
            "status": "done",
            "finished_at": "2027-01-01T02:35:00Z",
            "input_tokens": 5000,
            "output_tokens": 300,
        },
        {
            "call_id": "CL-chat-2",
            "source": "session:principal-chat",
            "session_id": "uuid-2",
            "caller_type": "session",
            "title": "principal-chat",
            "status": "done",
            "finished_at": "2027-01-01T02:25:00Z",
            "input_tokens": 4000,
            "output_tokens": 200,
        },
        {
            "call_id": "CL-chat-1",
            "source": "session:principal-chat",
            "session_id": "uuid-1",
            "caller_type": "session",
            "title": "principal-chat",
            "status": "done",
            "finished_at": "2027-01-01T02:16:00Z",
            "input_tokens": 3000,
            "output_tokens": 100,
        },
    ]
    finished = compute_finished_agents(turns, limit=5)
    assert len(finished) == 2
    assert finished[0]["call_id"] == "CL-plan-1"
    assert finished[0]["session_id"] == "dagu:plan-local:wb-1"
    assert finished[0]["title"] == "WK-7d4c · plan-local"
    assert finished[1]["call_id"] == "CL-chat-3"


def test_turn_telemetry_synthesizes_dagu_session_id_and_title_from_env() -> None:
    from mypai.cli.telemetry import TurnTelemetry

    tel = TurnTelemetry(
        runner="llm-call",
        lane="local",
        environ={
            "DAG_NAME": "lifeos-memory-consolidation",
            "DAG_RUN_ID": "sched-abc-123",
            "MYPAI_SESSION_TITLE": "Memory Consolidation",
            "MYPAI_TELEMETRY_DISABLED": "1",
        },
    )
    assert tel.session_id == "dagu:lifeos-memory-consolidation:sched-abc-123"
    assert tel.title == "Memory Consolidation"


@pytest.mark.asyncio
async def test_build_overview_surfaces_running_workflow_turns_and_enriches_dagu_rows() -> None:
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock, MagicMock

    from mypai.gateway.config import GatewayConfig
    from mypai.gateway.overview import build_overview

    db = MagicMock()
    db.ping = AsyncMock(return_value=True)
    db.list_turn_telemetry = AsyncMock(
        return_value=[
            {
                "call_id": "CL-wf-active-1",
                "source": "workflow:build-local",
                "caller_type": "workflow",
                "lane": "local",
                "runner": "omp-call",
                "model": "llama.cpp/chat",
                "resolved_model": "qwen3.8-flash-next",
                "session_id": "dagu:build-local:wb-11112222-3333",
                "title": "WK-7d4c · build-local",
                "status": "running",
                "started_at": "2027-01-01T02:50:00Z",
            },
            {
                "call_id": "CL-wf-fallback-2",
                "source": "workflow:verify-local",
                "caller_type": "workflow",
                "lane": "local",
                "runner": "llm-call",
                "model": "qwen3.8-flash-next",
                "resolved_model": "qwen3.8-flash-next",
                "session_id": "dagu:verify-local:wb-99998888-7777",
                "title": "WK-7d4c · verify-local",
                "status": "running",
                "started_at": "2027-01-01T02:55:00Z",
            },
            {
                "call_id": "CL-board-verify-3",
                "source": "board:verify-applicable",
                "caller_type": "workflow",
                "lane": "local",
                "runner": "omp-call",
                "model": "llama.cpp/chat",
                "resolved_model": "llama.cpp/chat",
                "session_id": None,
                "title": "WK-7d4c · verify-applicable",
                "status": "running",
                "started_at": "2027-01-01T02:56:00Z",
            },
        ]
    )
    db.list_board_cards = AsyncMock(return_value=[])
    db.list_decision_audit = AsyncMock(return_value=[])

    approvals = MagicMock()
    approvals.list_pending = AsyncMock(return_value=[])
    approvals.list_approvals = AsyncMock(return_value=[])

    workflows = MagicMock()
    workflows.active_runs = AsyncMock(
        return_value=[
            {
                "name": "build-local",
                "dagRunId": "wb-11112222-3333",
                "status": "running",
                "startedAt": "2027-01-01T02:49:55Z",
                "labels": ["card_id=wk-01a2ba60-bcad-712b-af4a-0c6322e57d4c"],
            }
        ]
    )

    channel = MagicMock()
    channel.sse_connected = True

    snap = await build_overview(
        config=GatewayConfig(),
        db=db,
        channel=channel,
        approvals=approvals,
        workflows=workflows,
        started_at=datetime.now(timezone.utc),
        probe_external=True,
        include_host=False,
    )
    wf_agents = [a for a in snap["agents"] if a.get("type") == "workflow"]
    assert len(wf_agents) == 3
    by_sid = {a["session_id"]: a for a in wf_agents}
    # Enriched active Dagu run (not duplicated!)
    b = by_sid["dagu:build-local:wb-11112222-3333"]
    assert b["id"] == "dagu:build-local/wb-11112"
    assert b["title"] == "WK-7d4c · build-local"
    assert b["llm"] == "qwen3.8-flash-next"
    # Running workflow turn surfaced even when Dagu active_runs() omitted it
    v = by_sid["dagu:verify-local:wb-99998888-7777"]
    assert v["id"] == "dagu:verify-local/wb-99998"
    assert v["title"] == "WK-7d4c · verify-local"
    assert v["status"] == "running"
    assert v["owner"] == "dagu"
    # Running board:verify-applicable policy-judge turn surfaced in Active & Named Sessions
    bv = by_sid["CL-board-verify-3"]
    assert bv["title"] == "WK-7d4c · verify-applicable"
    assert bv["status"] == "running"
    assert bv["owner"] == "workflow"

    # omp-call --workflow handles -p <prompt> cleanly (used by policy-judge)
    from mypai.cli.omp_call import _resolve_workflow_prompt, parse_args

    opts = parse_args(
        ["--local", "--lifeos", "--workflow", "--tools", "read,grep,glob", "-p", "verify card"]
    )
    prompt, flags = _resolve_workflow_prompt(opts)
    assert prompt == "verify card"
    assert "-p" not in flags
