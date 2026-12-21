"""Phase 12 M0 contract tests: migration 011, TN- IDs, Attention/ValidityGate configs & schemas."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from mypai.gateway.board_schemas import (
    BoardRequestChangesRequest,
    BoardStageRoutes,
    StageRouteSpec,
    ValidityGateResult,
    default_stage_routes,
    resolve_card_work_root_for_scope,
)
from mypai.gateway.config import GatewayConfig, load_gateway_file
from mypai.gateway.ids import (
    PREFIX_TURN,
    is_valid_entity_id,
    new_turn_id,
    short_handle,
)
from mypai.gateway.schemas import (
    ApprovalPlanResponse,
    AttentionItemResponse,
    AttentionQueueResponse,
    MobilePresenceUpdateRequest,
    SessionSendRequest,
    SessionTurnResponse,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_migration_011_defines_attention_purge_and_hybrid_board() -> None:
    sql_path = (
        REPO_ROOT
        / "src"
        / "mypai"
        / "gateway"
        / "migrations"
        / "011_phase12_attention_and_hybrid_board.sql"
    )
    sql = sql_path.read_text(encoding="utf-8")

    # Attention Contract columns & indexes
    assert "ADD COLUMN IF NOT EXISTS urgency TEXT NOT NULL" in sql
    assert "tool_call_id TEXT" in sql
    assert "parent_tool_call_id TEXT" in sql
    assert "plan_file_path TEXT" in sql
    assert "idx_approvals_attention_open" in sql
    assert "idx_asks_attention_open" in sql

    # Hybrid Work-Board & Validity Gate
    assert "privacy_scope TEXT NOT NULL DEFAULT 'private_required'" in sql
    assert "stage_routes JSONB NOT NULL" in sql
    assert "revision_count INT NOT NULL DEFAULT 0" in sql
    assert "revisions_json JSONB NOT NULL DEFAULT '[]'::jsonb" in sql
    assert "chk_private_local_only" in sql
    assert "ADD COLUMN IF NOT EXISTS validity_json JSONB" in sql


def test_turn_id_prefix_and_short_handle() -> None:
    tid = new_turn_id()
    assert tid.startswith("TN-")
    assert is_valid_entity_id(tid, prefix=PREFIX_TURN)
    assert short_handle(tid).startswith("TN-")


def test_canonical_gateway_yml_phase12_sections() -> None:
    file_cfg = load_gateway_file(REPO_ROOT / "config" / "gateway.yml")

    assert file_cfg.presence.call_hold_suppress_desktop_normal is True
    assert file_cfg.attention.low.interrupt_desktop is False
    assert file_cfg.attention.low.interrupt_messenger is False
    assert file_cfg.attention.normal.interrupt_desktop is True
    assert file_cfg.attention.normal.cc_both is False
    assert file_cfg.attention.urgent.cc_both is True
    assert file_cfg.attention.urgent.bypass_dnd_and_silent is True

    assert file_cfg.chat.summary_model == "nanbeige4.3-3b"

    vg = file_cfg.board.validity_gate
    assert vg.enabled is True
    assert vg.auto_approve_low_risk is False
    assert vg.model == "qwen3.8-flash-next"
    assert vg.reasoning_effort == "medium"
    assert vg.max_tokens >= 1536

    cfg = GatewayConfig()
    cfg.apply_file_config(file_cfg)
    assert cfg.chat_summary_model == "nanbeige4.3-3b"
    assert cfg.attention.rule_for("low").interrupt_desktop is False
    assert cfg.attention.rule_for("urgent").cc_both is True
    assert cfg.board.validity_gate.auto_approve_low_risk is False


def test_hybrid_stage_routes_privacy_invariant_and_roots(tmp_path: Path) -> None:
    local_root = tmp_path / "lifeos-work"
    cloud_root = tmp_path / "cloud-work"

    priv = default_stage_routes("private_required")
    priv.enforce_privacy_scope("private_required")
    for st in ("intake", "plan", "build", "verify", "ship"):
        assert priv.for_stage(st).lane == "LOCAL"  # type: ignore[arg-type]
        assert priv.for_stage(st).runner == "lifeos-local"  # type: ignore[arg-type]

    non_priv = default_stage_routes("non_private")
    non_priv.enforce_privacy_scope("non_private")
    assert non_priv.intake.lane == "LOCAL"
    assert non_priv.plan.lane == "CLOUD" and non_priv.plan.runner == "agy"
    assert non_priv.build.lane == "CLOUD"
    assert non_priv.verify.lane == "CLOUD"
    assert non_priv.ship.lane == "LOCAL"

    # private_required MUST reject any CLOUD stage
    bad_priv = BoardStageRoutes(
        plan=StageRouteSpec(lane="CLOUD", runner="agy"),
    )
    with pytest.raises(ValueError, match="private_required"):
        bad_priv.enforce_privacy_scope("private_required")

    assert (
        resolve_card_work_root_for_scope(
            "private_required", "WK-1234", local_work_root=local_root, cloud_work_root=cloud_root
        )
        == local_root.resolve() / "WK-1234"
    )
    assert (
        resolve_card_work_root_for_scope(
            "non_private", "WK-1234", local_work_root=local_root, cloud_work_root=cloud_root
        )
        == cloud_root.resolve() / "WK-1234"
    )


def test_phase12_shared_request_and_response_schemas() -> None:
    rev = BoardRequestChangesRequest(kind="extend", feedback="Add CLI flag", skip_replan=True)
    assert rev.kind == "extend" and rev.skip_replan is True

    vg_res = ValidityGateResult(
        verdict="approve",
        confidence="high",
        reasoning="All checks clean.",
        checks=["tests", "confinement"],
        model="qwen3.8-flash-next",
        duration_ms=1200,
    )
    assert vg_res.shadow_mode is True and vg_res.auto_approved is False

    mob = MobilePresenceUpdateRequest(
        available=True,
        connected_count=1,
        lan_reachable=True,
        device_name="Phone",
        battery_level=72,
        battery_charging=False,
        phone_call_active=True,
        call_state="talking",
    )
    assert mob.phone_call_active is True

    with pytest.raises(ValidationError):
        MobilePresenceUpdateRequest(battery_level=150)

    send = SessionSendRequest(message="Check calendar", sender="1234/antigravity-bridge")
    assert send.sender == "1234/antigravity-bridge"

    turn = SessionTurnResponse(
        turn_id=new_turn_id(),
        session="lifeos-ops",
        status="running",
        started_at="2026-12-21T19:00:00Z",
    )
    assert turn.status == "running"

    queue = AttentionQueueResponse(
        count=1,
        urgent_count=1,
        normal_count=0,
        low_count=0,
        items=[
            AttentionItemResponse(
                id="AP-1",
                short_id="AP-1",
                kind="approval",
                urgency="urgent",
                title="Deploy upgrade",
                plan_file_path="/home/user/agent-shared/plan.md",
            )
        ],
    )
    assert queue.items[0].plan_file_path == "/home/user/agent-shared/plan.md"

    plan = ApprovalPlanResponse(
        id="AP-1",
        short_id="AP-1",
        plan_file_path="/home/user/agent-shared/plan.md",
        content="# Plan",
    )
    assert plan.truncated is False
