"""Unit and live-Postgres tests for Milestone 23 Wave 0 (M0) schema migrations & structural refactors."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

import asyncpg
import pytest
import pytest_asyncio

from mypai.gateway.db import GatewayDatabase
from mypai.gateway.routes import (
    build_ui_board_routes,
    build_ui_host_routes,
    build_ui_routes,
    build_ui_sessions_routes,
    build_ui_shell_routes,
)
from mypai.gateway.telemetry import ROOT_SESSION_CLASSES, TurnTelemetryUpsertRequest

TEST_DSN = os.environ.get("MYPAI_TEST_POSTGRES_DSN", "").strip()
REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATION_019 = REPO_ROOT / "src/mypai/gateway/migrations/019_phase23_m0.sql"


def test_migration_019_sql_contains_all_m0_contracts() -> None:
    """Offline structural check on 019_phase23_m0.sql."""
    sql = MIGRATION_019.read_text(encoding="utf-8")

    # 1. Surface taxonomy rename: gnome-webview -> console
    assert "('webui', 'console', 'signal')" in sql
    assert "chat_turns_gnome_webview TO chat_turns_console" in sql

    # 2. DecisionEngine kind rename: dagu_hitl -> workflow_human_gate
    assert "('approval', 'ask', 'workflow_human_gate', 'board_triage')" in sql

    # 3. 8-Token Cryptographic Local-vs-Cloud Split
    assert "cloud_restricted BOOLEAN NOT NULL DEFAULT FALSE" in sql
    for tok in (
        "'token:admin'",
        "'token:admin-cloud'",
        "'token:coordinator'",
        "'token:peer'",
        "'token:peer-cloud'",
        "'token:limited'",
        "'token:dagu-internal'",
        "'token:desktop-bridge'",
    ):
        assert tok in sql
    assert "principal_role_tokens_cloud_restricted_check" in sql

    # 4. First-class mypai-gateway Roster entity
    for cls in ROOT_SESSION_CLASSES:
        assert f"'{cls}'" in sql
    assert "'gateway'" in sql

    # 5. Gateway Sole PIM Vault audit & cache metadata tables
    assert "CREATE TABLE IF NOT EXISTS pim_audit_log" in sql
    assert "CREATE TABLE IF NOT EXISTS pim_cache_state" in sql
    assert "idx_pim_audit_log_created" in sql
    assert "idx_pim_cache_state_kind" in sql


def test_gateway_root_session_class_and_split_ui_routes_and_thin_principal_wrappers() -> None:
    """Verify M23 Wave 0 structural refactors offline."""
    # 1. 'gateway' root_session_class validates cleanly
    assert "gateway" in ROOT_SESSION_CLASSES
    req = TurnTelemetryUpsertRequest(source="mypai-gateway", root_session_class="gateway")
    assert req.root_session_class == "gateway"

    # 2. Monolithic routes/ui.py deleted & replaced by 4 focused ui_* modules
    routes_dir = REPO_ROOT / "src" / "mypai" / "gateway" / "routes"
    assert not (routes_dir / "ui.py").exists()
    for mod_name in ("ui_shell.py", "ui_board.py", "ui_sessions.py", "ui_host.py"):
        assert (routes_dir / mod_name).is_file()
    assert callable(build_ui_shell_routes)
    assert callable(build_ui_board_routes)
    assert callable(build_ui_sessions_routes)
    assert callable(build_ui_host_routes)
    assert callable(build_ui_routes)

    # 3. Unified bin/mypai launcher replaces fragmented principal-*/board-stage/local-pim/lifeos-* scripts
    assert (REPO_ROOT / "src" / "mypai" / "cli" / "principal_io.py").is_file()
    assert (REPO_ROOT / "src" / "mypai" / "cli" / "mypai_cli.py").is_file()
    mypai_cli_text = (REPO_ROOT / "bin" / "mypai").read_text(encoding="utf-8")
    assert len(mypai_cli_text) < 1200
    assert "mypai.cli.mypai_cli" in mypai_cli_text
    for retired_cli in (
        "principal-inform",
        "principal-ask",
        "principal-approval",
        "board-stage",
        "lifeos-signal-harvest",
        "lifeos-state-prune",
        "local-pim",
        "sherpa-stt-ctl",
        "kokoro-ctl",
    ):
        assert not (REPO_ROOT / "bin" / retired_cli).exists(), (
            f"Retired bin/{retired_cli} must not exist"
        )
    assert (REPO_ROOT / "bin" / "local-stt").is_file()
    assert (REPO_ROOT / "bin" / "local-tts").is_file()

    # 4. Legacy top-level directories & retired files deleted cleanly
    for retired in ("web", "workflows", "desktop", "tools", "types", ".zshrc"):
        assert not (REPO_ROOT / retired).exists(), f"Retired path {retired} must not exist"
    assert not (REPO_ROOT / "bin" / "mypai-dropdown").exists()
    assert (REPO_ROOT / "bin" / "mypai-console").is_file()
    assert not (REPO_ROOT / "config" / "zed" / "settings.fim.json").exists()
    assert (REPO_ROOT / "config" / "zed" / "settings.example.json").is_file()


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
            "DELETE FROM principal_turn_telemetry WHERE call_id LIKE 'CL-m23m0-%'"
        )
        await db.pool.execute("DELETE FROM principal_role_tokens WHERE assigned_to = 'test-m23m0'")
        await db.pool.execute("DELETE FROM pim_audit_log WHERE id LIKE 'PIM-m23m0-%'")
        await db.pool.execute("DELETE FROM pim_cache_state WHERE cache_key LIKE 'test:m23m0:%'")

    await _cleanup()
    yield db
    await _cleanup()
    await db.close()


@pytest.mark.live_db
@pytest.mark.asyncio
async def test_live_pg_migration_019_tokens_gateway_class_and_pim_tables(
    live_db: GatewayDatabase,
) -> None:
    """Live Postgres verification of 019_phase23_m0.sql constraints and tables."""
    # 1. 8-token cloud_restricted invariant
    cloud_hash = hashlib.sha256(b"test-m23m0-admin-cloud").hexdigest()
    rec = await live_db.upsert_role_token(
        token_id="token:admin-cloud",
        role="admin-cloud",
        token_sha256=cloud_hash,
        principal_verified=False,
        cloud_restricted=True,
        capabilities=["board"],
        assigned_to="test-m23m0",
    )
    assert rec["cloud_restricted"] is True

    with pytest.raises(asyncpg.CheckViolationError):
        await live_db.upsert_role_token(
            token_id="token:peer-cloud",
            role="peer-cloud",
            token_sha256=hashlib.sha256(b"test-m23m0-bad-peer-cloud").hexdigest(),
            principal_verified=False,
            cloud_restricted=False,
            assigned_to="test-m23m0",
        )

    # 2. root_session_class = 'gateway'
    await live_db.upsert_turn_telemetry(
        call_id="CL-m23m0-gw-1",
        source="mypai-gateway",
        root_session_class="gateway",
        status="done",
    )
    gw_rows = await live_db.list_turn_telemetry(root_session_class="gateway", limit=10)
    assert any(r["call_id"] == "CL-m23m0-gw-1" for r in gw_rows)

    # 3. pim_audit_log & pim_cache_state tables
    await live_db.pool.execute(
        """
        INSERT INTO pim_audit_log (id, token_id, role, caller_source, action, account, status)
        VALUES ('PIM-m23m0-1', 'token:peer', 'peer', 'session:lifeos-ops', 'mail_list', 'personal', 'ok')
        """
    )
    await live_db.pool.execute(
        """
        INSERT INTO pim_cache_state (cache_key, kind, account, item_count, status)
        VALUES ('test:m23m0:mail', 'mail', 'personal', 12, 'ok')
        """
    )
    with pytest.raises(asyncpg.CheckViolationError):
        await live_db.pool.execute(
            """
            INSERT INTO pim_audit_log (id, token_id, role, action, status)
            VALUES ('PIM-m23m0-bad', 'token:peer', 'peer', 'mail_send_forbidden', 'ok')
            """
        )
