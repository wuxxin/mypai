"""Unit and live-Postgres tests for Milestone 22 Wave 0 (M0) schema migrations."""

from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
from typing import Any

import asyncpg
import pytest
import pytest_asyncio
from pydantic import ValidationError

from mypai.gateway.board_schemas import serialize_board_card
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.telemetry import (
    ROOT_SESSION_CLASSES,
    TurnTelemetryUpsertRequest,
    serialize_turn_telemetry,
)

TEST_DSN = os.environ.get("MYPAI_TEST_POSTGRES_DSN", "").strip()
REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATION_018 = REPO_ROOT / "src/mypai/gateway/migrations/018_phase22_m0.sql"


def test_migration_018_sql_contains_all_m0_contracts() -> None:
    """Offline structural check on 018_phase22_m0.sql."""
    sql = MIGRATION_018.read_text(encoding="utf-8")

    # 1. Recursive Call-Tree Telemetry (original 4 M22 classes; 019 adds 'gateway')
    assert "root_session_class" in sql
    for cls in ("interactive-terminal", "workflow", "chat", "realtime-audio"):
        assert f"'{cls}'" in sql
    assert "idx_turn_telemetry_parent_started" in sql
    assert "idx_turn_telemetry_roots" in sql
    assert "idx_turn_telemetry_root_class" in sql

    # 2. Durable Signal UX State & board_card message refs
    assert "CREATE TABLE IF NOT EXISTS principal_signal_ux_state" in sql
    for kind in ("'stepper'", "'deny_note'", "'edit_window'", "'pending_notice'"):
        assert kind in sql
    assert "idx_signal_ux_state_kind" in sql
    assert "idx_signal_ux_state_expires" in sql
    assert "'board_card'" in sql
    assert "idx_message_refs_created" in sql

    # 3. Work Board applicability & plan-base tracking
    assert "applicability_json" in sql
    assert "applicability_checked_at" in sql
    assert "plan_base_commit_sha" in sql
    assert "idx_board_cards_applicability_checked" in sql
    assert "'obsolete'" in sql
    assert "'approved_to_ship'" in sql

    # 4. Retention TTL indexes
    assert "idx_inbound_dedup_received_at" in sql
    assert "idx_outbound_dedup_expires" in sql
    assert "idx_informs_expires" in sql


def test_turn_telemetry_root_session_class_schema_validation() -> None:
    """Verify the canonical root session classes validate cleanly and reject unknown values."""
    assert ROOT_SESSION_CLASSES == (
        "interactive-terminal",
        "workflow",
        "chat",
        "realtime-audio",
        "gateway",
    )
    for cls in ROOT_SESSION_CLASSES:
        req = TurnTelemetryUpsertRequest(
            source="principal-chat",
            root_session_class=cls,
        )
        assert req.root_session_class == cls

    with pytest.raises(ValidationError):
        TurnTelemetryUpsertRequest(
            source="principal-chat",
            root_session_class="bogus-class",  # type: ignore[arg-type]
        )

    serialized = serialize_turn_telemetry(
        {
            "call_id": "CL-root-1",
            "source": "principal-chat",
            "status": "done",
            "root_session_class": "chat",
        }
    )
    assert serialized["root_session_class"] == "chat"


