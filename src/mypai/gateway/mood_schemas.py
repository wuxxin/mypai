"""Shared wire schemas, canonical roster constants, and Signal adapter protocol for Mood Review.

Landed in Phase 16 M0 so parallel Wave 1 tracks (Engine/Routes, Signal Wizard, WebUI,
and native GTK4 mypai-attention) compile against a single locked contract.
"""

from __future__ import annotations

from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field, field_validator

MoodReviewKind = Literal["evening", "morning"]
MoodReviewStatus = Literal["active", "completed", "cancelled", "expired"]
MoodHabitCode = Literal["K", "W", "A"]
MoodAnswerValue = Literal[-3, -2, -1, 1, 2, 3, "skip"]

VALID_SIGNED_RATINGS: tuple[int, ...] = (-3, -2, -1, 1, 2, 3)
_SIGNED_RATING_MAP: dict[int, MoodAnswerValue] = {-3: -3, -2: -2, -1: -1, 1: 1, 2: 2, 3: 3}
VALID_HABIT_CODES: tuple[MoodHabitCode, ...] = ("K", "W", "A")
_HABIT_CODE_MAP: dict[str, MoodHabitCode] = {"K": "K", "W": "W", "A": "A"}

EVENING_BLOCKS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("block_1", "Energy & Drive", ("E", "MT", "FK", "PR")),
    ("block_2", "Mood & Calm", ("M", "UR", "TP", "AN")),
    ("block_3", "Outlook & Social", ("AU", "SE", "ST", "SZ")),
)

MORNING_BLOCKS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("morning", "Morning Check-In", ("SC", "E")),
)

EVENING_DIMENSIONS: tuple[str, ...] = tuple(
    code for _, _, codes in EVENING_BLOCKS for code in codes
)
MORNING_DIMENSIONS: tuple[str, ...] = tuple(
    code for _, _, codes in MORNING_BLOCKS for code in codes
)
ALL_MOOD_DIMENSIONS: frozenset[str] = frozenset(EVENING_DIMENSIONS) | frozenset(MORNING_DIMENSIONS)

EVENING_HABITS: tuple[MoodHabitCode, ...] = ("K", "W", "A")
MORNING_HABITS: tuple[MoodHabitCode, ...] = ("A",)


def dimensions_for_kind(kind: MoodReviewKind) -> tuple[str, ...]:
    """Return ordered canonical dimension codes for a review kind."""
    return EVENING_DIMENSIONS if kind == "evening" else MORNING_DIMENSIONS


def habits_for_kind(kind: MoodReviewKind) -> tuple[MoodHabitCode, ...]:
    """Return ordered canonical freshness habit codes for a review kind."""
    return EVENING_HABITS if kind == "evening" else MORNING_HABITS


