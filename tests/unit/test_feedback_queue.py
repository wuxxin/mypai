"""Unit tests confirming retirement of FB-* flat-file Wish Queue into Work Board ideas (WK-*) & shared schemas."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError

from mypai.gateway.board import BoardService
from mypai.gateway.config import (
    BioFeedbackConfig,
    DecisionPolicyRule,
    GatewayConfig,
    load_gateway_file,
)
from mypai.gateway.events import UiEventBus
from mypai.gateway.schemas import (
    BioFeedbackMindDimension,
    BioFeedbackSummaryResponse,
    BioFeedbackUiSnapshotResponse,
    BoardDedupProposal,
    TelemetrySummaryResponse,
    TelemetryUsageBucket,
    VoiceNoteIngestRequest,
    VoiceNoteIngestResponse,
)
from mypai.gateway.slash_commands import SlashCommandEnv, execute_slash_command
from mypai.privacy import contains_private_path_cue
from tests.unit.test_board import InMemoryBoardDb

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_legacy_feedback_queue_module_and_cli_are_deleted() -> None:
    """Milestone 23: parallel FB-* wish queue binary and module are permanently retired."""
    assert not (REPO_ROOT / "bin" / "mypai-feedback").exists()
    assert not (REPO_ROOT / "src" / "mypai" / "feedback_queue.py").exists()
    assert importlib.util.find_spec("mypai.feedback_queue") is None


def test_private_path_cue_guard_from_canonical_privacy_ssot() -> None:
    for marker in (
        "Check ~/agent-private/lifeos/USER/STATE",
        "Read USER/profile.md",
        "Inspect MEMORY/notes.md",
        "Check PIM/calendar.ics",
        "Inspect $LIFEOS_DIR/TOOLS",
        "Read MoodProtocol.md here",
    ):
        assert contains_private_path_cue(marker), marker
    assert contains_private_path_cue("Align 24h/7d/30d buttons on #/sessions") is None


@pytest.mark.asyncio
async def test_slash_wish_files_non_private_work_board_idea_and_blocks_private_cues() -> None:
    cfg = GatewayConfig()
    db = InMemoryBoardDb()
    bus = UiEventBus()
    board = BoardService(cfg, db, event_bus=bus)

    env = SlashCommandEnv(
        config=cfg,
        db=cast(Any, db),
        approvals=None,
        board=board,
        event_bus=bus,
        surface="ui",
        source_channel="webui",
        principal_verified=True,
    )

    # Private LifeOS cues are strictly refused
    refused = await execute_slash_command(env, "/wish Leak ~/agent-private/lifeos/USER/STATE")
    assert refused is not None and refused.ok is False
    assert await board.list_cards() == []

    # Clean UI wish creates a non_private Work Board ideas card (WK-*)
    res = await execute_slash_command(env, "/wish Tighten Board sidebar spacing")
    assert res is not None and res.ok is True
    card_id = str(res.data["card_id"])
    assert card_id.startswith("WK-")
    assert res.data["source"] == "ui_wish"

    card = await board.get_card(card_id)
    assert card["status"] == "ideas"
    assert card["privacy_scope"] == "non_private"
    assert card["title"] == "Tighten Board sidebar spacing"
    assert card["metadata"]["origin"] == "ui_wish"
    assert card["metadata"]["source"] == "ui_wish"
    assert card["metadata"]["surface"] == "webui"


def test_gateway_config_and_phase19_schemas_and_prompts() -> None:
    file_cfg = load_gateway_file(REPO_ROOT / "config" / "gateway.yml")
    assert file_cfg.telemetry.retention_days == 30
    assert file_cfg.biofeedback.enabled is True
    assert file_cfg.biofeedback.day_start == "05:00"
    assert file_cfg.voice_notes.enabled is True
    assert file_cfg.voice_notes.auto_file_min_confidence == "high"
    assert file_cfg.voice_notes.signal_explicit_cue_only is True
    assert file_cfg.voice_notes.default_board_privacy == "private_required"

    gw_cfg = GatewayConfig()
    gw_cfg.apply_file_config(file_cfg)
    assert gw_cfg.telemetry.retention_days == 30
    assert gw_cfg.biofeedback.day_start == "05:00"
    assert gw_cfg.voice_notes.signal_explicit_cue_only is True

    rule = DecisionPolicyRule(
        kind="approval",
        origin_type="terminal_escalate",
        risk_levels=["low", "normal"],
        when_presence=["afk", "dnd", "mobile"],
        mode="delegate",
        judge="policy-judge",
    )
    assert rule.when_presence == ["afk", "dnd", "mobile"]
    with pytest.raises(ValidationError):
        BioFeedbackConfig(day_start="25:99")

    vn_req = VoiceNoteIngestRequest(
        transcript="Add to work board: polish sidebar", source="desktop"
    )
    assert vn_req.source == "desktop"
    with pytest.raises(ValidationError):
        VoiceNoteIngestRequest(source="desktop")

    vn_resp = VoiceNoteIngestResponse(
        route="board",
        confidence="high",
        auto_filed=True,
        title="Polish sidebar",
        cleaned_body="Polish sidebar",
    )
    assert vn_resp.auto_filed is True

    with pytest.raises(ValidationError):
        BioFeedbackMindDimension(key="mood", label="Mood", code="MO", value=0)

    bio_summary = BioFeedbackSummaryResponse(available=True, stale_dimensions_count=1)
    assert bio_summary.stale_dimensions_count == 1
    bio_snap = BioFeedbackUiSnapshotResponse(available=True, day_start="05:00")
    assert bio_snap.day_start == "05:00"

    bucket = TelemetryUsageBucket(
        key="agy",
        label="Antigravity",
        level="harness",
        lane="cloud",
        turns=12,
        input_tokens=1000,
        cached_input_tokens=500,
        output_tokens=200,
        total_tokens=1700,
        cost_usd=0.12,
    )
    tel_sum = TelemetrySummaryResponse(range="7d", retention_days=30, turns=12, buckets=[bucket])
    assert tel_sum.buckets[0].level == "harness"

    dedup = BoardDedupProposal(
        source_id="WK-a",
        target_id="WK-b",
        similarity=0.91,
        confidence="high",
        recommended_target_id="WK-b",
        reason="Both describe collapsible Work Board lanes.",
    )
    assert dedup.is_duplicate is True

    prompts_dir = REPO_ROOT / "omp" / "agent" / "prompts"
    for name in (
        "voice-note-router.md",
        "morning-brief.md",
        "evening-review.md",
        "board-dedup.md",
    ):
        path = prompts_dir / name
        assert path.is_file(), f"Missing prompt skeleton: {path}"
        assert path.read_text(encoding="utf-8").strip(), f"Empty prompt skeleton: {path}"
