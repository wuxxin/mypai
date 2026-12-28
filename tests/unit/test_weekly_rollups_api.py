"""Unit tests for Phase 21 Wave 1A Track 5: 2-year ISO-week (Mo-So) weekly rollups HTTP APIs."""

from __future__ import annotations

import asyncio
import datetime as dt
import sqlite3
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi.testclient import TestClient as FastApiTestClient
from starlette.testclient import TestClient

from mypai import pricing
from mypai.gateway.api import create_http_app
from mypai.gateway.config import GatewayConfig, TelemetryConfig
from mypai.gateway.routes import telemetry as telemetry_routes_mod
from mypai.gateway.telemetry import (
    TurnTelemetryService,
    aggregate_weekly_gateway_buckets,
    build_weekly_activity_rollup_rows,
    build_weekly_telemetry_rollup_rows,
)
from mypai.gateway.ui_auth import UiAuthManager
from mypai.inference import router as router_mod
from mypai.iso_week import ROLLUP_TIMEZONE_NAME, WEEKLY_ROLLUP_RETENTION_WEEKS

REPO_ROOT = Path(__file__).resolve().parents[2]
CANONICAL_PRICING_YML = REPO_ROOT / "config" / "pricing.yml"
CANONICAL_ROUTER_YML = REPO_ROOT / "config" / "inference" / "router.yml"


class _StubChannel:
    name = "signal"


class _StubApprovals:
    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return []


class _WeeklyStubPool:
    """In-memory fake asyncpg pool serving parameterized SQL queries for weekly rollups."""

    def __init__(
        self,
        *,
        raw_turns: list[dict[str, Any]] | None = None,
        approvals: list[dict[str, Any]] | None = None,
        asks: list[dict[str, Any]] | None = None,
        informs: list[dict[str, Any]] | None = None,
        board_cards: list[dict[str, Any]] | None = None,
        chat_turns: list[dict[str, Any]] | None = None,
        signal_in: list[dict[str, Any]] | None = None,
        signal_out: list[dict[str, Any]] | None = None,
    ) -> None:
        self.raw_turns = list(raw_turns or [])
        self.approvals = list(approvals or [])
        self.asks = list(asks or [])
        self.informs = list(informs or [])
        self.board_cards = list(board_cards or [])
        self.chat_turns = list(chat_turns or [])
        self.signal_in = list(signal_in or [])
        self.signal_out = list(signal_out or [])

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        del args
        if "FROM principal_turn_telemetry" in sql:
            return list(self.raw_turns)
        if "FROM principal_approvals" in sql:
            return list(self.approvals)
        if "FROM principal_asks" in sql:
            return list(self.asks)
        if "FROM principal_informs" in sql:
            return list(self.informs)
        if "FROM board_cards" in sql:
            return list(self.board_cards)
        if "FROM principal_chat_turns" in sql:
            return list(self.chat_turns)
        if "FROM principal_inbound_dedup" in sql:
            return list(self.signal_in)
        if "FROM principal_outbound_dedup" in sql:
            return list(self.signal_out)
        return []