def validate_answer_value(value: Any) -> MoodAnswerValue | None:
    """Validate a single signed mood rating (-3..-1, +1..+3), 'skip', or None (clear).

    Zero is strictly refused by the MoodProtocol signed scale.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("Rating must be an integer in {-3,-2,-1,1,2,3}, 'skip', or null")
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned == "" or cleaned == "clear":
            return None
        if cleaned == "skip":
            return "skip"
        try:
            numeric = int(cleaned)
        except ValueError as exc:
            raise ValueError(
                f"Invalid rating {value!r}: expected -3..-1, +1..+3, 'skip', or null"
            ) from exc
    elif isinstance(value, int):
        numeric = value
    else:
        raise ValueError(f"Invalid rating type {type(value).__name__}")

    if numeric == 0:
        raise ValueError("Rating 0 is forbidden; choose -3..-1, +1..+3, or 'skip'")
    resolved = _SIGNED_RATING_MAP.get(numeric)
    if resolved is None:
        raise ValueError(f"Rating {numeric} out of range; allowed values are -3..-1 and +1..+3")
    return resolved


class MoodDimensionSpec(BaseModel):
    """Metadata for a single mood dimension (runtime-parsed from MoodProtocol.md or State.ts fallback)."""

    code: str
    name: str
    label: str
    question: str
    neg_anchor: str
    pos_anchor: str


class MoodBlockSpec(BaseModel):
    """Named group of mood dimensions rendered together."""

    id: str
    title: str
    dimensions: list[MoodDimensionSpec] = Field(default_factory=list)


class MoodHabitSpec(BaseModel):
    """Freshness habit toggle metadata."""

    code: MoodHabitCode
    name: str
    label: str


class MoodProtocolKindSpec(BaseModel):
    """Protocol layout for one review kind (evening or morning)."""

    kind: MoodReviewKind
    title: str
    blocks: list[MoodBlockSpec] = Field(default_factory=list)
    habits: list[MoodHabitSpec] = Field(default_factory=list)


class MoodProtocolSpec(BaseModel):
    """Complete runtime mood protocol metadata returned to authenticated Principal surfaces."""

    source: Literal["protocol_file", "builtin_fallback"] = "builtin_fallback"
    scale: list[int] = Field(default_factory=lambda: list(VALID_SIGNED_RATINGS))
    evening: MoodProtocolKindSpec
    morning: MoodProtocolKindSpec


class MoodReviewResponse(BaseModel):
    """Serialized mood_reviews row returned by /ui/mood/* and bridge-only /v1/mood/*."""

    id: str
    short_id: str = ""
    kind: MoodReviewKind
    status: MoodReviewStatus
    journal_day: str
    answers: dict[str, MoodAnswerValue] = Field(default_factory=dict)
    notes: dict[str, str] = Field(default_factory=dict)
    session_note: str = ""
    habits: list[MoodHabitCode] = Field(default_factory=list)
    answered_count: int = 0
    total_dimensions: int = 0
    signal_poll_ts: int | None = None
    signal_header_ts: int | None = None
    signal_step: str | None = None
    recap_markdown: str = ""
    mood_md_row: str = ""
    source: str = "manual"
    created_at: str
    updated_at: str
    completed_at: str | None = None
    expires_at: str


class MoodHistoryEntry(BaseModel):
    """Compact read-only journal row parsed from `State.ts mood-md`."""

    day: str
    markdown_row: str
    values: dict[str, int] = Field(default_factory=dict)


class MoodStateResponse(BaseModel):
    """Full authenticated Mood Review snapshot for WebUI (/ui/mood) and GTK4 (/v1/mood)."""

    enabled: bool = True
    state_tool_available: bool = False
    protocol_loaded: bool = False
    protocol: MoodProtocolSpec
    active_reviews: dict[str, MoodReviewResponse] = Field(default_factory=dict)
    recent_reviews: list[MoodReviewResponse] = Field(default_factory=list)
    mood_md_header: str = ""
    mood_md_rule: str = ""
    recent_history: list[MoodHistoryEntry] = Field(default_factory=list)


class MoodStartRequest(BaseModel):
    """Request body for POST /ui/mood/reviews and bridge-only POST /v1/mood/reviews."""

    kind: MoodReviewKind = "evening"
    notify_signal: bool = False
    recap_markdown: str = ""
    source: str = "ui"


class MoodTriggerRequest(BaseModel):
    """Trigger-only request body for POST /v1/mood/reviews/trigger (e.g. Dagu evening-review.yaml)."""

    kind: MoodReviewKind = "evening"
    source: str = "dagu:evening-review"
    recap_markdown: str = ""
    notify_signal: bool | None = None


class MoodTriggerResponse(BaseModel):
    """Strictly non-PII receipt returned by trigger-only POST /v1/mood/reviews/trigger."""

    ok: bool = True
    id: str
    kind: MoodReviewKind
    status: MoodReviewStatus
    journal_day: str
    created: bool = True
    signal_sent: bool = False


class MoodPatchRequest(BaseModel):
    """Partial draft update accepted by PATCH /ui/mood/reviews/{id} and bridge-only PATCH /v1/mood/reviews/{id}."""

    answers: dict[str, MoodAnswerValue | None] | None = None
    notes: dict[str, str | None] | None = None
    session_note: str | None = None
    habits: list[MoodHabitCode] | None = None

    @field_validator("answers", mode="before")
    @classmethod
    def _validate_answers(cls, v: Any) -> dict[str, MoodAnswerValue | None] | None:
        if v is None:
            return None
        if not isinstance(v, dict):
            raise ValueError("answers must be an object mapping dimension code to rating")
        cleaned: dict[str, MoodAnswerValue | None] = {}
        for raw_code, raw_val in v.items():
            code = str(raw_code).strip().upper()
            if code not in ALL_MOOD_DIMENSIONS:
                raise ValueError(f"Unknown mood dimension code {raw_code!r}")
            cleaned[code] = validate_answer_value(raw_val)
        return cleaned

    @field_validator("notes", mode="before")
    @classmethod
    def _validate_notes(cls, v: Any) -> dict[str, str | None] | None:
        if v is None:
            return None
        if not isinstance(v, dict):
            raise ValueError("notes must be an object mapping dimension code to text")
        cleaned: dict[str, str | None] = {}
        for raw_code, raw_note in v.items():
            code = str(raw_code).strip().upper()
            if code not in ALL_MOOD_DIMENSIONS:
                raise ValueError(f"Unknown mood dimension code {raw_code!r}")
            if raw_note is None:
                cleaned[code] = None
            else:
                text = str(raw_note).replace("\x00", "").strip()
                cleaned[code] = text or None
        return cleaned

    @field_validator("session_note", mode="before")
    @classmethod
    def _validate_session_note(cls, v: Any) -> str | None:
        if v is None:
            return None
        return str(v).replace("\x00", "").strip()

    @field_validator("habits", mode="before")
    @classmethod
    def _validate_habits(cls, v: Any) -> list[MoodHabitCode] | None:
        if v is None:
            return None
        if not isinstance(v, list):
            raise ValueError("habits must be a list of habit codes (K, W, A)")
        seen: set[str] = set()
        out: list[MoodHabitCode] = []
        for item in v:
            code = str(item).strip().upper()
            habit = _HABIT_CODE_MAP.get(code)
            if habit is None:
                raise ValueError(f"Unknown mood habit code {item!r}; allowed: K, W, A")
            if habit not in seen:
                seen.add(habit)
                out.append(habit)
        return out


class MoodSubmitResponse(BaseModel):
    """Response returned after atomic State.ts commit on POST /{ui,v1}/mood/reviews/{id}/submit."""

    ok: bool = True
    review: MoodReviewResponse
    mood_md_header: str = ""
    mood_md_rule: str = ""
    mood_md_row: str = ""
    logged_dims: list[str] = Field(default_factory=list)
    skipped_dims: list[str] = Field(default_factory=list)
    reset_habits: list[MoodHabitCode] = Field(default_factory=list)
    signal_cleaned: bool = False


class MoodCancelResponse(BaseModel):
    """Response returned on POST /{ui,v1}/mood/reviews/{id}/cancel."""

    ok: bool = True
    id: str
    kind: MoodReviewKind
    status: Literal["cancelled"] = "cancelled"
    signal_cleaned: bool = False


class MoodOverviewSummary(BaseModel):
    """Strictly non-PII summary exposed inside GET /v1/overview and /ui/overview."""

    enabled: bool = True
    active_count: int = 0
    active_kinds: list[MoodReviewKind] = Field(default_factory=list)


@runtime_checkable
class MoodSignalAdapter(Protocol):
    """Interface between MoodReviewEngine (T1) and MoodSignalWizard (T2).

    Decouples T1 and T2 so both Wave 1 tracks implement and test independently.
    """

    async def send_or_advance_poll(
        self,
        review: MoodReviewResponse,
        *,
        send_recap: bool = False,
    ) -> tuple[int | None, str | None, int | None]:
        """Post the next unanswered Signal poll; returns (poll_ts, step, header_ts)."""
        ...

    async def cleanup_review_poll(self, review: MoodReviewResponse) -> bool:
        """Delete (fallback terminate) any open Signal poll associated with *review*."""
        ...

    async def notify_completion(self, result: MoodSubmitResponse) -> None:
        """Send the minimalist completion reply (mood-md row + summary) when completed via Signal."""
        ...
