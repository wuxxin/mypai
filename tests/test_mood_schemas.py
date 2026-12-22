"""Hermetic M0 tests for Phase 16 mood IDs, config, migration SQL, and Pydantic wire schemas."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from mypai.gateway.config import GatewayConfig, MoodConfig, load_gateway_file
from mypai.gateway.ids import (
    PREFIX_MOOD_REVIEW,
    is_valid_entity_id,
    new_mood_review_id,
    resolve_handle,
    short_handle,
    split_entity_id,
)
from mypai.gateway.mood_schemas import (
    ALL_MOOD_DIMENSIONS,
    EVENING_DIMENSIONS,
    MORNING_DIMENSIONS,
    MoodPatchRequest,
    MoodTriggerResponse,
    dimensions_for_kind,
    habits_for_kind,
    validate_answer_value,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_mood_review_entity_id_contract() -> None:
    review_id = new_mood_review_id()
    assert review_id.startswith("MR-")
    assert is_valid_entity_id(review_id, prefix=PREFIX_MOOD_REVIEW)
    assert not is_valid_entity_id(review_id, prefix="IN")
    prefix, body = split_entity_id(review_id)
    assert prefix == "MR"
    assert len(body) == 36
    handle = short_handle(review_id)
    assert handle.startswith("MR-")
    resolved, matches = resolve_handle(handle, [review_id], prefix=PREFIX_MOOD_REVIEW)
    assert resolved == review_id
    assert matches == [review_id]


def test_gateway_yml_loads_mood_config() -> None:
    file_cfg = load_gateway_file(REPO_ROOT / "config" / "gateway.yml")
    assert isinstance(file_cfg.mood, MoodConfig)
    assert file_cfg.mood.enabled is True
    assert file_cfg.mood.review_ttl_hours == 12
    assert file_cfg.mood.signal_notify_on_trigger is True
    assert file_cfg.mood.protocol_path.name == "MoodProtocol.md"
    assert file_cfg.mood.state_tool_path.name == "State.ts"

    gw_cfg = GatewayConfig()
    gw_cfg.apply_file_config(file_cfg)
    assert gw_cfg.mood == file_cfg.mood


def test_migration_014_contains_expected_schema_and_indexes() -> None:
    sql_path = (
        REPO_ROOT / "src" / "mypai" / "gateway" / "migrations" / "014_phase16_mood_reviews.sql"
    )
    sql = sql_path.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS mood_reviews" in sql
    assert "CHECK (kind IN ('evening', 'morning'))" in sql
    assert "CHECK (status IN ('active', 'completed', 'cancelled', 'expired'))" in sql
    assert "uq_mood_reviews_active_kind" in sql
    assert "ON mood_reviews (kind)" in sql
    assert "WHERE status = 'active'" in sql
    assert "idx_mood_reviews_signal_poll_ts" in sql


def test_canonical_dimension_and_habit_rosters() -> None:
    assert EVENING_DIMENSIONS == (
        "E",
        "MT",
        "FK",
        "PR",
        "M",
        "UR",
        "TP",
        "AN",
        "AU",
        "SE",
        "ST",
        "SZ",
    )
    assert MORNING_DIMENSIONS == ("SC", "E")
    assert len(ALL_MOOD_DIMENSIONS) == 13
    assert dimensions_for_kind("evening") == EVENING_DIMENSIONS
    assert dimensions_for_kind("morning") == MORNING_DIMENSIONS
    assert habits_for_kind("evening") == ("K", "W", "A")
    assert habits_for_kind("morning") == ("A",)


@pytest.mark.parametrize(
    "raw,expected",
    [
        (-3, -3),
        (-1, -1),
        (1, 1),
        (3, 3),
        ("+2", 2),
        ("-2", -2),
        ("skip", "skip"),
        ("SKIP", "skip"),
        (None, None),
        ("", None),
    ],
)
def test_validate_answer_value_accepts_signed_and_skip(raw: object, expected: object) -> None:
    assert validate_answer_value(raw) == expected


@pytest.mark.parametrize("bad", [0, "0", "+0", "-0", 4, -4, True, False, "neutral", 1.5])
def test_validate_answer_value_rejects_zero_and_invalid(bad: object) -> None:
    with pytest.raises(ValueError):
        validate_answer_value(bad)


def test_mood_patch_request_validation_and_normalization() -> None:
    req = MoodPatchRequest.model_validate(
        {
            "answers": {"e": "+2", "mt": -1, "fk": "skip", "pr": None},
            "notes": {"mt": "  pushed task\x00  ", "e": "   "},
            "session_note": "  calm evening\x00 ",
            "habits": ["k", "W", "k", "a"],
        }
    )
    assert req.answers == {"E": 2, "MT": -1, "FK": "skip", "PR": None}
    assert req.notes == {"MT": "pushed task", "E": None}
    assert req.session_note == "calm evening"
    assert req.habits == ["K", "W", "A"]

    with pytest.raises(ValidationError):
        MoodPatchRequest.model_validate({"answers": {"E": 0}})

    with pytest.raises(ValidationError):
        MoodPatchRequest.model_validate({"answers": {"ZZ": 2}})

    with pytest.raises(ValidationError):
        MoodPatchRequest.model_validate({"habits": ["X"]})


def test_mood_trigger_response_contains_only_non_pii_fields() -> None:
    resp = MoodTriggerResponse(
        id=new_mood_review_id(),
        kind="evening",
        status="active",
        journal_day="2026-12-22",
        created=True,
        signal_sent=True,
    )
    assert set(resp.model_dump().keys()) == {
        "ok",
        "id",
        "kind",
        "status",
        "journal_day",
        "created",
        "signal_sent",
    }
