"""Shared schemas, constants, hybrid stage-route invariants, and serialization for the Principal Work Board."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import BaseModel, Field, PrivateAttr, field_validator, model_validator

from mypai.gateway.work_redact import redact_card_fields
from mypai.ids import short_handle

BoardLane = Literal["LOCAL", "CLOUD"]
BoardRunner = Literal["lifeos-local", "omp-cloud", "agy"]
BoardPrivacyScope = Literal["non_private", "private_required"]
BoardRevisionKind = Literal["adjust", "extend", "replan"]
ValidityVerdict = Literal["approve", "needs_principal", "revise"]
ValidityConfidence = Literal["high", "medium", "low"]
BoardPrincipalOutcome = Literal["shipped", "adjusted", "extended", "replanned", "parked"]
BoardSource = Literal["lifeos", "principal"]
BoardRiskLevel = Literal["low", "high"]
ErrorClass = Literal[
    "infra_unavailable",
    "timeout",
    "build_error",
    "verify_error",
    "policy_violation",
    "unknown",
]
ERROR_CLASSES: frozenset[str] = frozenset(
    {
        "infra_unavailable",
        "timeout",
        "build_error",
        "verify_error",
        "policy_violation",
        "unknown",
    }
)
MERGEABLE_LANES: frozenset[str] = frozenset({"ideas", "blocked", "someday"})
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
BoardParkReason = Literal["someday", "blocked", "paused-in-review", "obsolete"]
BoardResumeStatus = Literal["ideas", "backlog", "planned", "review", "approved_to_ship"]
BoardReplanMode = Literal["fresh", "extend"]
ApplicabilityStatus = Literal["valid", "partially_valid", "obsolete"]
ApplicabilityOutcome = Literal[
    "kept_valid",
    "auto_archived_obsolete",
    "auto_rewritten_partial",
    "parked_needs_principal",
    "skipped_precheck_unchanged",
]
BoardStage = Literal["intake", "plan", "build", "verify", "ship"]
GoalStatus = Literal["pass", "partial", "fail"]
TestStatus = Literal["pass", "fail", "none"]
CriterionVerdict = Literal["PASS", "FAIL", "UNVERIFIED"]
VerifyStopReason = Literal["plateau", "target", "budget", "abort", "reviewed"]
VERIFY_STOP_REASONS: tuple[VerifyStopReason, ...] = (
    "plateau",
    "target",
    "budget",
    "abort",
    "reviewed",
)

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
    """Resolve and strictly enforce the per-stage (lane, runner) invariant."""
    resolved = (runner or DEFAULT_RUNNER_BY_LANE[lane]).strip()
    if resolved not in ALLOWED_RUNNERS_BY_LANE[lane]:
        allowed = ", ".join(sorted(ALLOWED_RUNNERS_BY_LANE[lane]))
        raise ValueError(
            f"Runner {resolved!r} is incompatible with lane {lane!r} (allowed: {allowed})"
        )
    return cast(BoardRunner, resolved)


def resolve_card_work_root_for_scope(
    privacy_scope: BoardPrivacyScope,
    card_id: str,
    *,
    local_work_root: Path,
    cloud_work_root: Path,
) -> Path:
    """Resolve the kernel-isolated artifact & worktree directory strictly from privacy_scope."""
    clean_id = card_id.strip()
    if not clean_id or "/" in clean_id or "\\" in clean_id or ".." in clean_id:
        raise ValueError(f"Invalid card_id for work root: {card_id!r}")
    base = local_work_root if privacy_scope == "private_required" else cloud_work_root
    return base.expanduser().resolve() / clean_id


class StageRouteSpec(BaseModel):
    """Execution lane and runner for one Work-Board lifecycle stage."""

    lane: BoardLane
    runner: BoardRunner

    @model_validator(mode="after")
    def _validate_pair(self) -> StageRouteSpec:
        self.runner = validate_lane_runner(self.lane, self.runner)
        return self


class BoardStageRoutes(BaseModel):
    """Per-stage hybrid routing map for a Work-Board card."""

    intake: StageRouteSpec = Field(
        default_factory=lambda: StageRouteSpec(lane="LOCAL", runner="lifeos-local")
    )
    plan: StageRouteSpec = Field(
        default_factory=lambda: StageRouteSpec(lane="LOCAL", runner="lifeos-local")
    )
    build: StageRouteSpec = Field(
        default_factory=lambda: StageRouteSpec(lane="LOCAL", runner="lifeos-local")
    )
    verify: StageRouteSpec = Field(
        default_factory=lambda: StageRouteSpec(lane="LOCAL", runner="lifeos-local")
    )
    ship: StageRouteSpec = Field(
        default_factory=lambda: StageRouteSpec(lane="LOCAL", runner="lifeos-local")
    )

    def for_stage(self, stage: BoardStage) -> StageRouteSpec:
        return cast(StageRouteSpec, getattr(self, stage))

    def enforce_privacy_scope(self, privacy_scope: BoardPrivacyScope) -> BoardStageRoutes:
        if self.intake.lane != "LOCAL" or self.intake.runner != "lifeos-local":
            raise ValueError("intake stage must always run LOCAL/lifeos-local")
        if self.ship.lane != "LOCAL" or self.ship.runner != "lifeos-local":
            raise ValueError("ship stage must always run LOCAL/lifeos-local")
        if privacy_scope == "private_required":
            for st in ("plan", "build", "verify"):
                spec = self.for_stage(st)
                if spec.lane != "LOCAL" or spec.runner != "lifeos-local":
                    raise ValueError(
                        f"privacy_scope='private_required' forbids CLOUD routing on stage {st!r}"
                    )
        return self


def default_stage_routes(
    privacy_scope: BoardPrivacyScope,
    *,
    cloud_runner: Literal["agy", "omp-cloud"] = "agy",
) -> BoardStageRoutes:
    """Build canonical per-stage hybrid routes for a given privacy_scope."""
    local_spec = StageRouteSpec(lane="LOCAL", runner="lifeos-local")
    if privacy_scope == "private_required":
        return BoardStageRoutes(
            intake=local_spec,
            plan=local_spec,
            build=local_spec,
            verify=local_spec,
            ship=local_spec,
        )
    cloud_spec = StageRouteSpec(lane="CLOUD", runner=cloud_runner)
    return BoardStageRoutes(
        intake=local_spec,
        plan=cloud_spec,
        build=cloud_spec,
        verify=cloud_spec,
        ship=local_spec,
    )


def parse_stage_routes(
    raw: Any,
    privacy_scope: BoardPrivacyScope = "private_required",
    *,
    default_cloud_runner: Literal["agy", "omp-cloud"] = "agy",
) -> BoardStageRoutes:
    """Parse stage_routes from dict/JSON/model and enforce privacy_scope invariants."""
    if isinstance(raw, BoardStageRoutes):
        return raw.enforce_privacy_scope(privacy_scope)
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid stage_routes JSON: {exc}") from exc
    if isinstance(raw, dict) and raw:
        return BoardStageRoutes.model_validate(raw).enforce_privacy_scope(privacy_scope)
    return default_stage_routes(privacy_scope, cloud_runner=default_cloud_runner)


def parse_revisions_json(raw: Any) -> list[dict[str, Any]]:
    """Normalize revisions_json from DB/API payload into a list of dicts."""
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return []
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, dict)]


def parse_string_list_json(raw: Any) -> list[str]:
    """Normalize a JSON array column (e.g. merged_from_ids) into a list of strings."""
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return []
    if not isinstance(raw, list):
        return []
    return [str(item).strip() for item in raw if str(item).strip()]


class BoardRevisionEntry(BaseModel):
    """Structured Principal revision/extension record stored in board_cards.revisions_json."""

    revision_no: int = Field(ge=1)
    kind: BoardRevisionKind
    feedback: str = Field(min_length=1, max_length=10000)
    target_stage: Literal["plan", "build"]
    requested_by: str = "principal"
    base_commit_sha: str | None = None
    created_at: str


class ValidityGateResult(BaseModel):
    """Structured Local LifeOS Validity Gate verdict stored on board_evidence_packs.validity_json."""

    verdict: ValidityVerdict
    confidence: ValidityConfidence
    reasoning: str = ""
    checks: list[str] = Field(default_factory=list)
    model: str = ""
    duration_ms: int = Field(default=0, ge=0)
    shadow_mode: bool = True
    auto_approved: bool = False


class ValidityCalibrationTotals(BaseModel):
    """Aggregate counts for Work-Board Validity Gate calibration."""

    evaluated: int = 0
    decided: int = 0
    undecided: int = 0
    auto_approved: int = 0


class ValidityCalibrationLowRiskStats(BaseModel):
    """Precision stats for low-risk Validity Gate 'approve' verdicts (Phase 14 flip gate)."""

    total: int = 0
    shipped: int = 0
    overridden: int = 0
    precision: float | None = None


class ValidityCalibrationEntry(BaseModel):
    """Single evaluated evidence pack row in calibration history."""

    pack_id: str
    pack_short_id: str
    card_id: str
    card_short_id: str
    title: str
    risk_level: BoardRiskLevel = "low"
    verdict: ValidityVerdict
    confidence: ValidityConfidence
    shadow_mode: bool = True
    auto_approved: bool = False
    principal_outcome: BoardPrincipalOutcome | None = None
    created_at: str | None = None
    decided_at: str | None = None


class ValidityCalibrationResponse(BaseModel):
    """Response payload for GET /{v1,ui}/board/validity-calibration."""

    auto_approve_low_risk: bool = False
    totals: ValidityCalibrationTotals = Field(default_factory=ValidityCalibrationTotals)
    matrix: dict[str, dict[str, int]] = Field(default_factory=dict)
    low_risk_approve: ValidityCalibrationLowRiskStats = Field(
        default_factory=ValidityCalibrationLowRiskStats
    )
    recent: list[ValidityCalibrationEntry] = Field(default_factory=list)


class BoardCardCreateRequest(BaseModel):
    """Payload for POST /v1/board/cards."""

    title: str = Field(min_length=1, max_length=240)
    description: str = Field(min_length=1, max_length=20000)
    source: BoardSource = "principal"
    privacy_scope: BoardPrivacyScope = "private_required"
    stage_routes: BoardStageRoutes | None = None
    status: Literal["ideas", "backlog"] = "ideas"
    priority: int = Field(default=100, ge=0, le=10000)
    risk_level: BoardRiskLevel = "low"
    repo_path: str | None = Field(default=None, max_length=1024)
    idempotency_key: str | None = Field(default=None, max_length=256)
    metadata: dict[str, Any] = Field(default_factory=dict)
    _redacted_categories: tuple[str, ...] = PrivateAttr(default=())

    @property
    def redacted_categories(self) -> tuple[str, ...]:
        """Categories redacted at the write boundary for non-private/hybrid cards."""
        return self._redacted_categories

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
    def _check_privacy_routes(self) -> BoardCardCreateRequest:
        if self.stage_routes is not None:
            self.stage_routes.enforce_privacy_scope(self.privacy_scope)
        redacted = redact_card_fields(
            privacy_scope=self.privacy_scope,
            stage_routes=self.stage_routes,
            title=self.title,
            description=self.description,
            repo_path=self.repo_path,
            metadata=self.metadata,
        )
        if redacted.applied:
            self.title = (redacted.title or self.title).strip()
            self.description = (redacted.description or self.description).strip()
            self.repo_path = redacted.repo_path
            if redacted.metadata is not None:
                self.metadata = redacted.metadata
            self._redacted_categories = redacted.categories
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

    privacy_scope: BoardPrivacyScope | None = None
    stage_routes: BoardStageRoutes | None = None
    priority: int | None = Field(default=None, ge=0, le=10000)
    confirm_downgrade: bool = False


class BoardPrivacyScopeUpdateRequest(BaseModel):
    """Payload for POST /v1/board/cards/{id}/privacy-scope."""

    privacy_scope: BoardPrivacyScope
    stage_routes: BoardStageRoutes | None = None
    confirm_downgrade: bool = False

    @model_validator(mode="after")
    def _check_privacy_routes(self) -> BoardPrivacyScopeUpdateRequest:
        if self.stage_routes is not None:
            self.stage_routes.enforce_privacy_scope(self.privacy_scope)
        return self


class BoardRequestChangesRequest(BaseModel):
    """Payload for POST /v1/board/cards/{id}/request-changes (planned, review, approved_to_ship)."""

    kind: BoardRevisionKind = "adjust"
    feedback: str = Field(min_length=1, max_length=10000)
    skip_replan: bool = False
    mode: BoardReplanMode | None = None

    @field_validator("feedback")
    @classmethod
    def _strip_feedback(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("feedback must not be blank")
        return cleaned


class BoardReplanRequest(BaseModel):
    """Payload for POST /{v1,ui}/board/cards/{id}/replan (planned, review, approved_to_ship)."""

    mode: BoardReplanMode = "fresh"
    note: str | None = Field(default=None, max_length=10000)

    @field_validator("note", mode="before")
    @classmethod
    def _strip_note(cls, value: Any) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None


class BoardVerifyApplicableRequest(BaseModel):
    """Payload for POST /{v1,ui}/board/cards/{id}/verify-applicable."""

    force_llm: bool = False
    dry_run: bool = False


BoardVerifyStatus = Literal["ideas", "backlog", "planned"]


def _default_verify_statuses() -> list[BoardVerifyStatus]:
    return ["ideas", "backlog"]


class BoardVerifyAllRequest(BaseModel):
    """Payload for POST /{v1,ui}/board/verify-all."""

    statuses: list[BoardVerifyStatus] = Field(default_factory=_default_verify_statuses)
    privacy_scope: BoardPrivacyScope | None = None
    limit: int = Field(default=100, ge=1, le=500)
    force_llm: bool = False
    dry_run: bool = False


class ApplicabilityVerdict(BaseModel):
    """Structured applicability verification result stored on board_cards.applicability_json."""

    status: ApplicabilityStatus
    confidence: ValidityConfidence
    still_valid_summary: str = ""
    evidence_refs: list[str] = Field(default_factory=list)
    reasoning: str = ""
    model: str = ""
    duration_ms: int = Field(default=0, ge=0)
    checked_at: str | None = None
    head_commit_sha: str | None = None
    precheck: dict[str, Any] = Field(default_factory=dict)
    outcome: ApplicabilityOutcome | None = None


class BoardMergeRequest(BaseModel):
    """Payload for POST /{v1,ui}/board/cards/{target_id}/merge (same-lane y -> x)."""

    source_id: str = Field(min_length=1, max_length=128)
    swap: bool = False

    @field_validator("source_id")
    @classmethod
    def _strip_source_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("source_id must not be blank")
        return cleaned


class BoardParkRequest(BaseModel):
    """Payload for POST /v1/board/cards/{id}/park."""

    reason: BoardParkReason = "someday"
    note: str | None = Field(default=None, max_length=2000)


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
    stop_reason: VerifyStopReason | None = None
    measured_keep: bool | None = None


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
    error_class: ErrorClass | None = None
    error_detail: str | None = Field(default=None, max_length=8000)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _parse_json_obj(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return None
    return None


def serialize_board_card(row: dict[str, Any]) -> dict[str, Any]:
    """Serialize a hybrid board_cards DB row to a JSON-safe API dict with short handles."""
    card_id = str(row["id"])
    plan_id = row.get("plan_id")
    evidence_id = row.get("latest_evidence_id")
    approval_id = row.get("approval_id")
    raw_scope = str(row.get("privacy_scope") or "private_required").strip()
    privacy_scope: BoardPrivacyScope = (
        "non_private" if raw_scope == "non_private" else "private_required"
    )
    routes = parse_stage_routes(row.get("stage_routes"), privacy_scope)
    revisions = parse_revisions_json(row.get("revisions_json"))
    return {
        "id": card_id,
        "short_id": short_handle(card_id),
        "idempotency_key": row.get("idempotency_key"),
        "title": row["title"],
        "description": row["description"],
        "source": row["source"],
        "privacy_scope": privacy_scope,
        "stage_routes": routes.model_dump(mode="json"),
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
        "plan_base_commit_sha": row.get("plan_base_commit_sha"),
        "build_commit_sha": row.get("build_commit_sha"),
        "latest_evidence_id": evidence_id,
        "latest_evidence_short_id": short_handle(evidence_id) if evidence_id else None,
        "approval_id": approval_id,
        "approval_short_id": short_handle(approval_id) if approval_id else None,
        "active_dagu_run_id": row.get("active_dagu_run_id"),
        "active_dagu_dag": row.get("active_dagu_dag"),
        "attempt_count": int(row.get("attempt_count", 0)),
        "infra_retry_count": int(row.get("infra_retry_count") or 0),
        "backoff_until": _iso(row.get("backoff_until")),
        "stage_started_at": _iso(row.get("stage_started_at")),
        "dagu_pipeline_run_id": row.get("dagu_pipeline_run_id"),
        "dagu_hitl_step": row.get("dagu_hitl_step"),
        "dagu_hitl_attempt_id": row.get("dagu_hitl_attempt_id"),
        "merged_from_ids": parse_string_list_json(row.get("merged_from_ids")),
        "revision_count": int(row.get("revision_count", len(revisions))),
        "revisions_json": revisions,
        "applicability_json": _parse_json_obj(row.get("applicability_json")),
        "applicability_checked_at": _iso(row.get("applicability_checked_at")),
        "last_error": row.get("last_error"),
        "error_class": row.get("error_class"),
        "error_detail": str(row.get("error_detail") or ""),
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
        "ui_surface": _parse_json_obj(row.get("ui_surface")),
        "validity_json": _parse_json_obj(row.get("validity_json")),
        "principal_outcome": row.get("principal_outcome"),
        "principal_decided_at": _iso(row.get("principal_decided_at")),
        "created_at": _iso(row.get("created_at")),
    }


def serialize_board_event(row: dict[str, Any]) -> dict[str, Any]:
    """Serialize a board_events DB row to a JSON-safe API dict."""
    return {
        "id": int(row["id"]),
        "card_id": str(row["card_id"]),
        "actor": str(row["actor"]),
        "event_type": str(row["event_type"]),
        "stage": row.get("stage"),
        "error_class": row.get("error_class"),
        "payload": dict(row.get("payload") or {}),
        "created_at": _iso(row.get("created_at")),
    }