def test_board_card_serialization_includes_m22_m0_fields() -> None:
    """Verify serialize_board_card exposes applicability_json, applicability_checked_at, and plan_base_commit_sha."""
    checked_at = dt.datetime(2026, 12, 31, 22, 0, tzinfo=dt.timezone.utc)
    card = serialize_board_card(
        {
            "id": "WK-01970000-0000-7000-8000-000000000022",
            "title": "Verify Still Applicable test card",
            "description": "Body",
            "source": "principal",
            "privacy_scope": "non_private",
            "status": "parked",
            "park_reason": "obsolete",
            "resume_status": "approved_to_ship",
            "plan_base_commit_sha": "70fa23b1306ec89d1ad33e5c9cd1ca62c688abc9",
            "applicability_json": {
                "status": "obsolete",
                "confidence": "high",
                "still_valid_summary": "Already landed in main",
                "evidence_refs": ["70fa23b"],
            },
            "applicability_checked_at": checked_at,
        }
    )
    assert card["park_reason"] == "obsolete"
    assert card["resume_status"] == "approved_to_ship"
    assert card["plan_base_commit_sha"] == "70fa23b1306ec89d1ad33e5c9cd1ca62c688abc9"
    assert card["applicability_json"] == {
        "status": "obsolete",
        "confidence": "high",
        "still_valid_summary": "Already landed in main",
        "evidence_refs": ["70fa23b"],
    }
    assert card["applicability_checked_at"] == checked_at.isoformat()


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
        await db.pool.execute(
            "DELETE FROM principal_turn_telemetry WHERE call_id LIKE 'CL-m22m0-%'"
        )
        await db.pool.execute(
            "DELETE FROM principal_signal_ux_state WHERE state_key LIKE 'test:m22m0:%'"
        )
        await db.pool.execute(
            "DELETE FROM principal_message_refs WHERE target_id LIKE 'WK-m22m0-%'"
        )
        await db.pool.execute("DELETE FROM board_cards WHERE id LIKE 'WK-m22m0-%'")
        await db.pool.execute("DELETE FROM principal_inbound_dedup WHERE sender_id = 'test-m22m0'")
        await db.pool.execute(
            "DELETE FROM principal_outbound_dedup WHERE idempotency_key LIKE 'test:m22m0:%'"
        )
        await db.pool.execute("DELETE FROM principal_informs WHERE id LIKE 'IN-m22m0-%'")

    await _cleanup()
    yield db
    await _cleanup()
    await db.close()


