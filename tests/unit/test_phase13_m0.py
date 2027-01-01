"""Phase 13 M0 foundation regression tests (configs, schemas, 013 migration, FIM routing)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from mypai.gateway.board_schemas import (
    ValidityCalibrationEntry,
    ValidityCalibrationResponse,
    serialize_evidence_pack,
)
from mypai.gateway.config import GatewayConfig, load_gateway_file
from mypai.gateway.schemas import (
    DeviceActionRequest,
    PimSummaryResponse,
    PimUiSnapshotResponse,
    UiSessionResponse,
)
from mypai.inference import router as router_mod

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_canonical_gateway_yml_loads_phase13_sections() -> None:
    file_cfg = load_gateway_file(REPO_ROOT / "config" / "gateway.yml")
    assert file_cfg.ui.dist_dir.name == "web-dist"
    assert file_cfg.pim.enabled is True
    assert file_cfg.pim.reminder_enabled is True
    assert file_cfg.pim.reminder_lead_minutes == 15
    assert file_cfg.pim.stale_after_minutes == 90
    assert file_cfg.pim.in_meeting_quiet_presence is True
    assert file_cfg.voice.enabled is True
    assert file_cfg.voice.auto_pause_mobile_media is True
    assert file_cfg.voice.default_voice == "af_heart"

    gw = GatewayConfig()
    gw.apply_file_config(file_cfg)
    assert gw.pim.reminder_lead_minutes == 15
    assert gw.voice.auto_pause_mobile_media is True


def test_device_action_request_enforces_strict_allowlist_and_payloads() -> None:
    assert DeviceActionRequest(action="ping").action == "ping"
    assert DeviceActionRequest(action="media_pause").action == "media_pause"
    assert (
        DeviceActionRequest(action="share_url", url="https://example.org/test").url
        == "https://example.org/test"
    )
    assert DeviceActionRequest(action="share_text", text="hello").text == "hello"
    assert (
        DeviceActionRequest(action="share_file", attachment_id="AT-123").attachment_id == "AT-123"
    )

    with pytest.raises(ValidationError):
        DeviceActionRequest.model_validate({"action": "exec_shell"})
    with pytest.raises(ValidationError):
        DeviceActionRequest(action="share_url", url="javascript:alert(1)")
    with pytest.raises(ValidationError):
        DeviceActionRequest(action="share_text", text="   ")
    with pytest.raises(ValidationError):
        DeviceActionRequest(action="share_file")


def test_pim_summary_schema_has_zero_pii_fields() -> None:
    summary = PimSummaryResponse(
        configured=True,
        today_event_count=3,
        unread_count=5,
        in_meeting=True,
        next_event_in_minutes=12,
    )
    fields = set(summary.model_dump().keys())
    for forbidden in ("events", "envelopes", "title", "subject", "sender", "calendar", "mail"):
        assert forbidden not in fields

    ui_snap = PimUiSnapshotResponse(configured=True)
    assert "calendar" in ui_snap.model_dump()
    assert "mail" in ui_snap.model_dump()

    session = UiSessionResponse(
        username="mypai",
        csrf_token="tok",
        auth_method="password",
        expires_at="2026-12-22T00:00:00Z",
    )
    assert session.ok is True


def test_013_migration_and_evidence_pack_calibration_schema() -> None:
    sql_path = (
        REPO_ROOT
        / "src"
        / "mypai"
        / "gateway"
        / "migrations"
        / "013_phase13_validity_calibration.sql"
    )
    text = sql_path.read_text(encoding="utf-8")
    assert "principal_outcome" in text
    assert "principal_decided_at" in text
    assert "'shipped'" in text
    assert "'adjusted'" in text

    serialized = serialize_evidence_pack(
        {
            "id": "EP-01950000-0000-7000-8000-000000000001",
            "card_id": "WK-01950000-0000-7000-8000-000000000001",
            "attempt_no": 1,
            "dagu_run_id": "run-1",
            "plan_id": "PL-01950000-0000-7000-8000-000000000001",
            "goal_status": "pass",
            "test_status": "pass",
            "artifact_dir": "/tmp/work",
            "principal_outcome": "shipped",
            "principal_decided_at": "2026-12-21T20:00:00Z",
        }
    )
    assert serialized["principal_outcome"] == "shipped"
    assert serialized["principal_decided_at"] == "2026-12-21T20:00:00Z"

    cal = ValidityCalibrationResponse(
        recent=[
            ValidityCalibrationEntry(
                pack_id="EP-1",
                pack_short_id="EP-01",
                card_id="WK-1",
                card_short_id="WK-01",
                title="Test Card",
                verdict="approve",
                confidence="high",
                principal_outcome="shipped",
            )
        ]
    )
    assert cal.auto_approve_low_risk is False
    assert cal.recent[0].principal_outcome == "shipped"


def test_local_tts_passive_cpu_guardrails_and_fim_routing() -> None:
    manifest = yaml.safe_load((REPO_ROOT / "local-inference.yml").read_text(encoding="utf-8"))
    tts_env = manifest["services"]["local-tts"]["env"]
    assert tts_env["OMP_WAIT_POLICY"] == "PASSIVE"
    assert tts_env["OMP_NUM_THREADS"] == "8"

    fim_svc = manifest["services"]["local-fim"]
    assert fim_svc["enabled"] is False
    assert "20083" in fim_svc["args"]
    assert fim_svc["capabilities"]["hardware"] is True
    assert fim_svc["capabilities"]["ipc_share"] is False

    assert router_mod.resolve_service_from_model_id("qwen2.5-coder-fim", "chat") == "fim"
    assert router_mod.resolve_service_from_model_id("fim", "chat") == "fim"
    assert router_mod.resolve_service_from_model_id("sweep-next-edit-1.5b", "chat") == "fim"
    assert router_mod.resolve_service_from_model_id("mellum-4b", "chat") == "fim"
