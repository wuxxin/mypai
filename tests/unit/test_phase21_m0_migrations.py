"""Unit and live-Postgres tests for Phase 21 Wave 0 (M0) schema & rollup migrations."""

from __future__ import annotations

import datetime as dt
import hashlib
import os
import sqlite3
from pathlib import Path
from typing import Any

import asyncpg
import pytest
import pytest_asyncio
from pydantic import ValidationError

from mypai.gateway.chat_memory import normalize_source_channel
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.schemas import (
    ROLE_TOKEN_IDS,
    ChatTurnCreateRequest,
    RoleTokenRecord,
    WeeklyActivityRollupRow,
    WeeklyTelemetryRollupRow,
)
from mypai.inference import router as local_router
from mypai.iso_week import (
    ROLLUP_TIMEZONE_NAME,
    WEEKLY_ROLLUP_RETENTION_WEEKS,
    iso_week_for_date,
    iso_week_for_datetime,
    weekly_retention_cutoff_date,
)

TEST_DSN = os.environ.get("MYPAI_TEST_POSTGRES_DSN", "").strip()
REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATION_017 = REPO_ROOT / "src/mypai/gateway/migrations/017_phase21_m0.sql"


def test_iso_week_berlin_boundaries_and_retention_cutoff() -> None:
    """Verify Monday-Sunday ISO-week computation in Europe/Berlin including UTC midnight shift."""
    # Sunday 2026-12-27 23:30 UTC == Monday 2026-12-28 00:30 CET (Europe/Berlin) -> 2026-W53
    sunday_late_utc = dt.datetime(2026, 12, 27, 23, 30, tzinfo=dt.timezone.utc)
    win = iso_week_for_datetime(sunday_late_utc)
    assert win.iso_week == "2026-W53"
    assert win.week_start == dt.date(2026, 12, 28)
    assert win.week_end == dt.date(2027, 1, 3)
    assert win.timezone == ROLLUP_TIMEZONE_NAME

    # Sunday 2026-12-27 22:30 UTC == Sunday 2026-12-27 23:30 CET -> still 2026-W52
    sunday_before_cet_midnight = dt.datetime(2026, 12, 27, 22, 30, tzinfo=dt.timezone.utc)
    win_prev = iso_week_for_datetime(sunday_before_cet_midnight)
    assert win_prev.iso_week == "2026-W52"
    assert win_prev.week_start == dt.date(2026, 12, 21)
    assert win_prev.week_end == dt.date(2026, 12, 27)

    # ISO year boundary: 2025-12-29 is Monday of 2026-W01
    win_y = iso_week_for_date(dt.date(2025, 12, 29))
    assert win_y.iso_week == "2026-W01"
    assert win_y.week_start == dt.date(2025, 12, 29)
    assert win_y.week_end == dt.date(2026, 1, 4)

    # 104-week retention cutoff includes current week + 103 prior weeks
    cutoff = weekly_retention_cutoff_date(dt.date(2026, 12, 28), retention_weeks=104)
    assert cutoff == dt.date(2026, 12, 28) - dt.timedelta(weeks=103)
    assert WEEKLY_ROLLUP_RETENTION_WEEKS == 104


def test_chat_surface_channel_normalization_and_schema_validation() -> None:
    """Verify legacy ui/terminal/messenger normalize cleanly into webui/console/signal."""
    assert normalize_source_channel("webui") == "webui"
    assert normalize_source_channel("ui") == "webui"
    assert normalize_source_channel("terminal") == "webui"
    assert normalize_source_channel("console") == "console"
    assert normalize_source_channel("signal") == "signal"
    assert normalize_source_channel("messenger") == "signal"
    assert normalize_source_channel(None) == "signal"

    assert ChatTurnCreateRequest(text="hi", source_channel="ui").source_channel == "webui"  # type: ignore[arg-type]
    assert ChatTurnCreateRequest(text="hi", source_channel="terminal").source_channel == "webui"  # type: ignore[arg-type]
    assert ChatTurnCreateRequest(text="hi", source_channel="messenger").source_channel == "signal"  # type: ignore[arg-type]
    assert ChatTurnCreateRequest(text="hi", source_channel="console").source_channel == "console"


