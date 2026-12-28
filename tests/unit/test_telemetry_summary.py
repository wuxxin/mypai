"""Hermetic unit tests for Phase 19 telemetry 30d retention & cookie-only GET /ui/telemetry/summary."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import pytest
from starlette.testclient import TestClient

from mypai import pricing
from mypai.gateway.api import create_http_app
from mypai.gateway.config import GatewayConfig, TelemetryConfig
from mypai.gateway.telemetry import (
    DEFAULT_TURN_TELEMETRY_RETENTION_DAYS,
    UNREPORTED_MODEL_LABEL,
    TurnTelemetryService,
    TurnTelemetryUpsertRequest,
    aggregate_telemetry_summary,
)
from mypai.gateway.ui_auth import UiAuthManager

REPO_ROOT = Path(__file__).resolve().parents[2]
CANONICAL_PRICING_YML = REPO_ROOT / "config" / "pricing.yml"


class _StubChannel:
    name = "signal"


class _StubApprovals:
    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return []


class _RecordingSqlPool:
    """Fake asyncpg pool recording parameterized SQL calls for telemetry summary."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, args))
        return list(self.rows)


class _StubTelemetrySummaryDb:
    def __init__(self, *, sql_rows: list[dict[str, Any]] | None = None) -> None:
        self.seen_ttl_days: list[int] = []
        self.ui_sessions: dict[str, dict[str, Any]] = {}
        self._pool = _RecordingSqlPool(sql_rows) if sql_rows is not None else None
        self.raw_rows: list[dict[str, Any]] = []

    @property
    def pool(self) -> Any:
        return self._pool

    async def upsert_turn_telemetry(self, **kwargs: Any) -> dict[str, Any]:
        self.seen_ttl_days.append(int(kwargs["ttl_days"]))
        row = {
            "call_id": kwargs["call_id"],
            "source": kwargs["source"],
            "status": kwargs["status"],
            "started_at": datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc),
            "finished_at": datetime(2026, 12, 24, 12, 1, tzinfo=timezone.utc),
            "metadata": kwargs.get("metadata") or {},
        }
        return row

    async def list_turn_telemetry(
        self,
        *,
        limit: int = 50,
        source: str | None = None,
        parent_call_id: str | None = None,
        since: datetime | None = None,
    ) -> list[dict[str, Any]]:
        del source, parent_call_id
        items = list(self.raw_rows)
        if since is not None:
            items = [r for r in items if r["started_at"] >= since]
        return items[:limit]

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


@pytest.mark.asyncio
async def test_turn_telemetry_uses_configured_30d_retention_by_default() -> None:
    assert DEFAULT_TURN_TELEMETRY_RETENTION_DAYS == 30
    req_default = TurnTelemetryUpsertRequest(source="agy:interactive", status="done")
    assert req_default.ttl_days is None

    db = _StubTelemetrySummaryDb()
    svc_default = TurnTelemetryService(cast(Any, db))
    await svc_default.upsert_turn(req_default)
    assert db.seen_ttl_days[-1] == 30

    svc_custom = TurnTelemetryService(cast(Any, db), retention_days=45)
    await svc_custom.upsert_turn(req_default)
    assert db.seen_ttl_days[-1] == 45

    # Explicit ttl_days on request overrides default retention
    req_explicit = TurnTelemetryUpsertRequest(source="agy:interactive", status="done", ttl_days=14)
    await svc_custom.upsert_turn(req_explicit)
    assert db.seen_ttl_days[-1] == 14