@pytest.mark.live_db
@pytest.mark.asyncio
async def test_live_pg_migration_018_call_tree_signal_ux_board_and_ttl(
    live_db: GatewayDatabase,
) -> None:
    """Live Postgres verification of 018_phase22_m0.sql constraints, recursive CTE, and DB helpers."""
    now = dt.datetime.now(dt.timezone.utc)

    # 1. Recursive Call-Tree Telemetry + root_session_class CHECK
    await live_db.upsert_turn_telemetry(
        call_id="CL-m22m0-root",
        source="principal-chat",
        root_session_class="chat",
        status="done",
        started_at=now - dt.timedelta(seconds=30),
    )
    await live_db.upsert_turn_telemetry(
        call_id="CL-m22m0-child-1",
        parent_call_id="CL-m22m0-root",
        source="session:lifeos-ops",
        status="done",
        started_at=now - dt.timedelta(seconds=20),
    )
    await live_db.upsert_turn_telemetry(
        call_id="CL-m22m0-grandchild-1",
        parent_call_id="CL-m22m0-child-1",
        source="hook:guard",
        status="done",
        started_at=now - dt.timedelta(seconds=10),
    )

    tree = await live_db.get_turn_telemetry_tree("CL-m22m0-root")
    assert [(row["call_id"], row["depth"]) for row in tree] == [
        ("CL-m22m0-root", 0),
        ("CL-m22m0-child-1", 1),
        ("CL-m22m0-grandchild-1", 2),
    ]
    assert tree[0]["root_session_class"] == "chat"

    chat_roots = await live_db.list_turn_telemetry(root_session_class="chat", limit=20)
    assert any(r["call_id"] == "CL-m22m0-root" for r in chat_roots)

    with pytest.raises(asyncpg.CheckViolationError):
        await live_db.upsert_turn_telemetry(
            call_id="CL-m22m0-bad-class",
            source="principal-chat",
            root_session_class="invalid-class",
        )

    # 2. Durable Signal UX State CRUD, expiry filtering, CHECK constraint & board_card message_refs
    active_state = await live_db.upsert_signal_ux_state(
        "test:m22m0:stepper",
        kind="stepper",
        payload={"index": 0, "queue": ["AP-1"]},
        expires_at=now + dt.timedelta(minutes=30),
    )
    assert active_state["kind"] == "stepper"
    fetched = await live_db.get_signal_ux_state("test:m22m0:stepper")
    assert fetched is not None and fetched["payload"]["queue"] == ["AP-1"]

    await live_db.upsert_signal_ux_state(
        "test:m22m0:expired-edit",
        kind="edit_window",
        payload={"sent_ts": 12345},
        expires_at=now - dt.timedelta(seconds=10),
    )
    assert await live_db.get_signal_ux_state("test:m22m0:expired-edit") is None
    assert (
        await live_db.get_signal_ux_state("test:m22m0:expired-edit", include_expired=True)
        is not None
    )
    pruned_ux = await live_db.prune_expired_signal_ux_state()
    assert pruned_ux >= 1

    with pytest.raises(asyncpg.CheckViolationError):
        await live_db.upsert_signal_ux_state(
            "test:m22m0:bad-kind",
            kind="invalid_kind",
            payload={},
        )

    assert await live_db.delete_signal_ux_state("test:m22m0:stepper") is True

    await live_db.save_message_ref(
        channel="messenger",
        external_id="9999999999001",
        target_kind="board_card",
        target_id="WK-m22m0-card",
    )
    ref = await live_db.lookup_message_ref("messenger", "9999999999001")
    assert ref is not None and ref["target_kind"] == "board_card"
    assert await live_db.delete_message_refs("board_card", "WK-m22m0-card") == 1

    # 3. Work Board applicability_json, applicability_checked_at, plan_base_commit_sha, obsolete/approved_to_ship
    created_card = await live_db.create_board_card(
        card_id="WK-m22m0-card",
        title="M22 M0 Board test card",
        description="Initial scope",
        source="principal",
        privacy_scope="non_private",
        stage_routes={
            "intake": {"lane": "LOCAL", "runner": "lifeos-local"},
            "plan": {"lane": "CLOUD", "runner": "agy"},
            "build": {"lane": "CLOUD", "runner": "agy"},
            "verify": {"lane": "CLOUD", "runner": "agy"},
            "ship": {"lane": "LOCAL", "runner": "lifeos-local"},
        },
        status="backlog",
    )
    assert created_card["applicability_json"] is None
    assert created_card["plan_base_commit_sha"] is None

    updated_card = await live_db.update_board_card(
        "WK-m22m0-card",
        {
            "status": "parked",
            "park_reason": "obsolete",
            "resume_status": "approved_to_ship",
            "plan_base_commit_sha": "70fa23b",
            "applicability_json": {"status": "obsolete", "confidence": "high"},
            "applicability_checked_at": now,
        },
    )
    assert updated_card is not None
    assert updated_card["park_reason"] == "obsolete"
    assert updated_card["resume_status"] == "approved_to_ship"
    assert updated_card["plan_base_commit_sha"] == "70fa23b"
    assert updated_card["applicability_json"]["status"] == "obsolete"
    assert updated_card["applicability_checked_at"] is not None

    # 4. Dedup & Informs TTL pruning
    await live_db.pool.execute(
        """
        INSERT INTO principal_inbound_dedup (channel, sender_id, envelope_ts, event_kind, received_at)
        VALUES ('messenger', 'test-m22m0', 1001, 'message', now() - interval '10 days')
        """
    )
    assert await live_db.prune_inbound_dedup(max_age_seconds=7 * 86400) >= 1

    await live_db.pool.execute(
        """
        INSERT INTO principal_outbound_dedup (idempotency_key, channel, sent_ts, expires_at)
        VALUES ('test:m22m0:out', 'messenger', 1002, now() - interval '1 minute')
        """
    )
    assert await live_db.prune_outbound_dedup() >= 1

    await live_db.pool.execute(
        """
        INSERT INTO principal_informs (
            id, source, body, routing_target, routing_reason, delivery_status, expires_at
        )
        VALUES (
            'IN-m22m0-exp', 'test', 'expired inform', 'messenger', 'test', 'delivered',
            now() - interval '1 minute'
        )
        """
    )
    assert await live_db.prune_expired_informs() >= 1