def test_role_token_schema_enforces_eight_identities_and_verified_bridge_only() -> None:
    """Verify role-bound token schema invariants (8 tokens + bridge-only + cloud_restricted)."""
    assert ROLE_TOKEN_IDS == (
        "token:admin",
        "token:admin-cloud",
        "token:coordinator",
        "token:peer",
        "token:peer-cloud",
        "token:limited",
        "token:dagu-internal",
        "token:desktop-bridge",
    )
    digest = hashlib.sha256(b"test-token").hexdigest()

    bridge = RoleTokenRecord(
        token_id="token:desktop-bridge",
        role="desktop-bridge",
        token_sha256=digest,
        principal_verified=True,
    )
    assert bridge.principal_verified is True
    assert bridge.cloud_restricted is False

    admin = RoleTokenRecord(
        token_id="token:admin",
        role="admin",
        token_sha256=digest,
        principal_verified=False,
    )
    assert admin.principal_verified is False
    assert admin.cloud_restricted is False

    admin_cloud = RoleTokenRecord(
        token_id="token:admin-cloud",
        role="admin-cloud",
        token_sha256=digest,
        principal_verified=False,
    )
    assert admin_cloud.cloud_restricted is True

    # Non-bridge tokens can never be principal_verified=True
    with pytest.raises(ValidationError):
        RoleTokenRecord(
            token_id="token:admin",
            role="admin",
            token_sha256=digest,
            principal_verified=True,
        )

    # Cloud-scoped tokens can never downgrade cloud_restricted=False
    with pytest.raises(ValidationError):
        RoleTokenRecord(
            token_id="token:peer-cloud",
            role="peer-cloud",
            token_sha256=digest,
            principal_verified=False,
            cloud_restricted=False,
        )

    # Bridge token must always be principal_verified=True
    with pytest.raises(ValidationError):
        RoleTokenRecord(
            token_id="token:desktop-bridge",
            role="desktop-bridge",
            token_sha256=digest,
            principal_verified=False,
        )

    # token_id must match role
    with pytest.raises(ValidationError):
        RoleTokenRecord(
            token_id="token:peer",
            role="admin",
            token_sha256=digest,
            principal_verified=False,
        )


def test_weekly_rollup_pydantic_models() -> None:
    """Verify Gateway weekly telemetry & activity rollup schemas."""
    t_row = WeeklyTelemetryRollupRow(
        iso_week="2026-W52",
        week_start="2026-12-21",
        week_end="2026-12-27",
        lane="local",
        harness="omp",
        model="qwen3.8-flash-next",
        agent="principal-chat",
        turns=42,
        input_tokens=100_000,
        cached_input_tokens=80_000,
        output_tokens=12_000,
    )
    assert t_row.timezone == "Europe/Berlin"

    a_row = WeeklyActivityRollupRow(
        iso_week="2026-W52",
        week_start="2026-12-21",
        week_end="2026-12-27",
        approvals_created=5,
        approvals_resolved=4,
        chat_turns_webui=10,
        chat_turns_console=3,
        chat_turns_signal=7,
    )
    assert a_row.board_cards_shipped == 0

    with pytest.raises(ValidationError):
        WeeklyActivityRollupRow(
            iso_week="2026-W99",
            week_start="2026-12-21",
            week_end="2026-12-27",
        )


def test_migration_017_sql_contains_all_m0_contracts() -> None:
    """Offline structural check on 017_phase21_m0.sql."""
    sql = MIGRATION_017.read_text(encoding="utf-8")
    assert "('webui', 'gnome-webview', 'signal')" in sql
    for kind in (
        "'chat'",
        "'slash_command'",
        "'starter'",
        "'action_resolution'",
        "'inform_ack'",
        "'media_inbound'",
    ):
        assert kind in sql
    assert "ref_entity_id" in sql
    for tok in (
        "token:admin",
        "token:coordinator",
        "token:peer",
        "token:limited",
        "token:dagu-internal",
        "token:desktop-bridge",
    ):
        assert f"'{tok}'" in sql
    assert "principal_role_tokens_verified_bridge_only" in sql
    assert "principal_weekly_telemetry_rollups" in sql
    assert "principal_weekly_activity_rollups" in sql