class _WeeklyStubDb:
    """In-memory GatewayDatabase stub supporting weekly rollup upsert/list/prune + UI auth."""

    def __init__(self, *, pool: _WeeklyStubPool | None = None) -> None:
        self._pool = pool
        self.ui_sessions: dict[str, dict[str, Any]] = {}
        self.telemetry_rollups: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        self.activity_rollups: dict[str, dict[str, Any]] = {}

    @property
    def pool(self) -> Any:
        return self._pool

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

    async def upsert_weekly_telemetry_rollup(self, **kwargs: Any) -> None:
        key = (
            str(kwargs["iso_week"]),
            str(kwargs.get("lane", "unknown")),
            str(kwargs.get("harness", "unknown")),
            str(kwargs.get("model", "(unreported)")),
            str(kwargs.get("agent", "unknown")),
        )
        row = dict(kwargs)
        row["timezone"] = row.pop("timezone_name", ROLLUP_TIMEZONE_NAME)
        self.telemetry_rollups[key] = row

    async def list_weekly_telemetry_rollups(self, *, weeks: int = 104) -> list[dict[str, Any]]:
        clamped = max(1, min(int(weeks), 104))
        distinct_weeks = sorted(
            {(r["week_start"], r["iso_week"]) for r in self.telemetry_rollups.values()},
            reverse=True,
        )[:clamped]
        keep = {wk for _, wk in distinct_weeks}
        rows = [dict(r) for r in self.telemetry_rollups.values() if r["iso_week"] in keep]
        rows.sort(key=lambda r: (r["week_start"], r["lane"], r["harness"], r["model"], r["agent"]))
        return rows

    async def prune_weekly_telemetry_rollups(self, *, cutoff_week_start: Any) -> int:
        to_del = [
            k for k, v in self.telemetry_rollups.items() if v["week_start"] < cutoff_week_start
        ]
        for k in to_del:
            del self.telemetry_rollups[k]
        return len(to_del)

    async def upsert_weekly_activity_rollup(self, **kwargs: Any) -> None:
        row = dict(kwargs)
        row["timezone"] = row.pop("timezone_name", ROLLUP_TIMEZONE_NAME)
        self.activity_rollups[str(kwargs["iso_week"])] = row

    async def list_weekly_activity_rollups(self, *, weeks: int = 104) -> list[dict[str, Any]]:
        clamped = max(1, min(int(weeks), 104))
        rows = sorted(
            self.activity_rollups.values(),
            key=lambda r: r["week_start"],
            reverse=True,
        )[:clamped]
        rows.sort(key=lambda r: r["week_start"])
        return [dict(r) for r in rows]

    async def prune_weekly_activity_rollups(self, *, cutoff_week_start: Any) -> int:
        to_del = [
            k for k, v in self.activity_rollups.items() if v["week_start"] < cutoff_week_start
        ]
        for k in to_del:
            del self.activity_rollups[k]
        return len(to_del)