@pytest.mark.asyncio
async def test_telemetry_summary_parameterized_sql_and_hierarchical_sorting() -> None:
    sql_rows = [
        {
            "harness": "lifeos --rpc --name principal-chat",
            "model": "qwen3.8-flash-next",
            "agent": "session:principal-chat",
            "lane": "local",
            "turns": 4,
            "success_turns": 4,
            "input_tokens": 8000,
            "cached_input_tokens": 5000,
            "output_tokens": 1000,
            "cost_usd": 0.0,
            "duration_ms_sum": 4000,
            "duration_count": 4,
        },
        {
            "harness": "lifeos --rpc --name lifeos-ops",
            "model": "qwen3.8-flash-next",
            "agent": "session:lifeos-ops",
            "lane": "local",
            "turns": 2,
            "success_turns": 2,
            "input_tokens": 2000,
            "cached_input_tokens": 1000,
            "output_tokens": 500,
            "cost_usd": 0.0,
            "duration_ms_sum": 1000,
            "duration_count": 2,
        },
        {
            "harness": "agy:interactive",
            "model": "gemini-pro",
            "agent": "antigravity-bridge",
            "lane": "cloud",
            "turns": 3,
            "success_turns": 2,
            "input_tokens": 20000,
            "cached_input_tokens": 12000,
            "output_tokens": 4000,
            "cost_usd": 0.42,
            "duration_ms_sum": 9000,
            "duration_count": 3,
        },
    ]
    db = _StubTelemetrySummaryDb(sql_rows=sql_rows)
    now = datetime(2026, 12, 24, 15, 0, tzinfo=timezone.utc)
    cfg_pricing = pricing.load_pricing(CANONICAL_PRICING_YML)
    svc = TurnTelemetryService(cast(Any, db), retention_days=30, pricing_config=cfg_pricing)

    summary = await svc.summarize_turns(range_key="24h", now=now)
    assert summary.range == "24h"
    assert summary.retention_days == 30
    assert summary.turns == 9
    assert summary.success_turns == 8
    assert summary.input_tokens == 30000
    assert summary.cached_input_tokens == 18000
    assert summary.output_tokens == 5500
    assert summary.total_tokens == 35500
    # Local inference & agy Abo subscription plan both report $0.00 actual metered spend;
    # their estimated API equivalent is computed read-time from SSOT config/pricing.yml.
    assert summary.cost_usd == pytest.approx(0.0)
    assert summary.api_equiv_usd > 0.0
    assert summary.totals.cost_usd == pytest.approx(0.0)
    assert summary.totals.api_equiv_usd == pytest.approx(summary.api_equiv_usd)
    assert summary.pricing_meta.updated_at == "2026-12-24"
    assert summary.pricing_meta.stale is False
    assert summary.pricing_meta.stale_after_days == 90
    assert summary.pricing_meta.unmapped_models == []
    assert summary.avg_duration_ms == pytest.approx(14000.0 / 9.0, rel=1e-3)
    assert summary.local_turn_ratio == pytest.approx(6.0 / 9.0, rel=1e-3)

    # Parameterized SQL check: cutoff timestamp passed as $1 parameter
    assert db._pool is not None
    assert len(db._pool.calls) == 1
    sql_text, sql_args = db._pool.calls[0]
    assert "$1::timestamptz" in sql_text
    assert sql_args == (now - timedelta(hours=24),)

    # Sorted descending by total_tokens: agy (24000) > lifeos (11500)
    assert [b.key for b in summary.buckets] == ["agy", "lifeos"]
    assert summary.buckets[0].level == "harness"
    assert summary.buckets[0].lane == "cloud"
    assert summary.buckets[0].total_tokens == 24000
    assert summary.buckets[0].children[0].key == "gemini-pro"
    assert summary.buckets[0].children[0].level == "model"
    assert summary.buckets[0].children[0].children[0].key == "antigravity-bridge"
    assert summary.buckets[0].children[0].children[0].level == "agent"

    # Both lifeos RPC sessions merge under one 'lifeos' harness -> 'qwen3.8-flash-next' model
    lifeos_bucket = summary.buckets[1]
    assert lifeos_bucket.turns == 6
    assert lifeos_bucket.total_tokens == 11500
    assert lifeos_bucket.lane == "local"
    assert len(lifeos_bucket.children) == 1
    agents = lifeos_bucket.children[0].children
    assert [a.key for a in agents] == ["session:principal-chat", "session:lifeos-ops"]
    assert agents[0].total_tokens == 9000
    assert agents[1].total_tokens == 2500