def test_local_router_sqlite_weekly_aggregates_migration_rollup_and_pruning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify local-router SQLite weekly_aggregates migration, percentiles, backfill, and 104w prune."""
    db_file = tmp_path / "local-router-usage.db"
    # Pre-seed a legacy SQLite DB (without weekly_aggregates) containing historical daily_aggregates
    raw_conn = sqlite3.connect(db_file)
    raw_conn.execute(
        """
        CREATE TABLE request_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp REAL,
            date TEXT,
            agent TEXT,
            service TEXT,
            model TEXT,
            uncached_input INTEGER,
            cached_input INTEGER,
            cached_write INTEGER,
            output INTEGER,
            is_streaming INTEGER,
            status_code INTEGER,
            duration REAL
        );
        """
    )
    raw_conn.execute(
        """
        CREATE TABLE daily_aggregates (
            date TEXT,
            agent TEXT,
            service TEXT,
            model TEXT,
            calls INTEGER DEFAULT 0,
            streaming_calls INTEGER DEFAULT 0,
            calls_post INTEGER DEFAULT 0,
            uncached_input INTEGER DEFAULT 0,
            cached_input INTEGER DEFAULT 0,
            cached_write INTEGER DEFAULT 0,
            output INTEGER DEFAULT 0,
            duration_post REAL DEFAULT 0.0,
            duration_streaming REAL DEFAULT 0.0,
            errors_streaming_json TEXT DEFAULT '{}',
            errors_post_json TEXT DEFAULT '{}',
            PRIMARY KEY (date, agent, service, model)
        );
        """
    )
    # 1. Recent week (2026-W52: Mon 2026-12-21 .. Sun 2026-12-27) in request_events
    ts_w52_1 = dt.datetime(2026, 12, 22, 10, 0, tzinfo=dt.timezone.utc).timestamp()
    ts_w52_2 = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.timezone.utc).timestamp()
    ts_w52_3 = dt.datetime(2026, 12, 24, 15, 0, tzinfo=dt.timezone.utc).timestamp()
    raw_conn.executemany(
        """
        INSERT INTO request_events (
            timestamp, date, agent, service, model,
            uncached_input, cached_input, cached_write, output,
            is_streaming, status_code, duration
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        [
            # tok/s = 100/2.0 = 50.0, duration = 2.0
            (ts_w52_1, "2026-12-22", "omp", "chat", "qwen3.8", 1000, 4000, 0, 100, 1, 200, 2.0),
            # tok/s = 200/2.0 = 100.0, duration = 2.0
            (ts_w52_2, "2026-12-23", "omp", "chat", "qwen3.8", 500, 3500, 0, 200, 1, 200, 2.0),
            # Error 504, output = 0, duration = 30.0
            (ts_w52_3, "2026-12-24", "omp", "chat", "qwen3.8", 200, 0, 0, 0, 0, 504, 30.0),
        ],
    )
    # 2. Older week within 104w window (2026-W10: Mon 2026-03-02) ONLY in daily_aggregates -> backfilled
    raw_conn.execute(
        """
        INSERT INTO daily_aggregates (
            date, agent, service, model,
            calls, streaming_calls, calls_post,
            uncached_input, cached_input, cached_write, output,
            duration_post, duration_streaming,
            errors_streaming_json, errors_post_json
        ) VALUES ('2026-03-04', 'zed', 'fim', 'qwen2.5-coder-fim', 5, 0, 5, 1000, 500, 0, 250, 10.0, 0.0, '{}', '{"500": 2}');
        """
    )
    # 3. Expired week >104 weeks old (2023-W01) -> must be pruned
    raw_conn.execute(
        """
        INSERT INTO daily_aggregates (
            date, agent, service, model,
            calls, streaming_calls, calls_post,
            uncached_input, cached_input, cached_write, output,
            duration_post, duration_streaming,
            errors_streaming_json, errors_post_json
        ) VALUES ('2023-01-04', 'old', 'chat', 'old-model', 1, 1, 0, 10, 0, 0, 10, 0.0, 1.0, '{}', '{}');
        """
    )
    raw_conn.commit()
    raw_conn.close()

    monkeypatch.setattr(local_router, "get_usage_db_path", lambda: str(db_file))
    monkeypatch.setattr(local_router, "_db_conn", None)
    monkeypatch.setattr(local_router, "usage_data_memory", {})

    conn = local_router.get_db_connection()
    try:
        # Insert a pre-existing expired row directly into weekly_aggregates to verify prune() removes it
        conn.execute(
            """
            INSERT INTO weekly_aggregates (
                iso_week, week_start, week_end, timezone, agent, service, model, calls, updated_at
            ) VALUES ('2023-W01', '2023-01-02', '2023-01-08', 'Europe/Berlin', 'old', 'chat', 'old-model', 1, 1.0);
            """
        )
        conn.commit()

        now = dt.datetime(2026, 12, 28, 12, 0, tzinfo=dt.timezone.utc)
        res = local_router.rollup_weekly_aggregates(conn, now=now, retention_weeks=104)
        assert res["upserted"] == 2
        assert res["pruned"] == 1

        rows = local_router.query_weekly_aggregates(weeks=104, conn=conn)
        assert len(rows) == 2

        # Chronological: 2026-W10 (backfilled from daily_aggregates) then 2026-W52 (from request_events)
        w10, w52 = rows[0], rows[1]
        assert w10["iso_week"] == "2026-W10"
        assert w10["week_start"] == "2026-03-02"
        assert w10["week_end"] == "2026-03-08"
        assert w10["service"] == "fim"
        assert w10["calls"] == 5
        assert w10["errors"] == {"500": 2}
        assert w10["median_tok_s"] is None

        assert w52["iso_week"] == "2026-W52"
        assert w52["week_start"] == "2026-12-21"
        assert w52["week_end"] == "2026-12-27"
        assert w52["timezone"] == "Europe/Berlin"
        assert w52["agent"] == "omp"
        assert w52["service"] == "chat"
        assert w52["model"] == "qwen3.8"
        assert w52["calls"] == 3
        assert w52["streaming_calls"] == 2
        assert w52["calls_post"] == 1
        assert w52["uncached_input"] == 1700
        assert w52["cached_input"] == 7500
        assert w52["output"] == 300
        assert w52["errors"] == {"504": 1}
        assert w52["median_tok_s"] == pytest.approx(75.0)
        assert w52["p95_tok_s"] == pytest.approx(97.5)
        assert w52["median_duration_s"] == pytest.approx(2.0)
        assert w52["p95_duration_s"] == pytest.approx(27.2)

        # Verify live incremental add_usage_record updates weekly_aggregates too
        local_router.add_usage_record(
            agent="zed",
            service="fim",
            model="qwen2.5-coder-fim",
            uncached_input=100,
            cached_input=50,
            cached_write=0,
            output=20,
            is_streaming=False,
            status_code=499,
            duration=1.5,
        )
        live_rows = local_router.query_weekly_aggregates(weeks=104, conn=conn)
        current_wk = iso_week_for_datetime().iso_week
        matching = [r for r in live_rows if r["iso_week"] == current_wk and r["service"] == "fim"]
        assert len(matching) == 1
        assert matching[0]["calls"] >= 1
        assert matching[0]["errors"].get("499", 0) >= 1
    finally:
        conn.close()
        local_router._db_conn = None


