"""Unit tests for Phase 19 M0 foundations: FB- IDs, feedback_queue, CLI, config & schemas."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from mypai.feedback_queue import (
    MAX_IMAGE_BYTES,
    PNG_MAGIC,
    FeedbackAnnotation,
    FeedbackItem,
    FeedbackQueue,
    contains_private_path_cue,
    default_feedback_dir,
    main,
    validate_png_bytes,
)
from mypai.gateway.config import (
    BioFeedbackConfig,
    DecisionPolicyRule,
    GatewayConfig,
    load_gateway_file,
)
from mypai.gateway.ids import new_feedback_id as gateway_new_feedback_id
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
from mypai.ids import (
    PREFIX_FEEDBACK,
    is_valid_entity_id,
    new_feedback_id,
    short_handle,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
MINIMAL_PNG = (
    PNG_MAGIC + b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
)


def test_feedback_id_prefix_and_gateway_reexport() -> None:
    fb_id = new_feedback_id()
    assert fb_id.startswith("FB-")
    assert is_valid_entity_id(fb_id, prefix=PREFIX_FEEDBACK)
    assert not is_valid_entity_id(fb_id, prefix="IN")
    assert short_handle(fb_id).startswith("FB-")

    gw_fb_id = gateway_new_feedback_id()
    assert gw_fb_id.startswith("FB-")
    assert is_valid_entity_id(gw_fb_id, prefix="FB")


def test_default_feedback_dir_env_override(tmp_path: Path) -> None:
    override = tmp_path / "custom-feedback"
    resolved = default_feedback_dir(env={"MYPAI_FEEDBACK_DIR": str(override)})
    assert resolved == override


def test_feedback_queue_atomic_crud_permissions_and_png(tmp_path: Path) -> None:
    q_dir = tmp_path / "ui-feedback"
    queue = FeedbackQueue(q_dir)

    item = queue.add_item(
        title="  Tighten   KPI card spacing  ",
        note="Give 12px horizontal gap on 1280px",
        source="gtk4",
        surface="webui",
        route="#/sessions",
        theme="dark",
        image_bytes=MINIMAL_PNG,
    )
    assert item.id.startswith("FB-")
    assert item.title == "Tighten KPI card spacing"
    assert item.status == "open"
    assert item.image_path == f"images/{item.id}.png"

    # Verify strict 0700 / 0600 permissions
    assert stat.S_IMODE(os.stat(q_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(q_dir / "images").st_mode) == 0o700
    assert stat.S_IMODE(os.stat(queue.items_path).st_mode) == 0o600
    img_path = queue.resolve_image_path(item)
    assert img_path is not None
    assert img_path.read_bytes() == MINIMAL_PNG
    assert stat.S_IMODE(os.stat(img_path).st_mode) == 0o600

    # Annotate by short handle
    ann = [
        FeedbackAnnotation(kind="rect", x=0.1, y=0.2, w=0.5, h=0.3, label="KPI row"),
        FeedbackAnnotation(kind="arrow", x=0.6, y=0.2, w=-0.1, h=0.05, label="Toggle"),
    ]
    updated = queue.annotate_item(
        short_handle(item.id),
        annotations=ann,
        status="sent",
        note="Updated note",
    )
    assert updated.status == "sent"
    assert updated.note == "Updated note"
    assert len(updated.annotations) == 2

    assert len(queue.list_items()) == 1
    assert len(queue.list_items(status="open")) == 0
    assert len(queue.list_items(status="sent")) == 1

    # Clear resolved removes sent items and deletes their PNGs
    removed = queue.clear_items(status="resolved")
    assert removed == [item.id]
    assert queue.list_items() == []
    assert not img_path.exists()


def test_feedback_queue_rejects_traversal_symlinks_and_bad_png(tmp_path: Path) -> None:
    q_dir = tmp_path / "ui-feedback"
    outside = tmp_path / "secret.png"
    outside.write_bytes(MINIMAL_PNG)

    queue = FeedbackQueue(q_dir)
    with pytest.raises(ValueError, match="valid PNG"):
        validate_png_bytes(b"not-a-png")
    with pytest.raises(ValueError, match="max size"):
        validate_png_bytes(PNG_MAGIC + b"x" * MAX_IMAGE_BYTES)

    with pytest.raises(ValidationError):
        FeedbackItem(title="Bad path", image_path="../secret.png")
    with pytest.raises(ValidationError):
        FeedbackItem(title="Abs path", image_path="/etc/passwd")
    with pytest.raises(ValidationError):
        FeedbackAnnotation(kind="rect", x=0.1, y=0.1, w=-0.2, h=0.2)

    # Symlink placed inside images/ escaping queue root must be rejected
    item = queue.add_item(title="Symlink test", image_bytes=MINIMAL_PNG)
    img_target = q_dir / f"images/{item.id}.png"
    img_target.unlink()
    img_target.symlink_to(outside)
    with pytest.raises(ValueError, match="escapes"):
        queue.resolve_image_path(item)


def test_feedback_cli_subcommands_and_promote(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    q_dir = tmp_path / "cli-feedback"
    png_file = tmp_path / "capture.png"
    png_file.write_bytes(MINIMAL_PNG)

    # add
    rc = main(
        [
            "--dir",
            str(q_dir),
            "add",
            "--title",
            "Polish Bio-Feedback contrast",
            "--note",
            "Increase border opacity in light mode",
            "--source",
            "gtk4",
            "--surface",
            "webui",
            "--route",
            "#/bio",
            "--theme",
            "light",
            "--image",
            str(png_file),
            "--json",
        ]
    )
    assert rc == 0
    added = json.loads(capsys.readouterr().out)
    fb_id = added["id"]
    assert fb_id.startswith("FB-")
    assert added["image_path"] == f"images/{fb_id}.png"

    # list
    rc = main(["--dir", str(q_dir), "list", "--status", "open", "--json"])
    assert rc == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed) == 1
    assert listed[0]["id"] == fb_id

    # annotate
    rc = main(
        [
            "--dir",
            str(q_dir),
            "annotate",
            short_handle(fb_id),
            "--annotations-json",
            json.dumps([{"kind": "rect", "x": 0.2, "y": 0.3, "w": 0.4, "h": 0.1, "label": "Ramp"}]),
            "--json",
        ]
    )
    assert rc == 0
    annotated = json.loads(capsys.readouterr().out)
    assert len(annotated["annotations"]) == 1

    # promote --dry-run
    rc = main(["--dir", str(q_dir), "promote", fb_id, "--dry-run", "--json"])
    assert rc == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["result"]["dry_run"] is True
    assert dry["result"]["payload"]["privacy_scope"] == "non_private"
    assert dry["result"]["payload"]["lane"] == "ideas"

    # promote live (mocked HTTP POST)
    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.json.return_value = {"card": {"id": "WK-019b8a1c-0000-7000-8000-000000000001"}}
    mock_client = MagicMock()
    mock_client.__enter__.return_value.post.return_value = mock_resp

    with patch("mypai.feedback_queue.httpx.Client", return_value=mock_client):
        rc = main(
            [
                "--dir",
                str(q_dir),
                "promote",
                fb_id,
                "--gateway-url",
                "http://127.0.0.1:22085",
                "--json",
            ]
        )
    assert rc == 0
    promoted = json.loads(capsys.readouterr().out)
    assert promoted["item"]["status"] == "promoted"
    assert promoted["item"]["board_card_id"] == "WK-019b8a1c-0000-7000-8000-000000000001"

    # clear resolved
    rc = main(["--dir", str(q_dir), "clear", "--status", "resolved", "--json"])
    assert rc == 0
    cleared = json.loads(capsys.readouterr().out)
    assert cleared["count"] == 1
    assert cleared["removed"] == [fb_id]


def test_private_path_cue_guard_blocks_store_and_promote(tmp_path: Path) -> None:
    for marker in (
        "Check ~/agent-private/lifeos/USER/STATE",
        "Read USER/profile.md",
        "Inspect MEMORY/notes.md",
        "Check PIM/calendar.ics",
        "Inspect $LIFEOS_DIR/TOOLS",
        "Read MoodProtocol.md here",
    ):
        assert contains_private_path_cue(marker), marker
    assert not contains_private_path_cue("Align 24h/7d/30d buttons on #/sessions")

    queue = FeedbackQueue(tmp_path / "ui-feedback")
    # 1. Centrally blocked on add_item (title, note, route, annotation label)
    with pytest.raises(ValueError, match="private LifeOS path"):
        queue.add_item(title="Leaky wish", note="Read MoodProtocol.md here")
    with pytest.raises(ValueError, match="private LifeOS path"):
        queue.add_item(title="Clean title", route="/USER/STATE/log.jsonl")

    # 2. Centrally blocked on annotate_item
    clean = queue.add_item(title="Clean wish", note="Fix button padding")
    with pytest.raises(ValueError, match="private LifeOS path"):
        queue.annotate_item(clean.id, note="Check MEMORY/notes.md")

    # 3. Defense-in-depth: tampered items.json entry is still blocked on promote_item
    raw = json.loads(queue.items_path.read_text(encoding="utf-8"))
    raw["items"][0]["note"] = "Read MoodProtocol.md here"
    queue.items_path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="private LifeOS path"):
        queue.promote_item(clean.id, dry_run=True)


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

    # Validate when_presence including "mobile" and invalid day_start rejection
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

    # Shared Phase 19 Pydantic schemas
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

    # Prompt SSOT skeletons exist and are non-empty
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