def test_build_weekly_telemetry_and_activity_rollups_berlin_tz_and_104w_retention() -> None:
    """Verify Berlin Mo-So bucketing, timeout classification, pricing, activity counts & 104w cutoff."""
    now = dt.datetime(2026, 12, 28, 12, 0, tzinfo=dt.timezone.utc)
    cfg_pricing = pricing.load_pricing(CANONICAL_PRICING_YML)

    turns = [
        # Sunday 2026-12-27 22:30 UTC == Sunday 23:30 CET -> 2026-W52
        {
            "started_at": dt.datetime(2026, 12, 27, 22, 30, tzinfo=dt.timezone.utc),
            "lane": "local",
            "harness_call": "lifeos --rpc --name principal-chat",
            "model": "llama.cpp/qwen3.8-flash-next",
            "source": "session:principal-chat",
            "status": "done",
            "input_tokens": 10_000,
            "cached_input_tokens": 6_000,
            "output_tokens": 1_000,
            "cost_usd": 0.99,  # Local must be zeroed in actual cost_usd
            "duration_ms": 2500,
        },
        # Timeout turn (status='error' with timeout error_summary) in 2026-W52
        {
            "started_at": dt.datetime(2026, 12, 26, 14, 0, tzinfo=dt.timezone.utc),
            "lane": "local",
            "harness_call": "lifeos --rpc --name principal-chat",
            "model": "qwen3.8-flash-next",
            "source": "session:principal-chat",
            "status": "error",
            "error_summary": "Turn timed out after 300s",
            "input_tokens": 2_000,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "duration_ms": 300_000,
        },
        # Sunday 2026-12-27 23:30 UTC == Monday 2026-12-28 00:30 CET -> 2026-W53
        {
            "started_at": dt.datetime(2026, 12, 27, 23, 30, tzinfo=dt.timezone.utc),
            "lane": "cloud",
            "harness_call": "agy:interactive",
            "model": "gemini-pro",
            "source": "antigravity-bridge",
            "status": "cancelled",
            "input_tokens": 5_000,
            "cached_input_tokens": 2_000,
            "output_tokens": 500,
            "cost_usd": 0.50,  # agy Abo -> actual cost_usd=0.0, api_equiv_usd > 0
            "duration_ms": 1200,
        },
        # Expired turn (>104 weeks old) -> excluded
        {
            "started_at": dt.datetime(2023, 6, 1, 10, 0, tzinfo=dt.timezone.utc),
            "lane": "local",
            "harness_call": "omp",
            "model": "qwen3.8-flash-next",
            "source": "omp",
            "status": "done",
            "input_tokens": 100,
            "output_tokens": 50,
            "duration_ms": 100,
        },
    ]

    t_rows = build_weekly_telemetry_rollup_rows(
        turns, now=now, retention_weeks=104, pricing_config=cfg_pricing
    )
    assert [r["iso_week"] for r in t_rows] == ["2026-W52", "2026-W53"]

    w52 = t_rows[0]
    assert w52["week_start"] == dt.date(2026, 12, 21)
    assert w52["week_end"] == dt.date(2026, 12, 27)
    assert w52["lane"] == "local"
    assert w52["harness"] == "lifeos"
    assert w52["model"] == "qwen3.8-flash-next"
    assert w52["agent"] == "session:principal-chat"
    assert w52["turns"] == 2
    assert w52["done_turns"] == 1
    assert w52["timeout_turns"] == 1
    assert w52["error_turns"] == 0
    assert w52["input_tokens"] == 12_000
    assert w52["cached_input_tokens"] == 6_000
    assert w52["output_tokens"] == 1_000
    assert w52["cost_usd"] == 0.0
    assert w52["api_equiv_usd"] > 0.0
    assert w52["total_duration_ms"] == 302_500

    w53 = t_rows[1]
    assert w53["week_start"] == dt.date(2026, 12, 28)
    assert w53["week_end"] == dt.date(2027, 1, 3)
    assert w53["cancelled_turns"] == 1
    assert w53["cost_usd"] == 0.0
    assert w53["api_equiv_usd"] > 0.0

    # Activity rollups
    a_rows = build_weekly_activity_rollup_rows(
        approvals=[
            {
                "created_at": dt.datetime(2026, 12, 22, 9, 0, tzinfo=dt.timezone.utc),
                "resolved_at": dt.datetime(2026, 12, 22, 9, 5, tzinfo=dt.timezone.utc),
            }
        ],
        asks=[
            {
                "created_at": dt.datetime(2026, 12, 22, 10, 0, tzinfo=dt.timezone.utc),
                "resolved_at": None,
            }
        ],
        informs=[{"created_at": dt.datetime(2026, 12, 23, 8, 0, tzinfo=dt.timezone.utc)}],
        board_cards=[
            {
                "created_at": dt.datetime(2026, 12, 21, 10, 0, tzinfo=dt.timezone.utc),
                "updated_at": dt.datetime(2026, 12, 24, 15, 0, tzinfo=dt.timezone.utc),
                "status": "done",
            }
        ],
        chat_turns=[
            {
                "created_at": dt.datetime(2026, 12, 22, 11, 0, tzinfo=dt.timezone.utc),
                "source_channel": "webui",
            },
            {
                "created_at": dt.datetime(2026, 12, 22, 11, 5, tzinfo=dt.timezone.utc),
                "source_channel": "gnome-webview",
            },
            {
                "created_at": dt.datetime(2026, 12, 22, 11, 10, tzinfo=dt.timezone.utc),
                "source_channel": "signal",
            },
        ],
        signal_in=[{"received_at": dt.datetime(2026, 12, 22, 12, 0, tzinfo=dt.timezone.utc)}],
        signal_out=[
            {"created_at": dt.datetime(2026, 12, 22, 12, 1, tzinfo=dt.timezone.utc)},
            {"created_at": dt.datetime(2026, 12, 22, 12, 2, tzinfo=dt.timezone.utc)},
        ],
        now=now,
    )
    assert len(a_rows) == 1
    act = a_rows[0]
    assert act["iso_week"] == "2026-W52"
    assert act["approvals_created"] == 1
    assert act["approvals_resolved"] == 1
    assert act["asks_created"] == 1
    assert act["asks_resolved"] == 0
    assert act["informs_created"] == 1
    assert act["board_cards_created"] == 1
    assert act["board_cards_shipped"] == 1
    assert act["chat_turns_webui"] == 1
    assert act["chat_turns_gnome_webview"] == 1
    assert act["chat_turns_signal"] == 1
    assert act["signal_messages_in"] == 1
    assert act["signal_messages_out"] == 2

    buckets = aggregate_weekly_gateway_buckets(t_rows, a_rows, weeks=12)
    assert [b["iso_week"] for b in buckets] == ["2026-W52", "2026-W53"]
    assert buckets[0]["totals"]["turns"] == 2
    assert buckets[0]["totals"]["cache_hit_pct"] == pytest.approx(50.0)
    assert buckets[0]["by_lane"][0]["key"] == "local"
    assert buckets[0]["by_harness"][0]["key"] == "lifeos"
    assert buckets[0]["by_model"][0]["key"] == "qwen3.8-flash-next"
    assert buckets[0]["by_agent"][0]["key"] == "session:principal-chat"
    assert buckets[0]["activity"]["board_cards_shipped"] == 1
    assert buckets[1]["activity"]["board_cards_shipped"] == 0