@pytest_asyncio.fixture
async def live_db() -> Any:
    if not TEST_DSN:
        pytest.skip("Set MYPAI_TEST_POSTGRES_DSN to run live_db migration tests")
    db = GatewayDatabase(TEST_DSN, min_size=1, max_size=4)
    try:
        await db.connect()
    except Exception as exc:
        pytest.skip(f"PostgreSQL unavailable: {exc}")

    async def _cleanup() -> None:
        await db.pool.execute("DELETE FROM principal_chat_turns WHERE session_id LIKE 'test:m0-%'")
        await db.pool.execute(
            "DELETE FROM principal_weekly_telemetry_rollups WHERE harness = 'test-m0'"
        )
        await db.pool.execute(
            "DELETE FROM principal_weekly_activity_rollups WHERE iso_week IN ('2020-W01', '2026-W52')"
        )
        await db.pool.execute("DELETE FROM principal_role_tokens WHERE assigned_to = 'test-m0'")

    await _cleanup()
    yield db
    await _cleanup()
    await db.close()


@pytest.mark.live_db
@pytest.mark.asyncio
async def test_live_pg_migration_017_chat_tokens_and_rollups(live_db: GatewayDatabase) -> None:
    """Live Postgres verification of 017_phase21_m0.sql constraints and DB methods."""
    # 1. principal_chat_turns: valid webui / console / signal + kind + ref_entity_id
    t1 = await live_db.insert_chat_turn(
        session_id="test:m0-1",
        source_channel="console",
        role="assistant",
        content="Approved AP-1234",
        kind="action_resolution",
        ref_entity_id="AP-01970000-0000-7000-8000-000000001234",
    )
    turns = await live_db.list_chat_turns(session_id="test:m0-1")
    assert len(turns) == 1
    assert turns[0]["id"] == t1
    assert turns[0]["source_channel"] == "console"
    assert turns[0]["kind"] == "action_resolution"
    assert turns[0]["ref_entity_id"] == "AP-01970000-0000-7000-8000-000000001234"

    # Rejects retired legacy channel names and invalid kinds directly in Postgres
    with pytest.raises(asyncpg.CheckViolationError):
        await live_db.insert_chat_turn(
            session_id="test:m0-1",
            source_channel="terminal",
            role="principal",
            content="invalid legacy channel",
        )
    with pytest.raises(asyncpg.CheckViolationError):
        await live_db.insert_chat_turn(
            session_id="test:m0-1",
            source_channel="webui",
            role="principal",
            content="invalid kind",
            kind="bogus_kind",
        )

    # 2. principal_role_tokens: 6 identities + bridge-only principal_verified CHECK
    bridge_hash = hashlib.sha256(b"test-m0-bridge-secret").hexdigest()
    admin_hash = hashlib.sha256(b"test-m0-admin-secret").hexdigest()
    rec_bridge = await live_db.upsert_role_token(
        token_id="token:desktop-bridge",
        role="desktop-bridge",
        token_sha256=bridge_hash,
        principal_verified=True,
        capabilities=["ui_tickets", "presence", "priv_exec"],
        assigned_to="test-m0",
    )
    assert rec_bridge["principal_verified"] is True
    found = await live_db.lookup_role_token_by_hash(bridge_hash)
    assert found is not None and found["token_id"] == "token:desktop-bridge"
    await live_db.touch_role_token_used("token:desktop-bridge")

    with pytest.raises(asyncpg.CheckViolationError):
        await live_db.upsert_role_token(
            token_id="token:admin",
            role="admin",
            token_sha256=admin_hash,
            principal_verified=True,
            assigned_to="test-m0",
        )

    assert await live_db.revoke_role_token("token:desktop-bridge") is True
    assert await live_db.lookup_role_token_by_hash(bridge_hash) is None

    # 3. Weekly rollups + 104-week pruning + week_span CHECK
    await live_db.upsert_weekly_telemetry_rollup(
        iso_week="2026-W52",
        week_start=dt.date(2026, 12, 21),
        week_end=dt.date(2026, 12, 27),
        lane="local",
        harness="test-m0",
        model="qwen3.8",
        agent="principal-chat",
        turns=12,
        input_tokens=50000,
        cached_input_tokens=40000,
        output_tokens=5000,
    )
    await live_db.upsert_weekly_telemetry_rollup(
        iso_week="2020-W01",
        week_start=dt.date(2019, 12, 30),
        week_end=dt.date(2020, 1, 5),
        lane="local",
        harness="test-m0",
        model="old",
        agent="old",
        turns=1,
    )
    pruned_t = await live_db.prune_weekly_telemetry_rollups(
        cutoff_week_start=weekly_retention_cutoff_date(dt.date(2026, 12, 28))
    )
    assert pruned_t >= 1
    remaining_t = [
        r for r in await live_db.list_weekly_telemetry_rollups() if r["harness"] == "test-m0"
    ]
    assert [r["iso_week"] for r in remaining_t] == ["2026-W52"]

    await live_db.upsert_weekly_activity_rollup(
        iso_week="2026-W52",
        week_start=dt.date(2026, 12, 21),
        week_end=dt.date(2026, 12, 27),
        approvals_created=3,
        approvals_resolved=3,
        chat_turns_webui=8,
        chat_turns_console=2,
        chat_turns_signal=4,
    )
    await live_db.upsert_weekly_activity_rollup(
        iso_week="2020-W01",
        week_start=dt.date(2019, 12, 30),
        week_end=dt.date(2020, 1, 5),
        informs_created=1,
    )
    pruned_a = await live_db.prune_weekly_activity_rollups(
        cutoff_week_start=weekly_retention_cutoff_date(dt.date(2026, 12, 28))
    )
    assert pruned_a >= 1
    remaining_a = [
        r for r in await live_db.list_weekly_activity_rollups() if r["iso_week"] == "2026-W52"
    ]
    assert len(remaining_a) == 1 and remaining_a[0]["chat_turns_console"] == 2
