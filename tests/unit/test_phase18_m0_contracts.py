"""Hermetic M0 contract tests for Phase 18 legacy purge, migration 016, and shared schemas."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from mypai import ids
from mypai.gateway import card_renderer
from mypai.gateway.config import GatewayConfig, load_gateway_file
from mypai.gateway.schemas import DesktopDismissedRequest, RoutingModeUpdateRequest
from mypai.gateway.telemetry import TurnTelemetryUpsertRequest, serialize_turn_telemetry

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_phase18_m0_legacy_mood_and_status_pad_artifacts_deleted() -> None:
    retired_paths = (
        REPO_ROOT / "src" / "mypai" / "gateway" / "mood.py",
        REPO_ROOT / "src" / "mypai" / "gateway" / "mood_db.py",
        REPO_ROOT / "src" / "mypai" / "gateway" / "mood_schemas.py",
        REPO_ROOT / "src" / "mypai" / "gateway" / "mood_signal.py",
        REPO_ROOT / "src" / "mypai" / "gateway" / "routes" / "mood.py",
        REPO_ROOT / "src" / "mypai" / "gateway" / "status_pad.py",
        REPO_ROOT / "bin" / "principal-mood",
        REPO_ROOT / "config" / "workflows" / "dags" / "morning-review.yaml",
        REPO_ROOT / "config" / "workflows" / "dags" / "daily-digest.yaml",
        REPO_ROOT / "web" / "src" / "components" / "MoodView.svelte",
        REPO_ROOT / "web" / "tests" / "mood.test.ts",
        REPO_ROOT / "tests" / "test_mood_engine.py",
        REPO_ROOT / "tests" / "test_mood_routes.py",
        REPO_ROOT / "tests" / "test_mood_schemas.py",
        REPO_ROOT / "tests" / "test_mood_signal.py",
    )
    for path in retired_paths:
        assert not path.exists(), f"Retired Phase 16/StatusPad artifact still exists: {path}"

    # LifeOS State.ts overlay stays untouched for Phase 19 (Bio)-Feedback
    assert (REPO_ROOT / "src" / "omp-lifeos-overlay" / "LIFEOS" / "TOOLS" / "State.ts").is_file()

    # render_status_pad_png deleted; preview card & link-preview renderers preserved
    assert not hasattr(card_renderer, "render_status_pad_png")
    assert callable(card_renderer.render_ui_surface_png)
    assert callable(card_renderer.render_link_preview_png)

    # MR prefix removed from entity IDs
    assert "MR" not in ids.VALID_PREFIXES
    assert not hasattr(ids, "new_mood_review_id")


def test_phase18_m0_migration_016_and_replay_sequence() -> None:
    mig_dir = REPO_ROOT / "src" / "mypai" / "gateway" / "migrations"
    # 014 stays intact so 001 -> 016 replays cleanly on fresh DBs
    assert (mig_dir / "014_phase16_mood_reviews.sql").is_file()

    mig_016 = mig_dir / "016_phase18_telemetry_and_mood_purge.sql"
    assert mig_016.is_file()
    sql = mig_016.read_text(encoding="utf-8")

    assert "DROP TABLE IF EXISTS mood_reviews CASCADE;" in sql
    for col in (
        "title TEXT",
        "harness_call TEXT",
        "session_size_bytes BIGINT",
        "cost_usd DOUBLE PRECISION",
        "resolved_model TEXT",
    ):
        assert f"ADD COLUMN IF NOT EXISTS {col}" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_turn_telemetry_finished" in sql
    assert "CREATE INDEX IF NOT EXISTS idx_turn_telemetry_session" in sql


def test_phase18_m0_shared_routing_mode_and_telemetry_schemas() -> None:
    file_cfg = load_gateway_file(REPO_ROOT / "config" / "gateway.yml")
    assert file_cfg.presence.routing_mode == "auto"
    assert not hasattr(file_cfg.presence, "status_pad_enabled")
    assert not hasattr(file_cfg, "mood")

    gw_cfg = GatewayConfig()
    gw_cfg.apply_file_config(file_cfg)
    assert gw_cfg.presence.routing_mode == "auto"
    assert not hasattr(gw_cfg, "mood")

    for mode in ("auto", "desktop", "mobile", "dnd"):
        req = RoutingModeUpdateRequest.model_validate({"mode": mode})
        assert req.mode == mode
    with pytest.raises(ValidationError):
        RoutingModeUpdateRequest.model_validate({"mode": "invalid"})

    with pytest.raises(ValidationError):
        DesktopDismissedRequest.model_validate({"request_id": "status_pad", "kind": "status_pad"})

    turn_req = TurnTelemetryUpsertRequest.model_validate(
        {
            "source": "session:principal-chat",
            "caller_type": "session",
            "title": "Plan Phase 18",
            "harness_call": "omp rpc",
            "session_size_bytes": 48120,
            "cost_usd": 0.0142,
            "resolved_model": "qwen3-35b-a3b",
            "status": "done",
            "input_tokens": 1200,
            "output_tokens": 350,
        }
    )
    assert turn_req.caller_type == "session"
    assert turn_req.title == "Plan Phase 18"
    assert turn_req.harness_call == "omp rpc"
    assert turn_req.session_size_bytes == 48120
    assert turn_req.cost_usd == pytest.approx(0.0142)
    assert turn_req.resolved_model == "qwen3-35b-a3b"

    serialized = serialize_turn_telemetry({"call_id": "CL-01960000-0000-7000-8000-000000000001"})
    for key in ("title", "harness_call", "session_size_bytes", "cost_usd", "resolved_model"):
        assert key in serialized
        assert serialized[key] is None