@pytest.mark.asyncio
async def test_gateway_refresh_weekly_rollups_prunes_old_and_preserves_historical_weeks() -> None:
    """Refreshing rollups prunes >104w rows while preserving 30d..104w historical snapshots."""
    now = dt.datetime(2026, 12, 28, 12, 0, tzinfo=dt.timezone.utc)
    pool = _WeeklyStubPool(
        raw_turns=[
            {
                "started_at": dt.datetime(2026, 12, 28, 10, 0, tzinfo=dt.timezone.utc),
                "lane": "local",
                "harness_call": "omp",
                "model": "qwen3.8-flash-next",
                "source": "session:principal-chat",
                "status": "done",
                "input_tokens": 4000,
                "cached_input_tokens": 2000,
                "output_tokens": 400,
                "duration_ms": 1000,
            }
        ],
        informs=[{"created_at": dt.datetime(2026, 12, 28, 11, 0, tzinfo=dt.timezone.utc)}],
    )
    db = _WeeklyStubDb(pool=pool)
    # Pre-seed an older week within 104w retention (beyond 30d raw TTL) and an expired >104w week
    await db.upsert_weekly_telemetry_rollup(
        iso_week="2026-W10",
        week_start=dt.date(2026, 3, 2),
        week_end=dt.date(2026, 3, 8),
        lane="cloud",
        harness="agy",
        model="gemini-pro",
        agent="antigravity-bridge",
        turns=15,
        done_turns=15,
        input_tokens=50_000,
        cached_input_tokens=20_000,
        output_tokens=5_000,
        api_equiv_usd=0.25,
    )
    await db.upsert_weekly_telemetry_rollup(
        iso_week="2023-W01",
        week_start=dt.date(2023, 1, 2),
        week_end=dt.date(2023, 1, 8),
        lane="local",
        harness="omp",
        model="old",
        agent="old",
        turns=1,
    )
    await db.upsert_weekly_activity_rollup(
        iso_week="2023-W01",
        week_start=dt.date(2023, 1, 2),
        week_end=dt.date(2023, 1, 8),
        informs_created=4,
    )

    cfg_pricing = pricing.load_pricing(CANONICAL_PRICING_YML)
    svc = TurnTelemetryService(cast(Any, db), retention_days=30, pricing_config=cfg_pricing)
    res = await svc.refresh_weekly_rollups(now=now)
    assert res["telemetry_upserted"] == 1
    assert res["telemetry_pruned"] == 1
    assert res["activity_upserted"] == 1
    assert res["activity_pruned"] == 1

    buckets = await svc.get_weekly_rollups(weeks=52, refresh=False)
    assert [b["iso_week"] for b in buckets] == ["2026-W10", "2026-W53"]
    assert buckets[0]["totals"]["turns"] == 15
    assert buckets[1]["totals"]["turns"] == 1
    assert buckets[1]["activity"]["informs_created"] == 1