def test_http_ui_telemetry_summary_cookie_only_and_allowlisted_ranges() -> None:
    cfg = GatewayConfig(bearer_token="tel-secret", ui_password="ui-secret-password")
    cfg.telemetry = TelemetryConfig(retention_days=30)

    db = _StubTelemetrySummaryDb(sql_rows=[])
    ui_auth = UiAuthManager(db=cast(Any, db), ui_password=cfg.ui_password)
    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        ui_auth=ui_auth,
        probe_external_overview=False,
    )
    client = TestClient(app)

    # POST /v1/telemetry/turns hydrates config.telemetry.retention_days (30)
    r_post = client.post(
        "/v1/telemetry/turns",
        headers={"Authorization": "Bearer tel-secret"},
        json={"source": "agy:interactive", "status": "done"},
    )
    assert r_post.status_code == 200
    assert db.seen_ttl_days[-1] == 30

    # GET /ui/telemetry/summary MUST reject Bearer token with 401
    assert (
        client.get(
            "/ui/telemetry/summary?range=7d",
            headers={"Authorization": "Bearer tel-secret"},
        ).status_code
        == 401
    )

    cookie_val, _session = asyncio.run(ui_auth.create_session(auth_method="password"))
    client.cookies.set(cfg.ui.cookie_name, cookie_val)

    # Cross-origin rejected with 403
    assert (
        client.get(
            "/ui/telemetry/summary?range=7d",
            headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
        ).status_code
        == 403
    )

    # Invalid / injection ranges rejected with 422
    for bad_range in ("90d", "1h", "7d; DROP TABLE principal_turn_telemetry", "all"):
        r_bad = client.get(
            f"/ui/telemetry/summary?range={bad_range}",
            headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
        )
        assert r_bad.status_code == 422

    # Allowlisted ranges succeed
    for good_range in ("24h", "7d", "30d"):
        r_ok = client.get(
            f"/ui/telemetry/summary?range={good_range}",
            headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["range"] == good_range
        assert body["retention_days"] == 30
        assert body["buckets"] == []


def test_merge_unified_turns_never_emits_duplicate_call_ids_across_session_restarts() -> None:
    """Regression: restarted RPC sessions reset turn_id=1 and must not produce duplicate call_ids."""
    from mypai.gateway.overview import _merge_unified_turns

    db_turns = [
        {
            "call_id": "CL-01a2a9f2-8516-77ef-adcb-bcf705bd36ee",
            "source": "session:principal-chat",
            "caller_type": "session",
            "session_id": "1fd5b551-352e-4d8a-b17d-59b99521b00e",
            "status": "done",
            "started_at": "2026-12-24T21:26:13.014819Z",
            "input_tokens": 20753,
            "output_tokens": 212,
        }
    ]
    rpc_telemetry = [
        # Same turn as DB row (5 ms later, no call_id) -> deduplicated by (source, session_id, ~started_at)
        {
            "session": "principal-chat",
            "session_id": "1fd5b551-352e-4d8a-b17d-59b99521b00e",
            "turn_id": 1,
            "status": "done",
            "started_at": "2026-12-24T21:26:13.019643Z",
            "input_tokens": 20753,
            "output_tokens": 212,
        },
        # Earlier session before restart, also turn_id=1 -> distinct synthetic call_id incorporating session_id
        {
            "session": "principal-chat",
            "session_id": "0d30cd52-1fb1-4aaa-9ca7-ac52e5035f81",
            "turn_id": 1,
            "status": "done",
            "started_at": "2026-12-24T21:14:15.421216Z",
            "input_tokens": 20646,
            "output_tokens": 433,
        },
        # Duplicate in-memory entry with identical session_id & turn_id -> deduplicated
        {
            "session": "principal-chat",
            "session_id": "0d30cd52-1fb1-4aaa-9ca7-ac52e5035f81",
            "turn_id": 1,
            "status": "done",
            "started_at": "2026-12-24T21:14:15.421216Z",
            "input_tokens": 20646,
            "output_tokens": 433,
        },
        # Explicit call_id matching DB row -> deduplicated
        {
            "session": "principal-chat",
            "session_id": "1fd5b551-352e-4d8a-b17d-59b99521b00e",
            "call_id": "CL-01a2a9f2-8516-77ef-adcb-bcf705bd36ee",
            "turn_id": 1,
            "status": "done",
            "started_at": "2026-12-24T21:26:25.000000Z",
        },
    ]

    merged = _merge_unified_turns(db_turns, rpc_telemetry)
    call_ids = [r["call_id"] for r in merged]
    assert len(call_ids) == len(set(call_ids))
    assert call_ids == [
        "CL-01a2a9f2-8516-77ef-adcb-bcf705bd36ee",
        "rpc:principal-chat:0d30cd52:1",
    ]


def test_aggregate_telemetry_summary_zeroes_local_and_agy_plan_costs_and_computes_api_equiv() -> (
    None
):
    """Local GPU & agy Abo plan have $0.00 actual cost_usd; metered cloud preserves cost_usd; all compute api_equiv_usd."""
    since = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc)
    cfg_pricing = pricing.load_pricing(CANONICAL_PRICING_YML)
    summary = aggregate_telemetry_summary(
        [
            {
                "harness_call": "lifeos --rpc --name principal-chat",
                "runner": "omp-rpc",
                "caller_type": "session",
                "model": "llama.cpp/chat",
                "source": "session:principal-chat",
                "lane": "local",
                "status": "done",
                "input_tokens": 20000,
                "output_tokens": 300,
                "cost_usd": 0.075,
            },
            {
                "harness_call": "agy:interactive",
                "runner": "agy",
                "caller_type": "interactive-gui",
                "model": "gemini-4-neon-high",
                "source": "agy:interactive",
                "lane": "cloud",
                "status": "done",
                "input_tokens": 50000,
                "output_tokens": 1000,
                "cost_usd": 0.42,
            },
            {
                "harness_call": "omp --cloud",
                "runner": "omp-call",
                "caller_type": "workflow",
                "model": "deepseek/deepseek-flash",
                "source": "workflow:plan-cloud",
                "lane": "cloud",
                "status": "done",
                "input_tokens": 100000,
                "output_tokens": 2000,
                "cost_usd": 0.19,
            },
        ],
        range_key="7d",
        retention_days=30,
        since=since,
        pricing_config=cfg_pricing,
        today=date(2026, 12, 24),
    )
    assert summary.cost_usd == pytest.approx(0.19)
    assert summary.totals.cost_usd == pytest.approx(0.19)
    assert summary.api_equiv_usd > 0.0
    assert summary.totals.api_equiv_usd == pytest.approx(summary.api_equiv_usd)
    by_key = {b.key: b for b in summary.buckets}
    assert by_key["lifeos"].cost_usd == 0.0
    assert by_key["lifeos"].api_equiv_usd > 0.0
    assert by_key["lifeos"].children[0].key == "chat"  # llama.cpp/ stripped
    assert by_key["agy"].cost_usd == 0.0  # Abo plan -> $0 actual spend
    assert by_key["agy"].api_equiv_usd > 0.0
    assert by_key["omp"].cost_usd == pytest.approx(0.19)
    assert by_key["omp"].api_equiv_usd > 0.0
    assert summary.pricing_meta.unmapped_models == []
    assert {b.key for b in summary.by_lane} == {"local", "cloud"}
    assert {b.key for b in summary.by_harness} == {"lifeos", "agy", "omp"}


