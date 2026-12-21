"""Unit tests for BoardService hybrid lifecycle, revision loops, handle resolution & reactions."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import pytest

from mypai.gateway.board import (
    BoardAmbiguousHandleError,
    BoardConflictError,
    BoardNotFoundError,
    BoardService,
)
from mypai.gateway.board_db import BoardDbProtocol
from mypai.gateway.board_schemas import (
    BoardAuthorizeStageRequest,
    BoardCardCreateRequest,
    BoardCardPatchRequest,
    BoardParkRequest,
    BoardPromoteRequest,
    BoardRequestChangesRequest,
    BoardStageCompleteRequest,
    BoardStageRoutes,
    StageRouteSpec,
    ValidityGateResult,
    default_stage_routes,
    parse_stage_routes,
)
from mypai.gateway.config import BoardConfig, GatewayConfig, ValidityGateConfig
from mypai.gateway.events import UiEventBus


class InMemoryBoardDb:
    """In-memory Postgres double conforming to BoardDbProtocol (hybrid Phase 12 schema)."""

    def __init__(self) -> None:
        self.cards: dict[str, dict[str, Any]] = {}
        self.packs: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self._event_seq = 0
        self.gateway_events: list[dict[str, Any]] = []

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
            "build_commit_sha": None,
            "latest_evidence_id": None,
            "approval_id": None,
            "active_dagu_run_id": None,
            "active_dagu_dag": None,
            "attempt_count": 0,
            "revision_count": 0,
            "revisions_json": [],
            "last_error": None,
            "metadata": dict(metadata or {}),
            "created_at": now,
            "updated_at": now,
        }
        self.cards[card_id] = row
        return dict(row)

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
        candidates: list[dict[str, Any]] = []
        for r in self.cards.values():
            if r["status"] != from_status or r["active_dagu_run_id"] is not None:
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
        chosen["last_error"] = None
        chosen["updated_at"] = datetime.now(timezone.utc)
        return dict(chosen)

    async def list_active_board_cards(self) -> list[dict[str, Any]]:
        rows = [r for r in self.cards.values() if r["active_dagu_run_id"] is not None]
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
    ) -> dict[str, Any]:
        self._event_seq += 1
        ev = {
            "id": self._event_seq,
            "card_id": card_id,
            "actor": actor,
            "event_type": event_type,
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


class _StubValidityGate:
    def __init__(self, result: ValidityGateResult) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    async def evaluate(
        self,
        *,
        card: dict[str, Any],
        evidence_pack: dict[str, Any],
        work_root: Path | None = None,
    ) -> ValidityGateResult:
        self.calls.append(
            {"card_id": card["id"], "pack_id": evidence_pack["id"], "work_root": work_root}
        )
        return self.result


def _make_board(
    tmp_path: Path,
    *,
    validity_gate_enabled: bool = True,
    auto_approve_low_risk: bool = False,
    validity_result: ValidityGateResult | None = None,
) -> tuple[BoardService, InMemoryBoardDb, _FakeInforms, list[str]]:
    cfg = GatewayConfig(
        board=BoardConfig(
            local_work_root=tmp_path / "local-work",
            cloud_work_root=tmp_path / "cloud-work",
            high_priority_threshold=200,
            max_attempts=3,
            validity_gate=ValidityGateConfig(
                enabled=validity_gate_enabled,
                auto_approve_low_risk=auto_approve_low_risk,
            ),
        )
    )
    db = InMemoryBoardDb()
    assert isinstance(db, BoardDbProtocol)
    informs = _FakeInforms()
    bus = UiEventBus()
    wakes: list[str] = []
    vg = _StubValidityGate(
        validity_result
        or ValidityGateResult(
            verdict="approve",
            confidence="high",
            reasoning="Clean low-risk change.",
            checks=["tests", "confinement"],
            model="qwen3.8-flash-next",
            duration_ms=420,
            shadow_mode=not auto_approve_low_risk,
        )
    )
    board = BoardService(
        cfg,
        db,
        informs=cast(Any, informs),
        event_bus=bus,
        on_wake_dispatcher=lambda: wakes.append("wake"),
        validity_gate=cast(Any, vg),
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
                "plan_path": str(tmp_path / "cloud-work" / card["id"] / "plans" / "PL-1.json"),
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
