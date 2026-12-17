"""Shared schemas, constants, lane/runner invariants, and serialization for the Principal Work Board."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import BaseModel, Field, field_validator, model_validator

from mypai.gateway.ids import short_handle

BoardLane = Literal["LOCAL", "CLOUD"]
BoardRunner = Literal["lifeos-local", "omp-cloud", "agy"]
BoardSource = Literal["lifeos", "principal"]
BoardRiskLevel = Literal["low", "high"]
BoardStatus = Literal[
    "ideas",
    "backlog",
    "planning",
    "planned",
    "building",
    "verifying",
    "review",
    "approved_to_ship",
    "shipping",
    "done",
    "parked",
]
BoardParkReason = Literal["someday", "blocked", "paused-in-review"]
BoardResumeStatus = Literal["ideas", "backlog", "planned", "review"]
BoardStage = Literal["intake", "plan", "build", "verify", "ship"]
GoalStatus = Literal["pass", "partial", "fail"]
TestStatus = Literal["pass", "fail", "none"]
CriterionVerdict = Literal["PASS", "FAIL", "UNVERIFIED"]

DEFAULT_RUNNER_BY_LANE: dict[BoardLane, BoardRunner] = {
    "LOCAL": "lifeos-local",
    "CLOUD": "agy",
}

ALLOWED_RUNNERS_BY_LANE: dict[BoardLane, frozenset[str]] = {
    "LOCAL": frozenset({"lifeos-local"}),
    "CLOUD": frozenset({"omp-cloud", "agy"}),
}

STAGE_EXPECTED_STATUS: dict[BoardStage, BoardStatus] = {
    "intake": "ideas",
    "plan": "planning",
    "build": "building",
    "verify": "verifying",
    "ship": "shipping",
}

STAGE_NEXT_STATUS: dict[BoardStage, BoardStatus] = {
    "intake": "ideas",
    "plan": "planned",
    "build": "verifying",
    "verify": "review",
    "ship": "done",
}

STAGE_DAG_BY_LANE: dict[tuple[BoardStage, BoardLane], str] = {
    ("intake", "LOCAL"): "intake-local",
    ("plan", "LOCAL"): "plan-local",
    ("plan", "CLOUD"): "plan-cloud",
    ("build", "LOCAL"): "build-local",
    ("build", "CLOUD"): "build-cloud",
    ("verify", "LOCAL"): "verify-local",
    ("verify", "CLOUD"): "verify-cloud",
    ("ship", "LOCAL"): "ship-serial",
    ("ship", "CLOUD"): "ship-serial",
}

STAGE_QUEUE_BY_DAG: dict[str, str] = {
    "intake-local": "intake-local",
    "plan-local": "exec-local",
    "build-local": "exec-local",
    "verify-local": "exec-local",
    "plan-cloud": "plan-cloud",
    "build-cloud": "build-cloud",
    "verify-cloud": "verify-cloud",
    "ship-serial": "ship-serial",
}

ACTIVE_COLUMNS: tuple[str, ...] = (
    "ideas",
    "backlog",
    "planning",
    "building",
    "review",
    "done",
)


def validate_lane_runner(lane: BoardLane, runner: str | None) -> BoardRunner:
    """Resolve and strictly enforce the (lane, runner) invariant matching chk_runner_lane."""
    resolved = (runner or DEFAULT_RUNNER_BY_LANE[lane]).strip()
    if resolved not in ALLOWED_RUNNERS_BY_LANE[lane]:
        allowed = ", ".join(sorted(ALLOWED_RUNNERS_BY_LANE[lane]))
        raise ValueError(
            f"Runner {resolved!r} is incompatible with lane {lane!r} (allowed: {allowed})"
        )
    return cast(BoardRunner, resolved)


def resolve_card_work_root(
    lane: BoardLane,
    card_id: str,
    *,
    local_work_root: Path,
    cloud_work_root: Path,
) -> Path:
    """Resolve the kernel-isolated artifact & worktree directory for a card."""
    clean_id = card_id.strip()
    if not clean_id or "/" in clean_id or "\\" in clean_id or ".." in clean_id:
        raise ValueError(f"Invalid card_id for work root: {card_id!r}")
    base = local_work_root if lane == "LOCAL" else cloud_work_root
    return base.expanduser().resolve() / clean_id


class BoardCardCreateRequest(BaseModel):
    """Payload for POST /v1/board/cards."""

    title: str = Field(min_length=1, max_length=240)
    description: str = Field(min_length=1, max_length=20000)
    source: BoardSource = "principal"
    lane: BoardLane = "LOCAL"
    runner: BoardRunner | None = None
    status: Literal["ideas", "backlog"] = "ideas"
    priority: int = Field(default=100, ge=0, le=10000)
    risk_level: BoardRiskLevel = "low"
    repo_path: str | None = Field(default=None, max_length=1024)
    idempotency_key: str | None = Field(default=None, max_length=256)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("title", "description")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be blank")
        return cleaned

    @field_validator("repo_path", "idempotency_key", mode="before")
    @classmethod
    def _strip_optional(cls, value: Any) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None

    @model_validator(mode="after")
    def _check_lane_runner(self) -> BoardCardCreateRequest:
        self.runner = validate_lane_runner(self.lane, self.runner)
        return self


class BoardCardPatchRequest(BaseModel):
    """Payload for PATCH /v1/board/cards/{id}."""

    title: str | None = Field(default=None, min_length=1, max_length=240)
    description: str | None = Field(default=None, min_length=1, max_length=20000)
    priority: int | None = Field(default=None, ge=0, le=10000)
    risk_level: BoardRiskLevel | None = None
    repo_path: str | None = Field(default=None, max_length=1024)
    metadata: dict[str, Any] | None = None


class BoardPromoteRequest(BaseModel):
    """Payload for POST /v1/board/cards/{id}/promote (ideas -> backlog)."""

    lane: BoardLane | None = None
    runner: BoardRunner | None = None
    priority: int | None = Field(default=None, ge=0, le=10000)
    confirm_downgrade: bool = False


class BoardRequestChangesRequest(BaseModel):
    """Payload for POST /v1/board/cards/{id}/request-changes."""

    feedback: str = Field(min_length=1, max_length=10000)

    @field_validator("feedback")
    @classmethod
    def _strip_feedback(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("feedback must not be blank")
        return cleaned


class BoardParkRequest(BaseModel):
    """Payload for POST /v1/board/cards/{id}/park."""

    reason: BoardParkReason = "someday"
    note: str | None = Field(default=None, max_length=2000)


class BoardLaneChangeRequest(BaseModel):
    """Payload for POST /v1/board/cards/{id}/lane."""

    lane: BoardLane
    runner: BoardRunner | None = None
    confirm_downgrade: bool = False

    @model_validator(mode="after")
    def _check_lane_runner(self) -> BoardLaneChangeRequest:
        self.runner = validate_lane_runner(self.lane, self.runner)
        return self


class BoardReorderRequest(BaseModel):
    """Payload for POST /v1/board/reorder."""

    ordered_ids: list[str] = Field(min_length=1, max_length=200)


class BoardAuthorizeStageRequest(BaseModel):
    """Payload for POST /internal/board/cards/{id}/authorize-stage."""

    stage: BoardStage
    lane: BoardLane
    dagu_run_id: str = Field(min_length=1, max_length=256)
    token: str | None = Field(default=None, max_length=256)


class GoalCriterionResult(BaseModel):
    """One acceptance-criterion verification row in goal-evidence.json."""

    criterion: str
    verdict: CriterionVerdict
    evidence: str = ""


class GoalEvidencePayload(BaseModel):
    """Structured goal verification verdict emitted by Step 2 fresh-context verifier."""

    goal_status: GoalStatus
    summary: str = ""
    criteria: list[GoalCriterionResult] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class TestCommandResult(BaseModel):
    """One deterministic check executed in Step 1 verification."""

    command: str
    exit_code: int
    duration_ms: int | None = None
    output_excerpt: str = ""


class TestEvidencePayload(BaseModel):
    """Deterministic verification output emitted by Step 1."""

    test_status: TestStatus
    commands: list[TestCommandResult] = Field(default_factory=list)
    files_changed: int = 0
    insertions: int = 0
    deletions: int = 0
    diff_html_path: str | None = None
    patch_path: str | None = None


class BoardStageCompleteRequest(BaseModel):
    """Payload for POST /internal/board/cards/{id}/stage-complete."""

    stage: BoardStage
    lane: BoardLane
    dagu_run_id: str = Field(min_length=1, max_length=256)
    outcome: Literal["ok", "fail"]
    artifacts: dict[str, Any] = Field(default_factory=dict)
    error: str | None = Field(default=None, max_length=4000)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def serialize_board_card(row: dict[str, Any]) -> dict[str, Any]:
    """Serialize a board_cards DB row to a JSON-safe API dict with short handles."""
    card_id = str(row["id"])
    plan_id = row.get("plan_id")
    evidence_id = row.get("latest_evidence_id")
    approval_id = row.get("approval_id")
    return {
        "id": card_id,
        "short_id": short_handle(card_id),
        "idempotency_key": row.get("idempotency_key"),
        "title": row["title"],
        "description": row["description"],
        "source": row["source"],
        "lane": row["lane"],
        "runner": row["runner"],
        "status": row["status"],
        "park_reason": row.get("park_reason"),
        "resume_status": row.get("resume_status"),
        "priority": int(row.get("priority", 100)),
        "risk_level": row.get("risk_level", "low"),
        "repo_path": row.get("repo_path"),
        "plan_id": plan_id,
        "plan_short_id": short_handle(plan_id) if plan_id else None,
        "plan_approved": bool(row.get("plan_approved", False)),
        "needs_plan_approval": row["status"] == "planned" and not bool(row.get("plan_approved")),
        "worktree_path": row.get("worktree_path"),
        "branch_name": row.get("branch_name"),
        "base_commit_sha": row.get("base_commit_sha"),
        "build_commit_sha": row.get("build_commit_sha"),
        "latest_evidence_id": evidence_id,
        "latest_evidence_short_id": short_handle(evidence_id) if evidence_id else None,
        "approval_id": approval_id,
        "approval_short_id": short_handle(approval_id) if approval_id else None,
        "active_dagu_run_id": row.get("active_dagu_run_id"),
        "active_dagu_dag": row.get("active_dagu_dag"),
        "attempt_count": int(row.get("attempt_count", 0)),
        "last_error": row.get("last_error"),
        "metadata": dict(row.get("metadata") or {}),
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
    }


def serialize_evidence_pack(row: dict[str, Any]) -> dict[str, Any]:
    """Serialize a board_evidence_packs DB row to a JSON-safe API dict."""
    pack_id = str(row["id"])
    return {
        "id": pack_id,
        "short_id": short_handle(pack_id),
        "card_id": str(row["card_id"]),
        "card_short_id": short_handle(str(row["card_id"])),
        "attempt_no": int(row["attempt_no"]),
        "dagu_run_id": str(row["dagu_run_id"]),
        "plan_id": str(row["plan_id"]),
        "plan_short_id": short_handle(str(row["plan_id"])),
        "build_commit_sha": row.get("build_commit_sha"),
        "goal_status": row["goal_status"],
        "test_status": row["test_status"],
        "artifact_dir": str(row["artifact_dir"]),
        "summary_json": dict(row.get("summary_json") or {}),
        "ui_surface": row.get("ui_surface"),
        "created_at": _iso(row.get("created_at")),
    }


def serialize_board_event(row: dict[str, Any]) -> dict[str, Any]:
    """Serialize a board_events DB row to a JSON-safe API dict."""
    return {
        "id": int(row["id"]),
        "card_id": str(row["card_id"]),
        "actor": str(row["actor"]),
        "event_type": str(row["event_type"]),
        "payload": dict(row.get("payload") or {}),
        "created_at": _iso(row.get("created_at")),
    }