def test_aggregate_telemetry_summary_normalizes_hooks_unreported_and_unmapped() -> None:
    """Ephemeral <pid>/ leaves collapse, missing/'unknown' models become '(unreported)', and real unmapped models warn."""
    since = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc)
    cfg_pricing = pricing.load_pricing(CANONICAL_PRICING_YML)
    summary = aggregate_telemetry_summary(
        [
            {
                "harness_call": "claude-shim",
                "runner": "claude-shim",
                "caller_type": "hook",
                "model": "llama.cpp/nanbeige4.3-3b",
                "source": "12345/claude-shim",
                "metadata": {"hook_name": "PromptProcessing.hook.ts"},
                "lane": "local",
                "status": "done",
                "input_tokens": 1000,
                "output_tokens": 50,
            },
            {
                "harness_call": "claude-shim",
                "runner": "claude-shim",
                "caller_type": "hook",
                "model": "nanbeige4.3-3b",
                "source": "hook:PromptProcessing.hook.ts",
                "lane": "local",
                "status": "done",
                "input_tokens": 2000,
                "output_tokens": 100,
            },
            {
                "harness_call": "omp",
                "runner": "omp",
                "caller_type": "headless-harness",
                "model": None,
                "source": "99881/omp",
                "lane": "local",
                "status": "done",
                "input_tokens": 500,
                "output_tokens": 50,
            },
            {
                "harness_call": "agy-call --workflow",
                "runner": "agy-call",
                "caller_type": "workflow",
                "model": "unknown",
                "source": "workflow:plan-cloud",
                "lane": "cloud",
                "status": "done",
                "input_tokens": 400,
                "output_tokens": 40,
            },
            {
                "harness_call": "agy-call --workflow",
                "runner": "agy-call",
                "caller_type": "workflow",
                "model": "mystery-cloud-model-9",
                "source": "workflow:build-cloud",
                "lane": "cloud",
                "status": "done",
                "input_tokens": 3000,
                "output_tokens": 500,
            },
        ],
        range_key="7d",
        retention_days=30,
        since=since,
        pricing_config=cfg_pricing,
        today=date(2027, 5, 1),  # >90d -> stale
    )

    # Both PromptProcessing hook rows merge into nanbeige4.3-3b -> hook:PromptProcessing
    by_harness = {b.key: b for b in summary.buckets}
    shim_models = {m.key: m for m in by_harness["claude-shim"].children}
    assert list(shim_models.keys()) == ["nanbeige4.3-3b"]
    shim_agents = {a.key: a for a in shim_models["nanbeige4.3-3b"].children}
    assert list(shim_agents.keys()) == ["hook:PromptProcessing"]
    assert shim_agents["hook:PromptProcessing"].turns == 2
    assert shim_agents["hook:PromptProcessing"].api_equiv_usd > 0.0

    # Ephemeral 99881/omp collapses to 'omp' and missing model renders as '(unreported)'
    omp_models = {m.key: m for m in by_harness["omp"].children}
    assert list(omp_models.keys()) == [UNREPORTED_MODEL_LABEL]
    assert [a.key for a in omp_models[UNREPORTED_MODEL_LABEL].children] == ["omp"]

    # 'unknown' renders as '(unreported)' and is NEVER reported in unmapped_models[]
    agy_models = {m.key: m for m in by_harness["agy"].children}
    assert UNREPORTED_MODEL_LABEL in agy_models
    assert "unknown" not in agy_models
    assert summary.pricing_meta.unmapped_models == ["mystery-cloud-model-9"]
    assert summary.pricing_meta.stale is True

    # Serialized JSON includes locked T2/T3b contract keys
    dumped = summary.model_dump(mode="json")
    for key in (
        "api_equiv_usd",
        "totals",
        "by_lane",
        "by_harness",
        "by_model",
        "by_agent",
        "pricing_meta",
    ):
        assert key in dumped
    assert dumped["pricing_meta"]["unmapped_models"] == ["mystery-cloud-model-9"]
    assert dumped["pricing_meta"]["stale"] is True


def test_turn_telemetry_accepts_hook_caller_type() -> None:
    req = TurnTelemetryUpsertRequest(
        source="hook:PromptProcessing",
        caller_type="hook",
        lane="local",
        runner="claude-shim",
        model="tiny",
        status="done",
    )
    assert req.caller_type == "hook"


@pytest.mark.asyncio
async def test_turn_telemetry_service_weekly_rollups_no_db_returns_empty() -> None:
    svc = TurnTelemetryService(None, retention_days=30)
    assert await svc.refresh_weekly_rollups() == {
        "telemetry_upserted": 0,
        "telemetry_pruned": 0,
        "activity_upserted": 0,
        "activity_pruned": 0,
    }
    assert await svc.get_weekly_rollups(weeks=12) == []
