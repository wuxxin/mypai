"""Unit tests for Phase 8 M1 Core foundation (ids, schemas, config, attachments, migration 008)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from mypai.gateway.attachments import (
    AttachmentStore,
    is_inline_safe_mime,
    sanitize_attachment_filename,
)
from mypai.gateway.config import GatewayConfig, load_gateway_file
from mypai.gateway.ids import (
    format_ambiguous_handle_error,
    is_valid_entity_id,
    new_approval_id,
    new_ask_id,
    new_attachment_id,
    new_inform_id,
    resolve_handle,
    short_handle,
    short_suffix,
)
from mypai.gateway.schemas import (
    ApprovalCreateRequest,
    AskAnswerRequest,
    AskCreateRequest,
    ChatTurnCreateRequest,
    InformCreateRequest,
    RoutingModeUpdateRequest,
    SessionSendRequest,
)


def test_uuidv7_ids_and_handle_resolution() -> None:
    in_id = new_inform_id()
    ak_id = new_ask_id()
    ap_id = new_approval_id()
    at_id = new_attachment_id()

    assert is_valid_entity_id(in_id, prefix="IN")
    assert is_valid_entity_id(ak_id, prefix="AK")
    assert is_valid_entity_id(ap_id, prefix="AP")
    assert is_valid_entity_id(at_id, prefix="AT")
    assert not is_valid_entity_id(in_id, prefix="AP")
    assert short_handle(in_id) == f"IN-{in_id[-4:]}"
    assert short_suffix(ap_id, chars=6) == ap_id[-6:]

    c1 = "AP-01945a2b-1111-7aaa-8bbb-00000011affe"
    c2 = "AP-01945a2b-2222-7aaa-8bbb-00000022affe"
    c3 = "IN-01945a2b-3333-7aaa-8bbb-000000339c2d"

    # Unique match via bare suffix, prefixed short handle, and full ID
    assert resolve_handle("9c2d", [c1, c2, c3])[0] == c3
    assert resolve_handle("IN-9c2d", [c1, c2, c3])[0] == c3
    assert resolve_handle(c1, [c1, c2, c3])[0] == c1

    # Collision on trailing 4 hex fails closed and asks for 6 chars
    resolved, matches = resolve_handle("affe", [c1, c2, c3], prefix="AP")
    assert resolved is None
    assert matches == [c1, c2]
    err = format_ambiguous_handle_error("affe", matches)
    assert "6 trailing hex" in err
    assert "AP-11affe" in err
    assert "AP-22affe" in err

    # Disambiguated with 6 trailing hex chars
    assert resolve_handle("AP-22affe", [c1, c2, c3], prefix="AP")[0] == c2
    # Prefix mismatch returns no match
    assert resolve_handle("IN-22affe", [c1, c2, c3])[0] is None


def test_canonical_gateway_yml_loads_phase8_config() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    file_cfg = load_gateway_file(repo_root / "config" / "gateway.yml")

    assert file_cfg.presence.messenger_sticky_ttl_seconds == 1800
    assert file_cfg.presence.routing_mode == "auto"
    assert file_cfg.presence.messenger_silent_hours.enabled is False
    assert file_cfg.presence.messenger_burst_dnd.active is False
    assert file_cfg.routing.work_complete_enabled is True
    assert not hasattr(file_cfg.routing, "flush_individual_cap")
    assert not hasattr(file_cfg.routing, "default_approval_max_parked_seconds")
    assert not hasattr(file_cfg.routing, "default_high_risk_max_parked_seconds")
    assert not hasattr(file_cfg.presence, "desktop_return_debounce_seconds")
    assert file_cfg.signal.ask_cleanup == "remote_delete"
    assert file_cfg.signal.inform_read_action == "edit"
    assert file_cfg.chat.restart_context_hours == 24

    cfg = GatewayConfig()
    cfg.apply_file_config(file_cfg)
    assert cfg.chat.restart_context_hours == 24
    assert not hasattr(cfg, "approval_default_ttl_seconds")


def test_inform_and_unified_schemas_validation() -> None:
    req = InformCreateRequest(
        body="Morning briefing ready",
        title="Daily Digest",
        fields=[("Items", "5"), ("Priority", "High")],
        tier="work_complete",
        interaction_mode="confirm",
        follow_up={"type": "session", "session": "principal-chat", "prompt": "Expand digest"},  # type: ignore[arg-type]
        target_channel="auto",
        unread_timeout_seconds=600,
        on_unread_timeout="escalate_messenger",
    )
    assert req.fields == [("Items", "5"), ("Priority", "High")]
    assert req.follow_up is not None and req.follow_up.type == "session"

    # Dict fields normalize to ordered tuple list
    req_dict_fields = InformCreateRequest(body="hi", fields={"a": "1"})  # type: ignore[arg-type]
    assert req_dict_fields.fields == [("a", "1")]

    # Empty inform fails validation
    with pytest.raises(ValidationError):
        InformCreateRequest(body="   ")

    # reactions mode requires reaction_actions
    with pytest.raises(ValidationError):
        InformCreateRequest(body="pick", interaction_mode="reactions")

    # callback unread timeout requires both timeout and action
    with pytest.raises(ValidationError):
        InformCreateRequest(
            body="check",
            on_unread_timeout="callback",
            unread_timeout_seconds=60,
        )

    # SSRF guard on InformCallbackAction
    with pytest.raises(ValidationError):
        InformCreateRequest(
            body="bad cb",
            interaction_mode="reactions",
            reaction_actions={
                "👍": {"type": "callback", "callback_url": "https://evil.example/hook"}  # type: ignore[dict-item]
            },
        )

    ask = AskCreateRequest(question="Continue?", urgency="normal", target_channel="desktop")
    assert ask.target_channel == "desktop"
    assert ask.urgency == "normal"

    appr = ApprovalCreateRequest(
        title="Deploy",
        summary="Deploy service",
        risk="high",
        urgency="urgent",
        target_channel="messenger",
        tool_call_id="tc-1",
        parent_tool_call_id="tc-0",
        plan_file_path="/tmp/omp-1/plan.md",
    )
    assert appr.urgency == "urgent"
    assert appr.tool_call_id == "tc-1"
    assert appr.parent_tool_call_id == "tc-0"
    assert appr.plan_file_path == "/tmp/omp-1/plan.md"

    ans = AskAnswerRequest(form_answers={"k": "v"})
    assert ans.form_answers == {"k": "v"}

    send = SessionSendRequest(message="hello", timeout_seconds=45)
    assert send.timeout_seconds == 45

    with pytest.raises(ValidationError):
        ChatTurnCreateRequest(text="  ")
    turn = ChatTurnCreateRequest(text="hi", source_channel="terminal")  # type: ignore[arg-type]
    assert turn.source_channel == "webui"
    turn_drop = ChatTurnCreateRequest(text="hi", source_channel="gnome-webview")
    assert turn_drop.source_channel == "gnome-webview"

    for valid_mode in ("auto", "desktop", "mobile", "dnd"):
        rm = RoutingModeUpdateRequest.model_validate({"mode": valid_mode})
        assert rm.mode == valid_mode
    with pytest.raises(ValidationError):
        RoutingModeUpdateRequest.model_validate({"mode": "invalid"})


@pytest.mark.asyncio
async def test_attachment_store_local_bytes_and_mime_policy(tmp_path: Path) -> None:
    cfg = GatewayConfig(
        attachments_dir=tmp_path / "attachments",
        inbox_dir=tmp_path / "inbox",
        max_attachment_bytes=1024,
    )
    store = AttachmentStore(cfg, db=None)

    rec = await store.store_bytes(
        b"\x89PNG\r\n\x1a\nfake",
        owner_kind="inform",
        owner_id="IN-01945a2b-1111-7aaa-8bbb-00000011affe",
        source_channel="api",
        filename="../weird/chart.png",
        mime_type="image/png",
    )
    assert is_valid_entity_id(rec.id, prefix="AT")
    assert rec.filename == "chart.png"
    assert store.read_bytes(rec) == b"\x89PNG\r\n\x1a\nfake"
    assert rec.to_dict()["inline"] is True

    # Enforce size cap
    with pytest.raises(ValueError, match="max_attachment_bytes"):
        await store.store_bytes(
            b"x" * 2048,
            owner_kind="upload",
            owner_id=None,
            source_channel="ui",
            filename="big.bin",
        )

    # SVG is not inline-safe (defense in depth)
    assert is_inline_safe_mime("image/png") is True
    assert is_inline_safe_mime("audio/ogg") is True
    assert is_inline_safe_mime("video/mp4") is True
    assert is_inline_safe_mime("image/svg+xml") is False
    assert is_inline_safe_mime("text/html") is False
    assert sanitize_attachment_filename("../../etc/passwd", "text/plain") == "passwd"

    # Path traversal rejected
    with pytest.raises(ValueError, match="escapes root"):
        store.resolve_disk_path("../../etc/passwd")


def test_migration_008_contains_required_tables_and_columns() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    sql = (
        repo_root / "src" / "mypai" / "gateway" / "migrations" / "008_phase8_unified_io.sql"
    ).read_text(encoding="utf-8")
    for token in (
        "CREATE TABLE IF NOT EXISTS principal_informs",
        "CREATE TABLE IF NOT EXISTS principal_attachments",
        "CREATE TABLE IF NOT EXISTS principal_message_refs",
        "CREATE TABLE IF NOT EXISTS principal_gateway_state",
        "DROP TABLE principal_deferred_notifications",
        "DROP TABLE principal_conversation_seeds",
        "DROP TABLE IF EXISTS principal_pending_attachments",
        "DROP SEQUENCE IF EXISTS principal_approval_seq",
        "RENAME COLUMN channel TO source_channel",
        "idx_informs_unread_timeout",
        "idx_approvals_parked_expires",
        "idx_asks_parked_expires",
    ):
        assert token in sql