def test_http_ui_telemetry_weekly_cookie_only_clamping_and_fail_soft_router(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /ui/telemetry/weekly enforces cookie-only + same-origin, clamps weeks, and proxies router fail-soft."""
    cfg = GatewayConfig(bearer_token="tel-secret", ui_password="ui-secret-password")
    cfg.telemetry = TelemetryConfig(retention_days=30)

    db = _WeeklyStubDb()
    asyncio.run(
        db.upsert_weekly_telemetry_rollup(
            iso_week="2026-W52",
            week_start=dt.date(2026, 12, 21),
            week_end=dt.date(2026, 12, 27),
            lane="local",
            harness="lifeos",
            model="qwen3.8-flash-next",
            agent="session:principal-chat",
            turns=5,
            done_turns=5,
            input_tokens=10_000,
            cached_input_tokens=7_000,
            output_tokens=1_200,
            api_equiv_usd=0.05,
            total_duration_ms=5000,
        )
    )
    asyncio.run(
        db.upsert_weekly_activity_rollup(
            iso_week="2026-W52",
            week_start=dt.date(2026, 12, 21),
            week_end=dt.date(2026, 12, 27),
            approvals_created=2,
            approvals_resolved=2,
            board_cards_shipped=1,
            chat_turns_signal=3,
        )
    )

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

    # 1. Must reject unauthenticated and Bearer-token callers with 401
    assert client.get("/ui/telemetry/weekly").status_code == 401
    assert (
        client.get(
            "/ui/telemetry/weekly?weeks=12",
            headers={"Authorization": "Bearer tel-secret"},
        ).status_code
        == 401
    )

    cookie_val, _session = asyncio.run(ui_auth.create_session(auth_method="password"))
    client.cookies.set(cfg.ui.cookie_name, cookie_val)

    # 2. Cross-origin rejected with 403
    assert (
        client.get(
            "/ui/telemetry/weekly?weeks=12",
            headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
        ).status_code
        == 403
    )

    # 3. Non-integer weeks rejected with 422
    same_origin = {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}
    assert client.get("/ui/telemetry/weekly?weeks=abc", headers=same_origin).status_code == 422

    # 4. Proxies local-router weekly usage cleanly when available + clamps weeks to 1..104
    seen_router_weeks: list[int] = []

    async def _fake_router_ok(_base_url: str, *, weeks: int = 12) -> dict[str, Any]:
        seen_router_weeks.append(weeks)
        return {
            "available": True,
            "weeks_requested": weeks,
            "retention_weeks": 104,
            "timezone": ROLLUP_TIMEZONE_NAME,
            "weeks": [
                {
                    "iso_week": "2026-W52",
                    "week_start": "2026-12-21",
                    "week_end": "2026-12-27",
                    "totals": {"calls": 10, "status_504": 1, "status_499": 2},
                }
            ],
        }

    monkeypatch.setattr(telemetry_routes_mod, "_fetch_router_weekly_usage", _fake_router_ok)

    r_default = client.get("/ui/telemetry/weekly", headers=same_origin)
    assert r_default.status_code == 200
    body = r_default.json()
    assert body["weeks_requested"] == 12
    assert body["retention_weeks"] == WEEKLY_ROLLUP_RETENTION_WEEKS
    assert body["timezone"] == ROLLUP_TIMEZONE_NAME
    assert len(body["gateway"]) == 1
    assert body["gateway"][0]["iso_week"] == "2026-W52"
    assert body["gateway"][0]["totals"]["turns"] == 5
    assert body["gateway"][0]["activity"]["board_cards_shipped"] == 1
    assert body["router"]["available"] is True
    assert body["router"]["weeks"][0]["totals"]["calls"] == 10
    assert seen_router_weeks[-1] == 12

    # Clamping: 0 -> 1, 999 -> 104
    assert (
        client.get("/ui/telemetry/weekly?weeks=0", headers=same_origin).json()["weeks_requested"]
        == 1
    )
    assert seen_router_weeks[-1] == 1
    assert (
        client.get("/ui/telemetry/weekly?weeks=999", headers=same_origin).json()["weeks_requested"]
        == 104
    )
    assert seen_router_weeks[-1] == 104

    # 5. Fail-soft when local-router is unreachable: never fails Gateway endpoint
    async def _fail_router_client(*args: Any, **kwargs: Any) -> Any:
        raise httpx.ConnectError("connection refused")

    monkeypatch.undo()
    monkeypatch.setattr(httpx.AsyncClient, "get", _fail_router_client)
    r_degraded = client.get("/ui/telemetry/weekly?weeks=26", headers=same_origin)
    assert r_degraded.status_code == 200
    degraded_body = r_degraded.json()
    assert degraded_body["weeks_requested"] == 26
    assert len(degraded_body["gateway"]) == 1
    assert degraded_body["router"]["available"] is False
    assert degraded_body["router"]["weeks"] == []


def test_local_router_v1_usage_weekly_endpoint_breakdowns_and_error_buckets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET :21080/v1/usage/weekly returns Mo-So buckets with by_backend/by_model/by_service & HTTP error buckets."""
    db_file = tmp_path / "local-router-usage.db"
    monkeypatch.setenv("LOCAL_ROUTER_CONFIG", str(CANONICAL_ROUTER_YML))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(router_mod, "get_usage_db_path", lambda: str(db_file))
    monkeypatch.setattr(router_mod, "_db_conn", None)
    monkeypatch.setattr(router_mod, "usage_data_memory", {})
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", True)

    conn = router_mod.get_db_connection()
    try:
        ts1 = dt.datetime(2026, 12, 22, 10, 0, tzinfo=dt.timezone.utc).timestamp()
        ts2 = dt.datetime(2026, 12, 23, 10, 0, tzinfo=dt.timezone.utc).timestamp()
        ts3 = dt.datetime(2026, 12, 24, 10, 0, tzinfo=dt.timezone.utc).timestamp()
        ts4 = dt.datetime(2026, 12, 25, 10, 0, tzinfo=dt.timezone.utc).timestamp()
        conn.executemany(
            """
            INSERT INTO request_events (
                timestamp, date, agent, service, model,
                uncached_input, cached_input, cached_write, output,
                is_streaming, status_code, duration
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            [
                # chat (strata): 200 OK, tok/s = 100/2.0 = 50.0
                (
                    ts1,
                    "2026-12-22",
                    "omp",
                    "chat",
                    "qwen3.8-flash-next",
                    1000,
                    3000,
                    0,
                    100,
                    1,
                    200,
                    2.0,
                ),
                # chat (strata): 504 timeout
                (
                    ts2,
                    "2026-12-23",
                    "omp",
                    "chat",
                    "qwen3.8-flash-next",
                    500,
                    500,
                    0,
                    0,
                    0,
                    504,
                    10.0,
                ),
                # fim (llama.cpp): 499 client disconnect
                (ts3, "2026-12-24", "zed", "fim", "qwen2.5-coder-fim", 200, 200, 0, 0, 0, 499, 0.5),
                # fim (llama.cpp): 429 fast-shed
                (ts4, "2026-12-25", "zed", "fim", "qwen2.5-coder-fim", 100, 0, 0, 0, 0, 429, 0.25),
            ],
        )
        # Also pre-seed a historical week directly in weekly_aggregates (no raw events)
        conn.execute(
            """
            INSERT INTO weekly_aggregates (
                iso_week, week_start, week_end, timezone,
                agent, service, model,
                calls, streaming_calls, calls_post,
                uncached_input, cached_input, cached_write, output,
                duration_post, duration_streaming,
                median_tok_s, p95_tok_s, median_duration_s, p95_duration_s,
                errors_json, updated_at
            ) VALUES (
                '2026-W10', '2026-03-02', '2026-03-08', 'Europe/Berlin',
                'omp', 'chat', 'qwen3.8-flash-next',
                8, 8, 0,
                4000, 12000, 0, 1600,
                0.0, 20.0,
                80.0, 95.0, 2.5, 4.0,
                '{"500": 1, "504": 2}', 1772900000.0
            );
            """
        )
        conn.commit()
        router_mod.rollup_weekly_aggregates(
            conn,
            iso_week="2026-W52",
            now=dt.datetime(2026, 12, 28, 12, 0, tzinfo=dt.timezone.utc),
        )

        with FastApiTestClient(router_mod.app) as client:
            r_default = client.get("/v1/usage/weekly")
            assert r_default.status_code == 200
            payload = r_default.json()
            assert payload["available"] is True
            assert payload["weeks_requested"] == 12
            assert payload["retention_weeks"] == 104
            assert payload["timezone"] == "Europe/Berlin"
            assert [w["iso_week"] for w in payload["weeks"]] == ["2026-W10", "2026-W52"]

            w10, w52 = payload["weeks"]
            # Historical week preserves persisted percentiles & error buckets
            assert w10["totals"]["calls"] == 8
            assert w10["totals"]["prompt_tokens"] == 16_000
            assert w10["totals"]["cached_tokens"] == 12_000
            assert w10["totals"]["cache_hit_pct"] == pytest.approx(75.0)
            assert w10["totals"]["median_tok_s"] == pytest.approx(80.0)
            assert w10["totals"]["p95_tok_s"] == pytest.approx(95.0)
            assert w10["totals"]["status_5xx"] == 3
            assert w10["totals"]["status_504"] == 2
            assert w10["totals"]["status_499"] == 0
            assert w10["totals"]["status_4xx"] == 0

            # Recent week computes exact breakdowns across by_backend, by_model, by_service
            assert w52["week_start"] == "2026-12-21"
            assert w52["week_end"] == "2026-12-27"
            assert w52["totals"]["calls"] == 4
            assert w52["totals"]["prompt_tokens"] == 5_500
            assert w52["totals"]["cached_tokens"] == 3_700
            assert w52["totals"]["completion_tokens"] == 100
            assert w52["totals"]["median_tok_s"] == pytest.approx(50.0)
            assert w52["totals"]["status_5xx"] == 1
            assert w52["totals"]["status_504"] == 1
            assert w52["totals"]["status_499"] == 1
            assert w52["totals"]["status_4xx"] == 2

            by_svc = {b["key"]: b for b in w52["by_service"]}
            assert set(by_svc.keys()) == {"chat", "fim"}
            assert by_svc["chat"]["status_504"] == 1
            assert by_svc["fim"]["status_499"] == 1
            assert by_svc["fim"]["status_4xx"] == 2

            by_be = {b["key"]: b for b in w52["by_backend"]}
            assert set(by_be.keys()) == {"strata", "llama.cpp"}

            by_mdl = {b["key"]: b for b in w52["by_model"]}
            assert set(by_mdl.keys()) == {"qwen3.8-flash-next", "qwen2.5-coder-fim"}

            # Clamping: weeks=1 returns only latest week; weeks=500 clamps to 104
            r_one = client.get("/v1/usage/weekly?weeks=1")
            assert r_one.status_code == 200
            assert r_one.json()["weeks_requested"] == 1
            assert [w["iso_week"] for w in r_one.json()["weeks"]] == ["2026-W52"]

            r_max = client.get("/v1/usage/weekly?weeks=500")
            assert r_max.status_code == 200
            assert r_max.json()["weeks_requested"] == 104
    finally:
        if isinstance(router_mod._db_conn, sqlite3.Connection):
            router_mod._db_conn.close()
        router_mod._db_conn = None
