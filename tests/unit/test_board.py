"""Unit tests for BoardService hybrid lifecycle, revision loops, handle resolution & reactions."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import pytest

from mypai.gateway.board import (
    BoardAmbiguousHandleError,
    BoardConflictError,
    BoardError,
    BoardForbiddenError,
    BoardNotFoundError,
    BoardService,
    validate_board_artifact_dir,
)
from mypai.gateway.board_db import (
    BoardDbProtocol,
    BoardMergeConflictError,
    validate_and_compute_board_merge,
)
from mypai.gateway.board_schemas import (
    BoardAuthorizeStageRequest,
    BoardCardCreateRequest,
    BoardCardPatchRequest,
    BoardParkRequest,
    BoardPrivacyScopeUpdateRequest,
    BoardPromoteRequest,
    BoardRequestChangesRequest,
    BoardStageCompleteRequest,
    BoardStageRoutes,
    StageRouteSpec,
    default_stage_routes,
    parse_stage_routes,
)
from mypai.gateway.config import BoardConfig, GatewayConfig
from mypai.gateway.events import UiEventBus
from mypai.gateway.slash_commands import handle_slash_command


class InMemoryBoardDb:
    """In-memory Postgres double conforming to BoardDbProtocol (hybrid Phase 12 schema)."""

    def __init__(self) -> None:
        self.cards: dict[str, dict[str, Any]] = {}
        self.packs: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self._event_seq = 0
        self.gateway_events: list[dict[str, Any]] = []
        self._merge_lock = asyncio.Lock()
        self.before_merge_hook: Any = None

    async def ping(self) -> bool:
        return True

    async def insert_gateway_event(self, **kwargs: Any) -> dict[str, Any]:
        self.gateway_events.append(dict(kwargs))
        return dict(kwargs)

    async def create_board_card(
        self,
        *,
        card_id: str,
        title: str,
        description: str,
        source: str,
        privacy_scope: str,
        stage_routes: dict[str, Any],
        status: str = "ideas",
        priority: int = 100,
        risk_level: str = "low",
        repo_path: str | None = None,
        plan_base_commit_sha: str | None = None,
        idempotency_key: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if idempotency_key:
            existing = await self.get_board_card_by_idempotency_key(idempotency_key)
            if existing is not None:
                return existing
        now = datetime.now(timezone.utc)
        row: dict[str, Any] = {
            "id": card_id,
            "idempotency_key": idempotency_key,
            "title": title,
            "description": description,
            "source": source,
            "privacy_scope": privacy_scope,
            "stage_routes": dict(stage_routes),
            "status": status,
            "park_reason": None,
            "resume_status": None,
            "priority": int(priority),
            "risk_level": risk_level,
            "repo_path": repo_path,
            "plan_id": None,
            "plan_approved": False,
            "worktree_path": None,
            "branch_name": None,
            "base_commit_sha": None,
            "plan_base_commit_sha": plan_base_commit_sha,
            "build_commit_sha": None,
            "latest_evidence_id": None,
            "approval_id": None,
            "active_dagu_run_id": None,
            "active_dagu_dag": None,
            "attempt_count": 0,
            "infra_retry_count": 0,
            "backoff_until": None,
            "stage_started_at": None,
            "dagu_pipeline_run_id": None,
            "dagu_hitl_step": None,
            "dagu_hitl_attempt_id": None,
            "merged_from_ids": [],
            "revision_count": 0,
            "revisions_json": [],
            "applicability_json": None,
            "applicability_checked_at": None,
            "last_error": None,
            "error_class": None,
            "error_detail": "",
            "metadata": dict(metadata or {}),
            "created_at": now,
            "updated_at": now,
        }
        self.cards[card_id] = row
        return dict(row)

    async def get_board_card_by_pipeline_run_id(
        self, pipeline_run_id: str
    ) -> dict[str, Any] | None:
        for row in self.cards.values():
            if row.get("dagu_pipeline_run_id") == pipeline_run_id:
                return dict(row)
        return None

    async def merge_board_cards_atomic(
        self,
        *,
        source_id: str,
        target_id: str,
        actor: str,
    ) -> dict[str, Any]:
        if callable(self.before_merge_hook):
            await self.before_merge_hook(source_id, target_id)
        async with self._merge_lock:
            if source_id == target_id:
                raise BoardMergeConflictError(f"Cannot merge card {source_id} into itself")
            source = self.cards.get(source_id)
            target = self.cards.get(target_id)
            if source is None:
                raise BoardMergeConflictError(
                    f"Source card {source_id} no longer exists (concurrently merged or deleted)"
                )
            if target is None:
                raise BoardMergeConflictError(
                    f"Target card {target_id} no longer exists (concurrently merged or deleted)"
                )
            target_updates, event_payload = validate_and_compute_board_merge(source, target)
            removed = self.cards.pop(source_id, None)
            if removed is None:
                raise BoardMergeConflictError(f"Source card {source_id} already removed")
            target.update(target_updates)
            target["updated_at"] = datetime.now(timezone.utc)
            await self.insert_board_event(
                card_id=target_id,
                actor=actor,
                event_type="card_merged",
                payload=event_payload,
            )
            return dict(target)

    async def get_board_card(self, card_id: str) -> dict[str, Any] | None:
        row = self.cards.get(card_id)
        return dict(row) if row is not None else None

    async def get_board_card_by_idempotency_key(
        self, idempotency_key: str
    ) -> dict[str, Any] | None:
        for row in self.cards.values():
            if row.get("idempotency_key") == idempotency_key:
                return dict(row)
        return None

    async def list_board_card_ids(self) -> list[str]:
        ordered = sorted(self.cards.values(), key=lambda r: r["created_at"], reverse=True)
        return [str(r["id"]) for r in ordered]

    async def list_board_cards(
        self,
        *,
        status: str | None = None,
        privacy_scope: str | None = None,
        since: Any | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        rows = list(self.cards.values())
        if status:
            rows = [r for r in rows if r["status"] == status]
        if privacy_scope:
            rows = [r for r in rows if r["privacy_scope"] == privacy_scope]
        if since is not None:
            since_dt = datetime.fromisoformat(since) if isinstance(since, str) else since
            rows = [r for r in rows if r["updated_at"] >= since_dt]
        rows.sort(key=lambda r: (-int(r["priority"]), r["created_at"]))
        return [dict(r) for r in rows[:limit]]

    async def update_board_card(
        self, card_id: str, fields: dict[str, Any]
    ) -> dict[str, Any] | None:
        row = self.cards.get(card_id)
        if row is None:
            return None
        row.update(fields)
        row["updated_at"] = datetime.now(timezone.utc)
        return dict(row)

    async def delete_board_card(self, card_id: str) -> bool:
        return self.cards.pop(card_id, None) is not None

    async def reorder_board_cards(self, ordered_ids: list[str]) -> list[dict[str, Any]]:
        updated: list[dict[str, Any]] = []
        base = max(1000, len(ordered_ids) * 10 + 100)
        for idx, cid in enumerate(ordered_ids):
            if cid in self.cards:
                self.cards[cid]["priority"] = base - idx * 10
                self.cards[cid]["updated_at"] = datetime.now(timezone.utc)
                updated.append(dict(self.cards[cid]))
        return updated

    async def claim_next_dispatchable_card(
        self,
        *,
        stage: str,
        from_status: str,
        to_status: str,
        stage_lane: str | None,
        dagu_dag: str,
        dagu_run_id: str,
        require_plan_approved: bool = False,
    ) -> dict[str, Any] | None:
        now = datetime.now(timezone.utc)
        candidates: list[dict[str, Any]] = []
        for r in self.cards.values():
            if r["status"] != from_status or r["active_dagu_run_id"] is not None:
                continue
            backoff = r.get("backoff_until")
            if isinstance(backoff, datetime) and backoff > now:
                continue
            if require_plan_approved and not bool(r.get("plan_approved")):
                continue
            if stage_lane is not None:
                routes = r.get("stage_routes") or {}
                route = routes.get(stage) if isinstance(routes, dict) else None
                lane_val = route.get("lane") if isinstance(route, dict) else None
                if lane_val != stage_lane:
                    continue
                if stage_lane == "CLOUD" and r.get("privacy_scope") != "non_private":
                    continue
            candidates.append(r)
        if not candidates:
            return None
        candidates.sort(key=lambda r: (-int(r["priority"]), r["created_at"]))
        chosen = candidates[0]
        chosen["status"] = to_status
        chosen["active_dagu_dag"] = dagu_dag
        chosen["active_dagu_run_id"] = dagu_run_id
        chosen["stage_started_at"] = now
        chosen["backoff_until"] = None
        chosen["last_error"] = None
        chosen["updated_at"] = now
        return dict(chosen)

    async def list_active_board_cards(self) -> list[dict[str, Any]]:
        rows = [
            r
            for r in self.cards.values()
            if r["active_dagu_run_id"] is not None
            or r["status"] in ("planning", "building", "verifying", "shipping")
        ]
        rows.sort(key=lambda r: r["updated_at"])
        return [dict(r) for r in rows]

    async def count_board_cards_by_status_stage_lane(self) -> list[dict[str, Any]]:
        stage_for_status = {
            "ideas": "intake",
            "backlog": "plan",
            "planning": "plan",
            "planned": "build",
            "building": "build",
            "verifying": "verify",
            "approved_to_ship": "ship",
            "shipping": "ship",
        }
        buckets: dict[tuple[str, str, bool], int] = {}
        for r in self.cards.values():
            st = str(r["status"])
            stage = stage_for_status.get(st, "plan")
            routes = parse_stage_routes(
                r.get("stage_routes"),
                "non_private" if r.get("privacy_scope") == "non_private" else "private_required",
            )
            stage_lane = routes.for_stage(cast(Any, stage)).lane
            key = (st, str(stage_lane), bool(r.get("plan_approved")))
            buckets[key] = buckets.get(key, 0) + 1
        return [
            {"status": st, "stage_lane": ln, "plan_approved": pa, "cnt": cnt}
            for (st, ln, pa), cnt in buckets.items()
        ]

    async def create_board_evidence_pack(
        self,
        *,
        pack_id: str,
        card_id: str,
        attempt_no: int,
        dagu_run_id: str,
        plan_id: str,
        build_commit_sha: str | None,
        goal_status: str,
        test_status: str,
        artifact_dir: str,
        summary_json: dict[str, Any],
        ui_surface: dict[str, Any] | None = None,
        validity_json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        row = {
            "id": pack_id,
            "card_id": card_id,
            "attempt_no": int(attempt_no),
            "dagu_run_id": dagu_run_id,
            "plan_id": plan_id,
            "build_commit_sha": build_commit_sha,
            "goal_status": goal_status,
            "test_status": test_status,
            "artifact_dir": artifact_dir,
            "summary_json": dict(summary_json),
            "ui_surface": ui_surface,
            "validity_json": validity_json,
            "created_at": datetime.now(timezone.utc),
        }
        self.packs[pack_id] = row
        return dict(row)

    async def update_board_evidence_pack_validity(
        self,
        pack_id: str,
        *,
        validity_json: dict[str, Any],
        ui_surface: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        row = self.packs.get(pack_id)
        if row is None:
            return None
        row["validity_json"] = dict(validity_json)
        if ui_surface is not None:
            row["ui_surface"] = ui_surface
        return dict(row)

    async def get_board_evidence_pack(self, pack_id: str) -> dict[str, Any] | None:
        row = self.packs.get(pack_id)
        return dict(row) if row is not None else None

    async def list_board_evidence_packs(self, card_id: str) -> list[dict[str, Any]]:
        rows = [r for r in self.packs.values() if r["card_id"] == card_id]
        rows.sort(key=lambda r: (-int(r["attempt_no"]), r["created_at"]))
        return [dict(r) for r in rows]

    async def insert_board_event(
        self,
        *,
        card_id: str,
        actor: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        stage: str | None = None,
        error_class: str | None = None,
    ) -> dict[str, Any]:
        self._event_seq += 1
        ev = {
            "id": self._event_seq,
            "card_id": card_id,
            "actor": actor,
            "event_type": event_type,
            "stage": stage,
            "error_class": error_class,
            "payload": dict(payload or {}),
            "created_at": datetime.now(timezone.utc),
        }
        self.events.append(ev)
        return dict(ev)

    async def list_board_events(self, card_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        rows = [e for e in self.events if e["card_id"] == card_id]
        rows.sort(key=lambda e: int(e["id"]), reverse=True)
        return [dict(e) for e in rows[:limit]]


class _FakeInforms:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []

    async def create_inform(self, **kwargs: Any) -> dict[str, Any]:
        entry = {"id": f"IN-{len(self.created) + 1:04d}", **kwargs}
        self.created.append(entry)
        return {"ok": True, "inform_id": entry["id"], "inform": entry}

    async def get_inform(self, inform_id: str) -> dict[str, Any] | None:
        for item in self.created:
            if item["id"] == inform_id:
                return item
        return None


@dataclass
class _FakeVerdict:
    decision: str = "approve"
    confidence: str = "high"
    reason: str = "Clean low-risk change."
    cited_rule: str | None = None
    answer: str | None = None
    inputs: dict[str, Any] | None = None
    checks: list[str] = field(default_factory=lambda: ["tests", "confinement"])
    model: str = "chat"
    duration_ms: int = 420


@dataclass
class _FakeEvaluation:
    policy_mode: str = "advisory"
    judge_name: str | None = "review-judge"
    verdict: _FakeVerdict | None = field(default_factory=_FakeVerdict)
    auto_resolved: bool = False
    audit_id: str | None = "DA-1"


class _StubDecisionEngine:
    def __init__(
        self,
        *,
        ship_eval: _FakeEvaluation | None = None,
        plan_eval: _FakeEvaluation | None = None,
        triage_eval: _FakeEvaluation | None = None,
    ) -> None:
        self.ship_eval = ship_eval or _FakeEvaluation()
        self.plan_eval = plan_eval or _FakeEvaluation(policy_mode="delegate", auto_resolved=True)
        self.triage_eval = triage_eval
        self.calls: list[Any] = []

    async def evaluate(self, req: Any) -> _FakeEvaluation:
        self.calls.append(req)
        if getattr(req, "kind", "") == "board_triage" and self.triage_eval is not None:
            return self.triage_eval
        if getattr(req, "step_name", "") == "plan_review":
            if getattr(req, "risk_level", "low") == "high":
                return _FakeEvaluation(policy_mode="advisory", auto_resolved=False)
            return self.plan_eval
        return self.ship_eval

    def to_validity_dict(self, evaluation: _FakeEvaluation) -> dict[str, Any]:
        v = evaluation.verdict
        raw = v.decision if v else "escalate_human"
        mapped = (
            "approve" if raw == "approve" else ("revise" if raw == "revise" else "needs_principal")
        )
        return {
            "verdict": mapped,
            "confidence": v.confidence if v else "low",
            "reasoning": v.reason if v else "",
            "checks": list(v.checks) if v else [],
            "model": v.model if v else "",
            "duration_ms": v.duration_ms if v else 0,
            "shadow_mode": evaluation.policy_mode != "delegate",
            "auto_approved": evaluation.auto_resolved,
        }


def _make_board(
    tmp_path: Path,
    *,
    decision_engine: Any = None,
    use_default_engine: bool = True,
    workflows: Any = None,
    max_attempts: int = 3,
    infra_retry_max: int = 3,
) -> tuple[BoardService, InMemoryBoardDb, _FakeInforms, list[str]]:
    cfg = GatewayConfig(
        board=BoardConfig(
            local_work_root=tmp_path / "local-work",
            cloud_work_root=tmp_path / "cloud-work",
            high_priority_threshold=200,
            max_attempts=max_attempts,
            infra_retry_max=infra_retry_max,
        )
    )
    db = InMemoryBoardDb()
    assert isinstance(db, BoardDbProtocol)
    informs = _FakeInforms()
    bus = UiEventBus()
    wakes: list[str] = []
    engine = (
        decision_engine
        if decision_engine is not None
        else (_StubDecisionEngine() if use_default_engine else None)
    )
    board = BoardService(
        cfg,
        db,
        informs=cast(Any, informs),
        workflows=workflows,
        event_bus=bus,
        on_wake_dispatcher=lambda: wakes.append("wake"),
        decision_engine=engine,
    )
    return board, db, informs, wakes


@pytest.mark.asyncio
async def test_full_hybrid_non_private_lifecycle_with_shadow_validity_gate(tmp_path: Path) -> None:
    board, db, informs, wakes = _make_board(tmp_path)

    # Low-risk non_private card -> default hybrid stage_routes (intake/ship LOCAL, plan/build/verify CLOUD)
    card = await board.create_card(
        BoardCardCreateRequest(
            title="Add telemetry badge",
            description="Show call count in header",
            source="principal",
            privacy_scope="non_private",
            status="ideas",
            risk_level="low",
        )
    )
    assert card["id"].startswith("WK-")
    assert card["status"] == "ideas"
    assert card["privacy_scope"] == "non_private"
    assert "lane" not in card and "runner" not in card
    assert card["stage_routes"]["intake"] == {"lane": "LOCAL", "runner": "lifeos-local"}
    assert card["stage_routes"]["plan"] == {"lane": "CLOUD", "runner": "agy"}
    assert card["stage_routes"]["build"] == {"lane": "CLOUD", "runner": "agy"}
    assert card["stage_routes"]["verify"] == {"lane": "CLOUD", "runner": "agy"}
    assert card["stage_routes"]["ship"] == {"lane": "LOCAL", "runner": "lifeos-local"}

    promoted = await board.promote_card(card["short_id"], BoardPromoteRequest())
    assert promoted["status"] == "backlog"
    assert len(wakes) >= 1

    # Claim plan on CLOUD stage lane -> authorize -> complete
    claimed = await db.claim_next_dispatchable_card(
        stage="plan",
        from_status="backlog",
        to_status="planning",
        stage_lane="CLOUD",
        dagu_dag="plan-cloud",
        dagu_run_id="wb-plan-1",
    )
    assert claimed is not None

    auth_plan = await board.authorize_stage(
        card["id"],
        BoardAuthorizeStageRequest(stage="plan", lane="CLOUD", dagu_run_id="wb-plan-1"),
    )
    assert auth_plan["ok"] is True
    assert auth_plan["work_root"] == str((tmp_path / "cloud-work" / card["id"]).resolve())

    plan_path = tmp_path / "cloud-work" / card["id"] / "plans" / "PL-1.json"
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_path.write_text(
        json.dumps(
            {
                "goal": "Simple header badge",
                "acceptance_criteria": ["Header renders call count badge"],
                "files_to_touch": ["web/src/Header.svelte"],
                "test_commands": ["bun test"],
            }
        ),
        encoding="utf-8",
    )
    done_plan = await board.complete_stage(
        card["id"],
        BoardStageCompleteRequest(
            stage="plan",
            lane="CLOUD",
            dagu_run_id="wb-plan-1",
            outcome="ok",
            artifacts={
                "risk_level": "low",
                "summary": "Simple header badge",
                "plan_path": str(plan_path),
            },
        ),
    )
    assert done_plan["card"]["status"] == "planned"
    assert done_plan["card"]["plan_approved"] is True
    assert done_plan["card"]["plan_id"].startswith("PL-")
    assert len(informs.created) == 0

    # Claim build on CLOUD -> authorize -> complete -> verifying
    claimed_build = await db.claim_next_dispatchable_card(
        stage="build",
        from_status="planned",
        to_status="building",
        stage_lane="CLOUD",
        dagu_dag="build-cloud",
        dagu_run_id="wb-build-1",
        require_plan_approved=True,
    )
    assert claimed_build is not None
    await board.authorize_stage(
        card["id"],
        BoardAuthorizeStageRequest(
            stage="build",
            lane="CLOUD",
            dagu_run_id="wb-build-1",
            token=done_plan["card"]["plan_id"],
        ),
    )
    done_build = await board.complete_stage(
        card["id"],
        BoardStageCompleteRequest(
            stage="build",
            lane="CLOUD",
            dagu_run_id="wb-build-1",
            outcome="ok",
            artifacts={
                "worktree_path": str(tmp_path / "cloud-work" / card["id"] / "worktree"),
                "branch_name": f"board/{card['short_id']}",
                "base_commit_sha": "aaa111",
                "build_commit_sha": "bbb222",
            },
        ),
    )
    assert done_build["card"]["status"] == "verifying"

    # Claim verify on CLOUD -> complete -> Validity Gate runs in shadow mode -> stays in review
    claimed_verify = await db.claim_next_dispatchable_card(
        stage="verify",
        from_status="verifying",
        to_status="verifying",
        stage_lane="CLOUD",
        dagu_dag="verify-cloud",
        dagu_run_id="wb-verify-1",
    )
    assert claimed_verify is not None
    await board.authorize_stage(
        card["id"],
        BoardAuthorizeStageRequest(
            stage="verify",
            lane="CLOUD",
            dagu_run_id="wb-verify-1",
            token="bbb222",
        ),
    )
    done_verify = await board.complete_stage(
        card["id"],
        BoardStageCompleteRequest(
            stage="verify",
            lane="CLOUD",
            dagu_run_id="wb-verify-1",
            outcome="ok",
            artifacts={
                "attempt_no": 1,
                "goal_status": "pass",
                "test_status": "pass",
                "summary_json": {
                    "summary": "All criteria met.",
                    "criteria": [
                        {"criterion": "Badge visible", "verdict": "PASS", "evidence": "UI test ok"}
                    ],
                },
            },
        ),
    )
    assert done_verify["card"]["status"] == "review"
    pack = done_verify["evidence_pack"]
    assert pack["id"].startswith("EP-")
    assert pack["validity_json"]["verdict"] == "approve"
    assert pack["validity_json"]["shadow_mode"] is True
    assert pack["validity_json"]["auto_approved"] is False
    assert pack["ui_surface"]["version"] == "a2ui/0.8"
    assert len(informs.created) == 1
    assert informs.created[0]["metadata"]["board_gate"] == "review_ship"

    # Ship -> approved_to_ship -> ship-serial strictly LOCAL -> done
    shipped = await board.ship_card(card["short_id"])
    assert shipped["status"] == "approved_to_ship"
    assert shipped["approval_id"].startswith("AP-")

    claimed_ship = await db.claim_next_dispatchable_card(
        stage="ship",
        from_status="approved_to_ship",
        to_status="shipping",
        stage_lane="LOCAL",
        dagu_dag="ship-serial",
        dagu_run_id="wb-ship-1",
    )
    assert claimed_ship is not None
    await board.authorize_stage(
        card["id"],
        BoardAuthorizeStageRequest(
            stage="ship",
            lane="LOCAL",
            dagu_run_id="wb-ship-1",
            token=shipped["approval_id"],
        ),
    )
    done_ship = await board.complete_stage(
        card["id"],
        BoardStageCompleteRequest(
            stage="ship",
            lane="LOCAL",
            dagu_run_id="wb-ship-1",
            outcome="ok",
            artifacts={"merged": True, "build_commit_sha": "bbb222"},
        ),
    )
    assert done_ship["card"]["status"] == "done"
    assert done_ship["card"]["worktree_path"] is None
    assert len(await board.list_evidence_packs(card["id"])) == 1
    assert (await board.get_evidence_pack(card["id"], pack["short_id"]))["id"] == pack["id"]


@pytest.mark.asyncio
async def test_structured_revision_loops_adjust_extend_and_replan(tmp_path: Path) -> None:
    board, db, informs, _wakes = _make_board(tmp_path)

    card = await board.create_card(
        BoardCardCreateRequest(
            title="Refactor DB pool",
            description="High-risk refactor",
            privacy_scope="private_required",
            status="backlog",
            risk_level="high",
        )
    )
    await db.claim_next_dispatchable_card(
        stage="plan",
        from_status="backlog",
        to_status="planning",
        stage_lane="LOCAL",
        dagu_dag="plan-local",
        dagu_run_id="wb-p-hi",
    )
    plan_file = str(tmp_path / "local-work" / card["id"] / "plans" / "PL-hi.json")
    res = await board.complete_stage(
        card["id"],
        BoardStageCompleteRequest(
            stage="plan",
            lane="LOCAL",
            dagu_run_id="wb-p-hi",
            outcome="ok",
            artifacts={"risk_level": "high", "plan_path": plan_file},
        ),
    )
    assert res["card"]["status"] == "planned"
    assert res["card"]["plan_approved"] is False
    assert res["card"]["needs_plan_approval"] is True
    assert len(informs.created) == 1
    assert informs.created[0]["metadata"]["board_gate"] == "plan_approval"
    assert informs.created[0]["metadata"]["plan_file_path"] == plan_file

    # Approve via reaction 👍
    reply = await board.handle_inform_reaction(informs.created[0], "👍")
    assert reply is not None and "Plan approved" in reply
    assert (await board.get_card(card["id"]))["plan_approved"] is True

    # Prepare card in review with existing plan, branch, worktree, commit & failed attempt count
    plan_id = res["card"]["plan_id"]
    await db.update_board_card(
        card["id"],
        {
            "status": "review",
            "worktree_path": "/tmp/wt",
            "branch_name": "mypai/board/test",
            "build_commit_sha": "sha111",
            "attempt_count": 2,
        },
    )

    # 1. adjust: preserves plan_id, plan_approved, branch, worktree, build_commit_sha;
    #    increments revision_count, appends revisions_json, resets attempt_count=0, -> planned
    adj = await board.request_changes(
        card["id"],
        BoardRequestChangesRequest(kind="adjust", feedback="Add timeout unit test"),
    )
    assert adj["status"] == "planned"
    assert adj["plan_id"] == plan_id
    assert adj["plan_approved"] is True
    assert adj["branch_name"] == "mypai/board/test"
    assert adj["worktree_path"] == "/tmp/wt"
    assert adj["build_commit_sha"] == "sha111"
    assert adj["attempt_count"] == 0
    assert adj["revision_count"] == 1
    assert len(adj["revisions_json"]) == 1
    assert adj["revisions_json"][0]["kind"] == "adjust"
    assert adj["revisions_json"][0]["target_stage"] == "build"
    assert adj["revisions_json"][0]["base_commit_sha"] == "sha111"

    # 2. extend (skip_replan=False): preserves branch/worktree/commits, -> backlog (plan)
    await db.update_board_card(card["id"], {"status": "review", "attempt_count": 1})
    ext_plan = await board.request_changes(
        card["id"],
        BoardRequestChangesRequest(
            kind="extend", feedback="Also add --json flag", skip_replan=False
        ),
    )
    assert ext_plan["status"] == "backlog"
    assert ext_plan["plan_approved"] is False
    assert ext_plan["branch_name"] == "mypai/board/test"
    assert ext_plan["worktree_path"] == "/tmp/wt"
    assert ext_plan["build_commit_sha"] == "sha111"
    assert ext_plan["attempt_count"] == 0
    assert ext_plan["revision_count"] == 2
    assert ext_plan["revisions_json"][-1]["kind"] == "extend"
    assert ext_plan["revisions_json"][-1]["target_stage"] == "plan"

    # 3. extend (skip_replan=True): preserves branch/worktree/commits, -> planned (build)
    await db.update_board_card(card["id"], {"status": "review", "attempt_count": 2})
    ext_build = await board.request_changes(
        card["id"],
        BoardRequestChangesRequest(kind="extend", feedback="Add small CLI alias", skip_replan=True),
    )
    assert ext_build["status"] == "planned"
    assert ext_build["plan_approved"] is True
    assert ext_build["branch_name"] == "mypai/board/test"
    assert ext_build["attempt_count"] == 0
    assert ext_build["revision_count"] == 3
    assert ext_build["revisions_json"][-1]["target_stage"] == "build"

    # 4. replan: resets plan_approved=False, attempt_count=0, appends revisions_json, -> backlog
    await db.update_board_card(card["id"], {"status": "review", "attempt_count": 2})
    rep = await board.request_changes(
        card["id"],
        BoardRequestChangesRequest(kind="replan", feedback="Rethink architecture cleanly"),
    )
    assert rep["status"] == "backlog"
    assert rep["plan_approved"] is False
    assert rep["attempt_count"] == 0
    assert rep["revision_count"] == 4
    assert rep["revisions_json"][-1]["kind"] == "replan"
    assert rep["revisions_json"][-1]["target_stage"] == "plan"

    # Work-Board card parking/resuming remains intact
    parked = await board.park_card(card["id"], BoardParkRequest(reason="someday", note="Later"))
    assert parked["status"] == "parked"
    assert parked["park_reason"] == "someday"
    assert parked["resume_status"] == "backlog"

    resumed = await board.resume_card(card["id"])
    assert resumed["status"] == "backlog"
    assert resumed["park_reason"] is None


@pytest.mark.asyncio
async def test_lifeos_idea_spam_policy_and_reaction_triage(tmp_path: Path) -> None:
    board, _db, informs, _wakes = _make_board(tmp_path)

    # Normal priority LifeOS private idea -> 0 mid-day informs (batched in daily-digest)
    normal = await board.create_card(
        BoardCardCreateRequest(
            title="Routine note cleanup",
            description="Tidy weekly archive",
            source="lifeos",
            privacy_scope="private_required",
            status="ideas",
            priority=100,
        )
    )
    assert len(informs.created) == 0

    # High priority (>= 200) LifeOS private idea -> single interactive confirm inform
    urgent = await board.create_card(
        BoardCardCreateRequest(
            title="Urgent backup check",
            description="Disk near threshold",
            source="lifeos",
            privacy_scope="private_required",
            status="ideas",
            priority=250,
            idempotency_key="harvest:2026-12-21:backup",
        )
    )
    assert len(informs.created) == 1
    assert informs.created[0]["metadata"]["board_gate"] == "idea_promote"

    # Idempotent replay does NOT duplicate card or inform
    replay = await board.create_card(
        BoardCardCreateRequest(
            title="Urgent backup check",
            description="Disk near threshold",
            source="lifeos",
            privacy_scope="private_required",
            status="ideas",
            priority=250,
            idempotency_key="harvest:2026-12-21:backup",
        )
    )
    assert replay["id"] == urgent["id"]
    assert len(informs.created) == 1

    # 👍 promotes keeping private_required
    reply = await board.handle_inform_reaction(informs.created[0], "👍")
    assert reply is not None and "Promoted" in reply
    updated = await board.get_card(urgent["id"])
    assert updated["status"] == "backlog"
    assert updated["privacy_scope"] == "private_required"

    # 👎 dismisses/parks someday
    reply_dismiss = await board.handle_inform_reaction(
        {"metadata": {"board_card_id": normal["id"], "board_gate": "idea_promote"}},
        "👎",
    )
    assert reply_dismiss is not None and "Dismissed" in reply_dismiss
    assert (await board.get_card(normal["id"]))["status"] == "parked"


@pytest.mark.asyncio
async def test_short_handle_ambiguity_patch_reorder_delete_and_summary(tmp_path: Path) -> None:
    board, db, _informs, _wakes = _make_board(tmp_path)

    id_a = "WK-0195a000-0000-7000-8000-00000011abcd"
    id_b = "WK-0195a000-0000-7000-8000-00000022abcd"
    local_routes = default_stage_routes("private_required").model_dump(mode="json")
    hybrid_routes = BoardStageRoutes(
        plan=StageRouteSpec(lane="LOCAL", runner="lifeos-local"),
        build=StageRouteSpec(lane="CLOUD", runner="agy"),
        verify=StageRouteSpec(lane="CLOUD", runner="agy"),
    ).model_dump(mode="json")
    await db.create_board_card(
        card_id=id_a,
        title="Card A",
        description="First",
        source="principal",
        privacy_scope="private_required",
        stage_routes=local_routes,
        status="planning",
    )
    await db.create_board_card(
        card_id=id_b,
        title="Card B",
        description="Second",
        source="principal",
        privacy_scope="non_private",
        stage_routes=hybrid_routes,
        status="building",
    )

    # board_summary tracks WIP by active stage lane
    summary = await board.board_summary()
    assert summary["wip"]["local"]["planning"] == 1
    assert summary["wip"]["cloud"]["building"] == 1

    with pytest.raises(BoardAmbiguousHandleError) as exc_info:
        await board.get_card("WK-abcd")
    assert len(exc_info.value.matches) == 2

    got_a = await board.get_card("WK-11abcd")
    assert got_a["id"] == id_a

    patched = await board.patch_card("WK-11abcd", BoardCardPatchRequest(title="Card A2"))
    assert patched["title"] == "Card A2"

    reordered = await board.reorder_backlog(["WK-22abcd", "WK-11abcd"])
    assert [c["id"] for c in reordered] == [id_b, id_a]
    assert reordered[0]["priority"] > reordered[1]["priority"]

    assert await board.delete_card("WK-22abcd") is True
    with pytest.raises(BoardNotFoundError):
        await board.get_card(id_b)

    # Cannot delete active card
    await db.update_board_card(id_a, {"active_dagu_run_id": "wb-run-busy"})
    with pytest.raises(BoardConflictError):
        await board.delete_card(id_a)


@pytest.mark.asyncio
async def test_board_database_mixin_sql_has_zero_legacy_lane_runner_columns() -> None:
    from mypai.gateway.board_db import (
        _BOARD_CARD_COLS,
        _BOARD_CARD_UPDATABLE_COLS,
        BoardDatabaseMixin,
    )

    assert "privacy_scope" in _BOARD_CARD_COLS
    assert "stage_routes" in _BOARD_CARD_COLS
    assert "revision_count" in _BOARD_CARD_COLS
    assert "revisions_json" in _BOARD_CARD_COLS
    assert "error_class" in _BOARD_CARD_COLS
    assert "error_detail" in _BOARD_CARD_COLS
    assert "infra_retry_count" in _BOARD_CARD_COLS
    assert "backoff_until" in _BOARD_CARD_COLS
    assert "stage_started_at" in _BOARD_CARD_COLS
    assert "dagu_pipeline_run_id" in _BOARD_CARD_COLS
    assert "dagu_hitl_step" in _BOARD_CARD_COLS
    assert "dagu_hitl_attempt_id" in _BOARD_CARD_COLS
    assert "merged_from_ids" in _BOARD_CARD_COLS
    assert " lane," not in _BOARD_CARD_COLS and " runner," not in _BOARD_CARD_COLS
    assert "lane" not in _BOARD_CARD_UPDATABLE_COLS
    assert "runner" not in _BOARD_CARD_UPDATABLE_COLS

    queries: list[str] = []

    class _FakeConn:
        def transaction(self) -> Any:
            return self

        async def __aenter__(self) -> _FakeConn:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def fetchrow(self, sql: str, *_args: Any) -> dict[str, Any]:
            queries.append(sql)
            return {"id": "WK-1"}

    class _FakePool:
        def acquire(self) -> _FakeConn:
            return _FakeConn()

        async def fetchrow(self, sql: str, *_args: Any) -> dict[str, Any]:
            queries.append(sql)
            return {"id": "WK-1"}

        async def fetch(self, sql: str, *_args: Any) -> list[dict[str, Any]]:
            queries.append(sql)
            return []

    class _MixinHarness(BoardDatabaseMixin):
        def __init__(self) -> None:
            self._fake_pool = _FakePool()

        @property
        def pool(self) -> Any:
            return self._fake_pool

    mixin = _MixinHarness()
    await mixin.create_board_card(
        card_id="WK-1",
        title="T",
        description="D",
        source="principal",
        privacy_scope="non_private",
        stage_routes=default_stage_routes("non_private").model_dump(mode="json"),
    )
    await mixin.update_board_card("WK-1", {"revision_count": 1, "revisions_json": []})
    await mixin.claim_next_dispatchable_card(
        stage="build",
        from_status="planned",
        to_status="building",
        stage_lane="CLOUD",
        dagu_dag="build-cloud",
        dagu_run_id="wb-1",
        require_plan_approved=True,
    )
    await mixin.count_board_cards_by_status_stage_lane()
    await mixin.create_board_evidence_pack(
        pack_id="EP-1",
        card_id="WK-1",
        attempt_no=1,
        dagu_run_id="wb-1",
        plan_id="PL-1",
        build_commit_sha="abc",
        goal_status="pass",
        test_status="pass",
        artifact_dir="/tmp/ev",
        summary_json={},
        validity_json={"verdict": "approve"},
    )
    await mixin.update_board_evidence_pack_validity(
        "EP-1",
        validity_json={"verdict": "approve", "confidence": "high"},
        ui_surface={"version": "a2ui/0.8"},
    )

    joined = "\n".join(queries)
    assert "privacy_scope = 'non_private'" in joined
    assert "stage_routes -> $" in joined
    assert "validity_json" in joined
    assert "revisions_json = $" in joined
    with pytest.raises(ValueError, match="not updatable"):
        await mixin.update_board_card("WK-1", {"lane": "CLOUD"})


@pytest.mark.asyncio
async def test_six_class_error_routing_and_quiet_notifications(tmp_path: Path) -> None:
    board, db, informs, _wakes = _make_board(
        tmp_path, use_default_engine=False, max_attempts=3, infra_retry_max=3
    )

    # 1. infra_unavailable: exponential backoff [60, 180, 600] without burning attempt_count,
    #    ZERO informs until terminal blocked on 4th failure.
    c_infra = await board.create_card(
        BoardCardCreateRequest(
            title="Infra flake",
            description="d",
            privacy_scope="non_private",
            status="backlog",
        )
    )
    for expected_retry, expected_min_s in ((1, 50), (2, 170), (3, 590)):
        await db.update_board_card(
            c_infra["id"], {"status": "building", "active_dagu_run_id": f"r-inf-{expected_retry}"}
        )
        res = await board.complete_stage(
            c_infra["id"],
            BoardStageCompleteRequest(
                stage="build",
                lane="CLOUD",
                dagu_run_id=f"r-inf-{expected_retry}",
                outcome="fail",
                error="headless-agy probe failed",
                error_class="infra_unavailable",
                error_detail="runner unavailable: socket refused",
            ),
        )
        card_out = res["card"]
        assert card_out["status"] == "planned"
        assert card_out["attempt_count"] == 0  # code attempts untouched!
        assert card_out["infra_retry_count"] == expected_retry
        assert card_out["error_class"] == "infra_unavailable"
        assert card_out["backoff_until"] is not None
        delta_s = (
            datetime.fromisoformat(card_out["backoff_until"]) - datetime.now(timezone.utc)
        ).total_seconds()
        assert delta_s >= expected_min_s
        assert len(informs.created) == 0  # quiet!

    # 4th infra_unavailable failure -> terminal blocked + single info/normal inform
    await db.update_board_card(
        c_infra["id"], {"status": "building", "active_dagu_run_id": "r-inf-4"}
    )
    res4 = await board.complete_stage(
        c_infra["id"],
        BoardStageCompleteRequest(
            stage="build",
            lane="CLOUD",
            dagu_run_id="r-inf-4",
            outcome="fail",
            error="probe still down",
            error_class="infra_unavailable",
        ),
    )
    assert res4["card"]["status"] == "parked"
    assert res4["card"]["park_reason"] == "blocked"
    assert len(informs.created) == 1
    assert informs.created[0]["tier"] == "info"
    assert informs.created[0]["urgency"] == "normal"

    # 2. verify_error: rewinds back to build (planned + plan_approved=True) with prove excerpt,
    #    ZERO informs, and refuses re-running verify on unchanged build_commit_sha!
    informs.created.clear()
    c_ver = await board.create_card(
        BoardCardCreateRequest(
            title="Verify fail card",
            description="d",
            privacy_scope="non_private",
            status="backlog",
        )
    )
    prove_dir = tmp_path / "cloud-work" / c_ver["id"] / "evidence" / "1"
    prove_dir.mkdir(parents=True)
    (prove_dir / "lifeos-review-prove.txt").write_text(
        "FAILED tests/unit/test_x.py::test_edge - AssertionError: expected 2",
        encoding="utf-8",
    )
    await db.update_board_card(
        c_ver["id"],
        {
            "status": "verifying",
            "plan_id": "PL-v1",
            "plan_approved": True,
            "build_commit_sha": "sha-broken-1",
            "active_dagu_run_id": "r-ver-1",
        },
    )
    res_ver = await board.complete_stage(
        c_ver["id"],
        BoardStageCompleteRequest(
            stage="verify",
            lane="CLOUD",
            dagu_run_id="r-ver-1",
            outcome="fail",
            error="pytest failed",
            error_class="verify_error",
        ),
    )
    assert res_ver["card"]["status"] == "planned"
    assert res_ver["card"]["plan_approved"] is True
    assert res_ver["card"]["attempt_count"] == 1
    assert "AssertionError: expected 2" in res_ver["card"]["error_detail"]
    assert res_ver["card"]["metadata"]["verify_fix_context"]["failed_commit_sha"] == "sha-broken-1"
    assert len(informs.created) == 0

    # Refuses verify authorization on unchanged build_commit_sha
    await db.update_board_card(
        c_ver["id"], {"status": "verifying", "active_dagu_run_id": "r-ver-2"}
    )
    with pytest.raises(BoardConflictError, match="unchanged build_commit_sha"):
        await board.authorize_stage(
            c_ver["id"],
            BoardAuthorizeStageRequest(
                stage="verify", lane="CLOUD", dagu_run_id="r-ver-2", token="sha-broken-1"
            ),
        )

    # 3. policy_violation: immediate terminal blocked with 0 retries + 1 info/normal inform
    c_pol = await board.create_card(
        BoardCardCreateRequest(
            title="Policy break",
            description="d",
            privacy_scope="private_required",
            status="backlog",
        )
    )
    await db.update_board_card(c_pol["id"], {"status": "building", "active_dagu_run_id": "r-pol-1"})
    res_pol = await board.complete_stage(
        c_pol["id"],
        BoardStageCompleteRequest(
            stage="build",
            lane="LOCAL",
            dagu_run_id="r-pol-1",
            outcome="fail",
            error="attempted secret access",
            error_class="policy_violation",
        ),
    )
    assert res_pol["card"]["status"] == "parked"
    assert res_pol["card"]["park_reason"] == "blocked"
    assert res_pol["card"]["attempt_count"] == 0
    assert len(informs.created) == 1
    assert informs.created[0]["tier"] == "info"
    assert informs.created[0]["urgency"] == "normal"

    # 4. unknown with optional DecisionEngine board_triage classifying as policy_violation
    informs.created.clear()
    triage_engine = _StubDecisionEngine(
        triage_eval=_FakeEvaluation(
            policy_mode="advisory",
            verdict=_FakeVerdict(
                decision="escalate_human",
                confidence="high",
                reason="Classified as policy_violation",
                inputs={"error_class": "policy_violation"},
            ),
        )
    )
    board_t, db_t, informs_t, _ = _make_board(tmp_path, decision_engine=triage_engine)
    c_unk = await board_t.create_card(
        BoardCardCreateRequest(title="Unknown fail", description="d", status="backlog")
    )
    await db_t.update_board_card(
        c_unk["id"], {"status": "planning", "active_dagu_run_id": "r-unk-1"}
    )
    res_unk = await board_t.complete_stage(
        c_unk["id"],
        BoardStageCompleteRequest(
            stage="plan",
            lane="LOCAL",
            dagu_run_id="r-unk-1",
            outcome="fail",
            error="ambiguous failure",
            error_class="unknown",
        ),
    )
    assert res_unk["card"]["status"] == "parked"
    assert res_unk["card"]["error_class"] == "policy_violation"
    assert len(informs_t.created) == 1


@pytest.mark.asyncio
async def test_atomic_same_lane_merge_and_409_privacy_guard(tmp_path: Path) -> None:
    board, db, _informs, _wakes = _make_board(tmp_path, use_default_engine=False)

    src = await board.create_card(
        BoardCardCreateRequest(
            title="Source Idea",
            description="Extra requirement details",
            privacy_scope="non_private",
            status="ideas",
            priority=220,
            risk_level="high",
        )
    )
    tgt = await board.create_card(
        BoardCardCreateRequest(
            title="Target Idea",
            description="Primary description",
            privacy_scope="private_required",
            status="ideas",
            priority=100,
            risk_level="low",
        )
    )

    # Hard-refuse private_required -> non_private with 409 Conflict!
    with pytest.raises(BoardConflictError, match="privacy boundary") as exc_priv:
        await board.merge_cards(tgt["id"], src["id"])
    assert exc_priv.value.status_code == 409

    # Self-merge refused (409)
    with pytest.raises(BoardConflictError):
        await board.merge_cards(tgt["id"], tgt["id"])

    # non_private -> private_required in same lane ('ideas') succeeds atomically
    merged = await board.merge_cards(src["short_id"], tgt["short_id"])
    assert merged["id"] == tgt["id"]
    assert merged["priority"] == 220
    assert merged["risk_level"] == "high"
    assert f"## Merged from {src['short_id']}: Source Idea" in merged["description"]
    assert "Extra requirement details" in merged["description"]
    assert merged["merged_from_ids"] == [src["id"]]

    # Source hard-deleted
    with pytest.raises(BoardNotFoundError):
        await board.get_card(src["id"])

    # card_merged event recorded
    events = await board.list_events(tgt["id"])
    assert any(e["event_type"] == "card_merged" for e in events)

    # Cross-lane merge (blocked vs someday) and active run merge refused with 409
    c_blk = await board.create_card(
        BoardCardCreateRequest(title="B", description="d", status="ideas")
    )
    c_som = await board.create_card(
        BoardCardCreateRequest(title="S", description="d", status="ideas")
    )
    await board.park_card(c_blk["id"], BoardParkRequest(reason="blocked"))
    await board.park_card(c_som["id"], BoardParkRequest(reason="someday"))
    with pytest.raises(BoardConflictError, match="Same-lane"):
        await board.merge_cards(c_blk["id"], c_som["id"])

    # Same-lane blocked -> blocked succeeds
    c_blk2 = await board.create_card(
        BoardCardCreateRequest(title="B2", description="d2", status="ideas")
    )
    await board.park_card(c_blk2["id"], BoardParkRequest(reason="blocked"))
    merged_blk = await board.merge_cards(c_blk2["id"], c_blk["id"])
    assert c_blk2["id"] in merged_blk["merged_from_ids"]

    # Active run refuses merge (409)
    c_act = await board.create_card(
        BoardCardCreateRequest(title="A", description="d", status="ideas")
    )
    await db.update_board_card(c_act["id"], {"active_dagu_run_id": "wb-live"})
    with pytest.raises(BoardConflictError, match="active"):
        await board.merge_cards(c_act["id"], tgt["id"])


@pytest.mark.asyncio
async def test_merge_cards_toctou_concurrent_privacy_downgrade_and_double_merge(
    tmp_path: Path,
) -> None:
    """P1-2 regression: in-lock validation blocks concurrent privacy downgrade & double-merge."""
    board, db, _informs, _wakes = _make_board(tmp_path, use_default_engine=False)

    # 1. Concurrent privacy downgrade between unlocked handle resolution and atomic lock acquisition
    priv_src = await board.create_card(
        BoardCardCreateRequest(
            title="Private Source",
            description="SECRET_CONTENT",
            privacy_scope="private_required",
            status="ideas",
        )
    )
    priv_tgt = await board.create_card(
        BoardCardCreateRequest(
            title="Private Target",
            description="Original target desc",
            privacy_scope="private_required",
            status="ideas",
        )
    )

    async def _downgrade_target(_src_id: str, tgt_id: str) -> None:
        db.cards[tgt_id]["privacy_scope"] = "non_private"

    db.before_merge_hook = _downgrade_target
    with pytest.raises(BoardConflictError, match="privacy boundary") as exc:
        await board.merge_cards(priv_src["id"], priv_tgt["id"])
    assert exc.value.status_code == 409

    # Neither card was corrupted or deleted!
    assert (await board.get_card(priv_src["id"]))["description"] == "SECRET_CONTENT"
    tgt_after = await board.get_card(priv_tgt["id"])
    assert tgt_after["description"] == "Original target desc"
    assert tgt_after["merged_from_ids"] == []

    # 2. Concurrent double-merge of the same source A into two targets (A -> B and A -> C)
    db.before_merge_hook = None
    card_a = await board.create_card(
        BoardCardCreateRequest(
            title="Shared Source A",
            description="Payload A",
            privacy_scope="non_private",
            status="ideas",
        )
    )
    card_b = await board.create_card(
        BoardCardCreateRequest(
            title="Target B",
            description="Desc B",
            privacy_scope="non_private",
            status="ideas",
        )
    )
    card_c = await board.create_card(
        BoardCardCreateRequest(
            title="Target C",
            description="Desc C",
            privacy_scope="non_private",
            status="ideas",
        )
    )

    async def _yield_hook(_src_id: str, _tgt_id: str) -> None:
        await asyncio.sleep(0)

    db.before_merge_hook = _yield_hook
    results = await asyncio.gather(
        board.merge_cards(card_a["id"], card_b["id"]),
        board.merge_cards(card_a["id"], card_c["id"]),
        return_exceptions=True,
    )
    successes = [r for r in results if isinstance(r, dict)]
    conflicts = [r for r in results if isinstance(r, BoardConflictError)]
    assert len(successes) == 1
    assert len(conflicts) == 1
    assert conflicts[0].status_code == 409

    # Source A deleted; exactly one target absorbed A
    with pytest.raises(BoardNotFoundError):
        await board.get_card(card_a["id"])
    b_after = await board.get_card(card_b["id"])
    c_after = await board.get_card(card_c["id"])
    assert (card_a["id"] in b_after["merged_from_ids"]) ^ (
        card_a["id"] in c_after["merged_from_ids"]
    )


@pytest.mark.asyncio
async def test_validate_board_artifact_dir_rejects_cross_card_and_intermediate_symlink(
    tmp_path: Path,
) -> None:
    """P2-1 regression: artifact_dir must stay inside the specific card work_root with zero symlinks."""
    local_root = tmp_path / "local-work"
    cloud_root = tmp_path / "cloud-work"
    card_a_root = cloud_root / "WK-CARD-A"
    card_b_ev = cloud_root / "WK-CARD-B" / "evidence" / "1"
    card_b_ev.mkdir(parents=True)
    (card_a_root / "evidence" / "1").mkdir(parents=True)

    # Valid path inside card A's own work_root succeeds
    ok = validate_board_artifact_dir(
        card_a_root / "evidence" / "1",
        local_work_root=local_root,
        cloud_work_root=cloud_root,
        privacy_scope="non_private",
        card_work_root=card_a_root,
    )
    assert ok == (card_a_root / "evidence" / "1").resolve()

    # Cross-card artifact_dir (card A referencing card B's evidence dir) rejected
    with pytest.raises(ValueError, match="escapes"):
        validate_board_artifact_dir(
            card_b_ev,
            local_work_root=local_root,
            cloud_work_root=cloud_root,
            privacy_scope="non_private",
            card_work_root=card_a_root,
        )
    with pytest.raises(ValueError, match="escapes"):
        validate_board_artifact_dir(
            card_b_ev,
            local_work_root=local_root,
            cloud_work_root=cloud_root,
            privacy_scope="non_private",
            card_id="WK-CARD-A",
        )

    # Intermediate directory symlink (card_c/evidence -> card_b/evidence, leaf '1' is NOT a symlink)
    card_c_root = cloud_root / "WK-CARD-C"
    card_c_root.mkdir(parents=True)
    (card_c_root / "evidence").symlink_to(cloud_root / "WK-CARD-B" / "evidence")
    with pytest.raises(ValueError, match="symlink"):
        validate_board_artifact_dir(
            card_c_root / "evidence" / "1",
            local_work_root=local_root,
            cloud_work_root=cloud_root,
            privacy_scope="non_private",
            card_work_root=card_c_root,
        )

    # Verify complete_stage("verify") enforces per-card containment with HTTP 400
    board, db, _informs, _wakes = _make_board(tmp_path, use_default_engine=False)
    c1 = await board.create_card(
        BoardCardCreateRequest(
            title="Card 1", description="d", privacy_scope="non_private", status="backlog"
        )
    )
    c2 = await board.create_card(
        BoardCardCreateRequest(
            title="Card 2", description="d", privacy_scope="non_private", status="backlog"
        )
    )
    c2_ev = tmp_path / "cloud-work" / c2["id"] / "evidence" / "1"
    c2_ev.mkdir(parents=True)
    await db.update_board_card(
        c1["id"],
        {"status": "verifying", "active_dagu_run_id": "wb-v-cross", "plan_id": "PL-1"},
    )
    with pytest.raises(BoardError) as exc_cross:
        await board.complete_stage(
            c1["id"],
            BoardStageCompleteRequest(
                stage="verify",
                lane="CLOUD",
                dagu_run_id="wb-v-cross",
                outcome="ok",
                artifacts={
                    "artifact_dir": str(c2_ev),
                    "goal_status": "pass",
                    "test_status": "pass",
                },
            ),
        )
    assert exc_cross.value.status_code == 400


@pytest.mark.asyncio
async def test_plan_artifact_symlink_containment_and_readonly_run_viewer(tmp_path: Path) -> None:
    class _FakeRunWf:
        async def get_dag_run(self, name: str, run_id: str) -> dict[str, Any]:
            assert name == "build-cloud"
            assert run_id == "wb-live-run"
            return {
                "statusLabel": "running",
                "startedAt": "2026-12-24T12:00:00Z",
                "nodes": [
                    {
                        "step": {"name": "build_code"},
                        "statusLabel": "running",
                        "startedAt": "2026-12-24T12:00:05Z",
                    }
                ],
            }

        async def get_step_log(
            self,
            name: str,
            run_id: str,
            step_name: str,
            *,
            tail: int | None = None,
            stream: str | None = None,
        ) -> dict[str, Any]:
            if stream == "stderr":
                return {"content": "warn: deprecation"}
            return {"content": f"tail={tail} building ok"}

    board, db, _informs, _wakes = _make_board(
        tmp_path, use_default_engine=False, workflows=_FakeRunWf()
    )
    card = await board.create_card(
        BoardCardCreateRequest(
            title="Inspect artifacts",
            description="d",
            privacy_scope="non_private",
            status="backlog",
        )
    )
    cid = card["id"]
    work_root = tmp_path / "cloud-work" / cid
    (work_root / "plans").mkdir(parents=True)
    (work_root / "evidence" / "1").mkdir(parents=True)
    plan_file = work_root / "plans" / "PL-1234.json"
    plan_file.write_text('{"goal": "Ship feature", "steps": ["a", "b"]}', encoding="utf-8")
    (work_root / "evidence" / "1" / "lifeos-review-prove.txt").write_text(
        "ALL PASS\n", encoding="utf-8"
    )

    outside = tmp_path / "secret.txt"
    outside.write_text("TOP SECRET", encoding="utf-8")
    (work_root / "evidence" / "1" / "leak.txt").symlink_to(outside)

    await db.update_board_card(
        cid,
        {
            "status": "building",
            "plan_id": "PL-1234",
            "active_dagu_dag": "build-cloud",
            "active_dagu_run_id": "wb-live-run",
            "metadata": {"plan_path": str(plan_file)},
        },
    )

    plan_res = await board.get_card_plan(cid)
    assert plan_res["plan_id"] == "PL-1234"
    assert plan_res["plan"]["goal"] == "Ship feature"

    artifacts = await board.list_card_artifacts(cid)
    names = [a["name"] for a in artifacts]
    assert "plans/PL-1234.json" in names
    assert "evidence/1/lifeos-review-prove.txt" in names
    assert "evidence/1/leak.txt" not in names  # symlinks excluded from listing!

    read_ok = await board.read_card_artifact(cid, "evidence/1/lifeos-review-prove.txt")
    assert read_ok["content"] == "ALL PASS\n"

    # Symlink & traversal reads fail closed with 403
    with pytest.raises(BoardForbiddenError):
        await board.read_card_artifact(cid, "evidence/1/leak.txt")
    with pytest.raises(BoardForbiddenError):
        await board.read_card_artifact(cid, "../../secret.txt")

    # Strictly read-only run viewer
    run_view = await board.get_card_run(cid, tail=40)
    assert run_view["dag_name"] == "build-cloud"
    assert run_view["run_id"] == "wb-live-run"
    assert run_view["status"] == "running"
    assert "build-cloud/wb-live-run" in run_view["dagu_url"]
    assert run_view["steps"][0]["stdout_tail"] == "tail=40 building ok"
    assert run_view["steps"][0]["stderr_tail"] == "warn: deprecation"


@pytest.mark.asyncio
async def test_plan_stage_request_changes_and_signal_board_commands(tmp_path: Path) -> None:
    board, db, _informs, _wakes = _make_board(tmp_path, use_default_engine=False)
    c1 = await board.create_card(
        BoardCardCreateRequest(
            title="Plan review card", description="d", risk_level="high", status="backlog"
        )
    )
    await db.update_board_card(
        c1["id"],
        {
            "status": "planned",
            "plan_id": "PL-pr-1",
            "plan_approved": False,
        },
    )

    # Plan-stage request_changes records structured revision and rewinds to backlog
    updated = await board.request_changes(
        c1["id"],
        BoardRequestChangesRequest(feedback="Split migration into two steps"),
    )
    assert updated["status"] == "backlog"
    assert updated["plan_approved"] is False
    assert updated["revision_count"] == 1
    assert updated["revisions_json"][0]["target_stage"] == "plan"
    assert updated["revisions_json"][0]["feedback"] == "Split migration into two steps"

    # Signal slash commands: /board merge & /board changes (plan stage)
    sent_msgs: list[str] = []

    class _FakeChan:
        async def send_message(self, text: str, **_kwargs: Any) -> None:
            sent_msgs.append(text)

    class _FakeRouter:
        def __init__(self, b: BoardService) -> None:
            self._board = b
            self._channel = _FakeChan()

        async def _log_system_event(self, _msg: str) -> None:
            return None

    router = _FakeRouter(board)
    s_src = await board.create_card(
        BoardCardCreateRequest(title="Dup", description="dup", status="ideas")
    )
    s_tgt = await board.create_card(
        BoardCardCreateRequest(title="Main", description="main", status="ideas")
    )
    await handle_slash_command(
        cast(Any, router),
        f"/board merge {s_src['short_id']} {s_tgt['short_id']}",
        [],
    )
    assert any("Merged" in m for m in sent_msgs)
    assert s_src["id"] in (await board.get_card(s_tgt["id"]))["merged_from_ids"]

    await db.update_board_card(c1["id"], {"status": "planned", "plan_approved": False})
    await handle_slash_command(
        cast(Any, router),
        f"/board changes {c1['short_id']} Tighten scope",
        [],
    )
    assert any("re-queued for plan" in m for m in sent_msgs)
    assert (await board.get_card(c1["id"]))["status"] == "backlog"


@pytest.mark.asyncio
async def test_board_actions_automatically_settle_open_gate_informs(tmp_path: Path) -> None:
    """Acting on a card via any route marks open Work Board gate informs read/settled."""
    settled_calls: list[dict[str, Any]] = []

    class _SettlingInforms:
        async def create_inform(self, **kwargs: Any) -> dict[str, Any]:
            return {"id": "IN-test", **kwargs}

        async def mark_read_for_board_card(
            self,
            card_id: str,
            *,
            gates: tuple[str, ...] | None = None,
            read_channel: str = "ui",
            actor: str | None = None,
        ) -> int:
            settled_calls.append(
                {
                    "card_id": card_id,
                    "gates": gates,
                    "read_channel": read_channel,
                    "actor": actor,
                }
            )
            return 1

    board, db, _informs, _wakes = _make_board(tmp_path, use_default_engine=False)
    board._informs = cast(Any, _SettlingInforms())

    c1 = await board.create_card(
        BoardCardCreateRequest(
            title="Settle test",
            description="verify gate informs settle automatically",
            status="ideas",
            privacy_scope="non_private",
            risk_level="high",
            priority=250,
            source="lifeos",
        )
    )
    await board.promote_card(c1["id"], BoardPromoteRequest(), actor="signal:owner")
    assert settled_calls[-1] == {
        "card_id": c1["id"],
        "gates": ("idea_promote",),
        "read_channel": "messenger",
        "actor": "signal:owner",
    }

    await db.update_board_card(
        c1["id"], {"status": "planned", "plan_id": "PL-1", "plan_approved": False}
    )
    await board.request_changes(
        c1["id"],
        BoardRequestChangesRequest(feedback="Tighten plan"),
        actor="api",
    )
    assert settled_calls[-1] == {
        "card_id": c1["id"],
        "gates": ("plan_approval", "review_ship"),
        "read_channel": "ui",
        "actor": "api",
    }

    await db.update_board_card(
        c1["id"], {"status": "planned", "plan_id": "PL-2", "plan_approved": False}
    )
    await board.approve_plan(c1["id"], actor="desktop")
    assert settled_calls[-1] == {
        "card_id": c1["id"],
        "gates": ("plan_approval",),
        "read_channel": "desktop",
        "actor": "desktop",
    }

    await db.update_board_card(c1["id"], {"status": "review"})
    await board.ship_card(c1["id"], actor="principal")
    assert settled_calls[-1] == {
        "card_id": c1["id"],
        "gates": ("review_ship", "plan_approval"),
        "read_channel": "ui",
        "actor": "principal",
    }

    s_src = await board.create_card(
        BoardCardCreateRequest(title="Merge src", description="src", status="ideas")
    )
    s_tgt = await board.create_card(
        BoardCardCreateRequest(title="Merge tgt", description="tgt", status="ideas")
    )
    await board.merge_cards(s_src["id"], s_tgt["id"], actor="principal")
    assert settled_calls[-1] == {
        "card_id": s_src["id"],
        "gates": None,
        "read_channel": "ui",
        "actor": "principal",
    }


@pytest.mark.asyncio
async def test_work_redact_write_boundary_on_create_patch_merge_and_downgrade(
    tmp_path: Path,
) -> None:
    """WorkRedact scrubs PII, tokens, and private LifeOS paths on non_private writes only."""
    board, db, _informs, _wakes = _make_board(tmp_path, use_default_engine=False)

    # 1. non_private create redacts title, description, metadata, and strips private repo_path
    pub = await board.create_card(
        BoardCardCreateRequest(
            title="Fix webhook for alice@example.com",
            description=(
                "Token ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234 in ~/agent-private/lifeos/USER/secret.md "
                "and MoodProtocol.md; call +1-415-555-0199"
            ),
            privacy_scope="non_private",
            status="ideas",
            repo_path="/home/alice/agent-private/lifeos",
            metadata={"owner_email": "bob@example.org", "secret": "password=supersecret99"},
        )
    )
    assert "alice@example.com" not in pub["title"]
    assert "[REDACTED:email]" in pub["title"]
    assert "ghp_" not in pub["description"]
    assert "agent-private" not in pub["description"]
    assert "MoodProtocol.md" not in pub["description"]
    assert "555-0199" not in pub["description"]
    assert pub["repo_path"] is None
    assert pub["metadata"]["owner_email"] == "[REDACTED:email]"
    assert pub["metadata"]["secret"] == "[REDACTED:credential]"

    # 2. non_private patch redacts updated fields
    patched = await board.patch_card(
        pub["id"],
        BoardCardPatchRequest(
            description="Retry with sk-proj-1234567890abcdef12345678 on PIM/contacts.vcf",
            metadata={"extra": "carol@example.net"},
        ),
    )
    assert "sk-proj-" not in patched["description"]
    assert "PIM/contacts.vcf" not in patched["description"]
    assert patched["metadata"]["extra"] == "[REDACTED:email]"

    # 3. private_required preserves exact local text untouched
    priv = await board.create_card(
        BoardCardCreateRequest(
            title="Private note for alice@example.com",
            description="Read ~/agent-private/lifeos/USER/MoodProtocol.md",
            privacy_scope="private_required",
            status="ideas",
        )
    )
    assert priv["title"] == "Private note for alice@example.com"
    assert "MoodProtocol.md" in priv["description"]

    # 4. Principal-confirmed downgrade private_required -> non_private redacts persisted card + spec
    downgraded = await board.update_privacy_scope(
        priv["id"],
        BoardPrivacyScopeUpdateRequest(privacy_scope="non_private", confirm_downgrade=True),
        actor="principal",
    )
    assert downgraded["privacy_scope"] == "non_private"
    assert "alice@example.com" not in downgraded["title"]
    assert "MoodProtocol.md" not in downgraded["description"]
    spec_path = tmp_path / "cloud-work" / priv["id"] / "card-spec.json"
    spec_text = spec_path.read_text(encoding="utf-8")
    assert "alice@example.com" not in spec_text
    assert "MoodProtocol.md" not in spec_text

    # 5. Merge into non_private target scrubs any unredacted text
    src_pub = await board.create_card(
        BoardCardCreateRequest(
            title="Clean source",
            description="Safe text",
            privacy_scope="non_private",
            status="ideas",
        )
    )
    # Simulate legacy unredacted source row in DB prior to merge
    db.cards[src_pub["id"]]["description"] = (
        "Legacy leak dave@example.com in MEMORY/STATE/work.json"
    )
    merged = await board.merge_cards(src_pub["id"], pub["id"], actor="principal")
    assert "dave@example.com" not in merged["description"]
    assert "MEMORY/STATE/work.json" not in merged["description"]


@pytest.mark.asyncio
async def test_plan_review_loads_plan_inline_and_separates_completeness_floor(
    tmp_path: Path,
) -> None:
    engine = _StubDecisionEngine()
    board, db, _informs, _wakes = _make_board(tmp_path, decision_engine=engine)

    # 1. Complete plan JSON loaded from disk -> passed inline to judge + criteria_complete=True
    good_card = await board.create_card(
        BoardCardCreateRequest(
            title="Add schema docs",
            description="Raw card description should not be the only judge input",
            privacy_scope="non_private",
            status="backlog",
            risk_level="low",
            repo_path="/repo/mypai",
        )
    )
    await db.claim_next_dispatchable_card(
        stage="plan",
        from_status="backlog",
        to_status="planning",
        stage_lane="CLOUD",
        dagu_dag="plan-cloud",
        dagu_run_id="wb-plan-good",
    )
    good_plan_path = tmp_path / "cloud-work" / good_card["id"] / "plans" / "PL-good.json"
    good_plan_path.parent.mkdir(parents=True, exist_ok=True)
    good_plan_path.write_text(
        json.dumps(
            {
                "goal": "Document exact Work Board schema",
                "acceptance_criteria": ["SKILL.md includes exact enums and 1-shot curl"],
                "files_to_touch": ["skills/mypai/SKILL.md"],
                "test_commands": ["pytest tests/contracts/test_skill_mypai_contracts.py"],
            }
        ),
        encoding="utf-8",
    )
    done_good = await board.complete_stage(
        good_card["id"],
        BoardStageCompleteRequest(
            stage="plan",
            lane="CLOUD",
            dagu_run_id="wb-plan-good",
            outcome="ok",
            artifacts={"plan_id": "PL-good", "plan_path": str(good_plan_path)},
        ),
    )
    assert done_good["card"]["plan_approved"] is True
    assert done_good["card"]["metadata"]["plan_summary"] == "Document exact Work Board schema"
    req_good = engine.calls[-1]
    assert req_good.step_name == "plan_review"
    assert req_good.context_artifacts["plan"]["goal"] == "Document exact Work Board schema"
    assert req_good.deterministic_checks["plan_loaded"] is True
    assert req_good.deterministic_checks["criteria_complete"] is True
    assert (
        done_good["card"]["metadata"]["plan_review_advisory"]["deterministic_checks"][
            "criteria_complete"
        ]
        is True
    )

    # 2. Incomplete plan (missing acceptance_criteria) -> fail-closed auto_approve=False even when judge approves
    bad_card = await board.create_card(
        BoardCardCreateRequest(
            title="Incomplete plan card",
            description="Missing criteria",
            privacy_scope="non_private",
            status="backlog",
            risk_level="low",
            repo_path="/repo/mypai",
        )
    )
    await db.claim_next_dispatchable_card(
        stage="plan",
        from_status="backlog",
        to_status="planning",
        stage_lane="CLOUD",
        dagu_dag="plan-cloud",
        dagu_run_id="wb-plan-bad",
    )
    bad_plan_path = tmp_path / "cloud-work" / bad_card["id"] / "plans" / "PL-bad.json"
    bad_plan_path.parent.mkdir(parents=True, exist_ok=True)
    bad_plan_path.write_text(
        json.dumps({"goal": "Do stuff", "acceptance_criteria": [], "files_to_touch": []}),
        encoding="utf-8",
    )
    done_bad = await board.complete_stage(
        bad_card["id"],
        BoardStageCompleteRequest(
            stage="plan",
            lane="CLOUD",
            dagu_run_id="wb-plan-bad",
            outcome="ok",
            artifacts={"plan_id": "PL-bad", "plan_path": str(bad_plan_path)},
        ),
    )
    assert done_bad["card"]["plan_approved"] is False
    assert done_bad["card"]["needs_plan_approval"] is True
    req_bad = engine.calls[-1]
    assert req_bad.deterministic_checks["plan_loaded"] is True
    assert req_bad.deterministic_checks["has_acceptance_criteria"] is False
    assert req_bad.deterministic_checks["criteria_complete"] is False
